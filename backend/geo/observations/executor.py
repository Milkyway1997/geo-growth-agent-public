"""采样执行器：按计划单元运行消费端技能，保存尝试与判读。

规则：重试只增加 attempt，不增加分母；同一单元只确认一个有效结果，不因结果不满意换一个；
遇到限流/验证按返回信息退避或停止该连接，不规避。"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from geo.evaluation.judge import judge_answer
from geo.evaluation.refusal import is_refusal
from geo.metrics.core import SampleRecord
from geo.model_gateway.gateway import ModelGateway
from geo.model_gateway.usage import BudgetExceeded
from geo.observations.citations import normalize_citations
from geo.platforms import pacing, registry
from geo.platforms.account_guard import restricted_notice
from geo.platforms.qwen_web.skill import ADAPTER_VERSION
from geo.queries.customer import RISK
from geo.queries.planning import owned_units
from geo.runners.browser import BrowserSession
from geo.storage.models import (
    Connection,
    PlannedSample,
    PromptRevision,
    Query,
    Run,
    SampleAttempt,
    StandardConfig,
    Subject,
    Surface,
)

log = logging.getLogger("geo.observations")

# 需要真人处理的观察失败：立即停止本批剩余单元（保留为 planned，处理后可补采），不逐题重试
FATAL_OBSERVATION_ERRORS = {
    "login_required",
    "captcha_required",
    "account_restricted",
    "api_error:auth",
    "api_error:config",
    "api_error:insufficient_quota",
    "api_error:invalid_response",
    "rate_limited",
}

QWEN_STANDARD = {
    "new_conversation": True,
    "login_mode": "business_account",
    "network_search": "auto",
    "reasoning_mode": "default",
    "language": "zh-CN",
    "region": "unknown",
    "personalization": "unobservable",
    "citation_capability": "supported",
    "comparison_fields": ["new_conversation", "account"],
    "adapter": ADAPTER_VERSION,
}


def ensure_target(s: Session, key: str) -> tuple[Surface, Connection, StandardConfig]:
    """任意已注册消费端的 (surface, connection, 标准配置)。千问走专用路径；其余按 config/surfaces.yaml。"""
    if key == "qwen_web":
        return ensure_qwen_target(s)
    registry.assert_ready(key)
    sp = registry.spec_for_key(key)
    is_api = registry.api_answer.is_api_spec(sp)
    sf = s.scalar(select(Surface).where(Surface.key == key))
    if sf is None:
        sf = Surface(
            key=key,
            name=sp["name"],
            track=sp.get("track") or "consumer",
            status="ready",
            capabilities={
                "citations": "none"
                if sp.get("text_only")
                else "annotations"
                if is_api
                else "manual"
                if sp.get("kind") == "manual"
                else "panel"
            },
        )
        s.add(sf)
        s.flush()
    conn = s.scalar(
        select(Connection).where(
            Connection.surface_id == sf.id, Connection.profile == sp["profile"]
        )
    )
    if conn is None:
        conn = Connection(surface_id=sf.id, account_label="default", profile=sp["profile"])
        s.add(conn)
        s.flush()
    if sp.get("kind") == "manual":
        from geo.observations.manual import standard_config as manual_std

        std = manual_std()
    elif is_api:
        std = registry.api_answer.standard_config(sp)
    else:
        std = {**QWEN_STANDARD, "adapter": registry.adapter_version(key)}
    cfg = s.scalar(
        select(StandardConfig)
        .where(StandardConfig.surface_id == sf.id)
        .order_by(StandardConfig.revision.desc())
    )
    if cfg is None or cfg.config != std:
        cfg = StandardConfig(
            surface_id=sf.id, revision=(cfg.revision + 1) if cfg else 1, config=std
        )
        s.add(cfg)
        s.flush()
    return sf, conn, cfg


# 同一 profile 同时只允许一个 run 在采样：多个对象的 run 并发抢同一个浏览器窗口会互相干扰
# （真实复现：两个对象的 run 同时启动 → 会话输入相互覆盖、立刻触发平台风控）。排队串行执行。
_PROFILE_LOCKS: dict[str, threading.Lock] = {}
_PROFILE_LOCKS_GUARD = threading.Lock()


def profile_sampling_lock(profile: str) -> threading.Lock:
    with _PROFILE_LOCKS_GUARD:
        return _PROFILE_LOCKS.setdefault(profile, threading.Lock())


def _block_mixed_panel(s: Session, run: Run, sub: Subject) -> dict | None:
    # One preflight per batch, including resuming an observation awaiting judgment.
    if (
        sub is None
        or run.subject_id != sub.id
        or s.scalar(
            select(PlannedSample.id)
            .where(
                PlannedSample.run_id == run.id, PlannedSample.id.not_in(owned_units(run.id, sub.id))
            )
            .limit(1)
        )
        is not None
    ):
        run.status = "needs_user"
        s.flush()
        return {"done": 0, "failed": 0, "attempts": 0, "needs_user": "subject_mismatch"}
    return None


def run_all_surfaces(s: Session, run: Run, gw: ModelGateway, sub: Subject, **kw) -> dict:
    """按本次运行涉及的各连接的 profile 依次执行（各用各自会话，不混用账号；同 profile 串行）。"""
    from geo.runners.browser import get_session

    if blocked := _block_mixed_panel(s, run, sub):
        return blocked
    profiles = sorted(
        {
            c.profile
            for c in s.scalars(
                select(Connection)
                .join(PlannedSample, PlannedSample.connection_id == Connection.id)
                .where(PlannedSample.run_id == run.id)
            )
        }
    )
    tot = {"done": 0, "failed": 0, "attempts": 0}
    pauses: list[dict] = []
    needs_user = None
    for pf in profiles:
        if registry.is_manual_profile(pf):
            continue  # 真人提问题单：由人登记回答，不自动执行
        lock = profile_sampling_lock(pf)
        if not lock.acquire(blocking=False):
            log.info("profile %s 正在采样，run %s 排队等待", pf, run.id)
            lock.acquire()
        try:
            sess = (
                registry.api_answer.ApiSession(pf)
                if registry.is_api_profile(pf)
                else get_session(pf)
            )
            st = run_samples(s, run, sess, gw, sub, **kw)
        except Exception:
            # 未预期异常（含全局额度）：先把运行收口成 partial，不留在 running（13.4）
            s.rollback()
            run.status = "needs_user" if needs_user else "partial"
            s.commit()
            raise
        finally:
            lock.release()
        for k in tot:
            tot[k] += st.get(k, 0)
        needs_user = needs_user or st.get("needs_user")
        if st.get("paused"):
            pauses.append(st["paused"])
    if needs_user:
        run.status = "needs_user"
        tot["needs_user"] = needs_user
        s.flush()
    elif pauses and run.status in ("partial", "paused"):
        # 某个账号在冷却/休息：整个 run 记为暂停，按最早到点的续跑（后面平台的结果不覆盖暂停状态）
        p = min(pauses, key=lambda x: x["resume_after"])
        run.status = "paused"
        run.snapshot = {**(run.snapshot or {}), "pause": p}
        s.flush()
    if pauses:
        tot["paused"] = pauses
    return tot


def ensure_qwen_target(
    s: Session, account_label: str | None = None, profile: str = "qwen"
) -> tuple[Surface, Connection, StandardConfig]:
    """千问入口的连接与标准配置。

    - 显式传 account_label：按“入口+账号标签”找/建连接（测试与多账号场景用）。
    - 不传：复用该 profile 已有的连接；实际账号由采样时 observed_config.account 核对，
      不一致会在 protocol_match 记 deviated（换账号应显式新建 connection）。
    """
    sf = s.scalar(select(Surface).where(Surface.key == "qwen_web"))
    if sf is None:
        sf = Surface(
            key="qwen_web",
            name="千问网页版",
            track="consumer",
            status="ready",
            capabilities={"citations": "drawer", "network_search": "auto"},
        )
        s.add(sf)
        s.flush()
    if account_label:
        conn = s.scalar(
            select(Connection).where(
                Connection.surface_id == sf.id, Connection.account_label == account_label
            )
        )
    else:
        conn = s.scalar(
            select(Connection).where(Connection.surface_id == sf.id, Connection.profile == profile)
        )
    if conn is None:
        conn = Connection(surface_id=sf.id, account_label=account_label or profile, profile=profile)
        s.add(conn)
        s.flush()
    cfg = s.scalar(
        select(StandardConfig)
        .where(StandardConfig.surface_id == sf.id)
        .order_by(StandardConfig.revision.desc())
    )
    if cfg is None or cfg.config != QWEN_STANDARD:
        cfg = StandardConfig(
            surface_id=sf.id, revision=(cfg.revision + 1) if cfg else 1, config=QWEN_STANDARD
        )
        s.add(cfg)
        s.flush()
    return sf, conn, cfg


def aliases_for(sub: Subject) -> list[str]:
    out = []
    if sub.website:
        out.append(sub.website.split("//")[-1].strip("/"))
    out += sub.profile.get("aliases", [])
    short = sub.name.replace("音乐工作室", "").replace("有限公司", "")
    if len(short) >= 2:
        out.append(short)
    return list(dict.fromkeys(out))


def _finish_judgment(
    s: Session, ps: PlannedSample, at: SampleAttempt, gw: ModelGateway, prompt: str, sub: Subject
) -> bool:
    """Keep a completed observation if judgment stops. Refill reuses the same attempt."""
    try:
        at.judgment = _judge(gw, prompt, at.answer_text, sub)
    except Exception as exc:
        at.error = f"judge_failed:{type(exc).__name__}"
        # A budget pause must leave this unit discoverable for judgment-only resume.
        ps.status = "planned" if isinstance(exc, BudgetExceeded) else "failed"
        s.commit()
        if isinstance(exc, BudgetExceeded):
            raise
        log.warning("judge failed: %s", type(exc).__name__)
        return False
    at.is_valid, at.error, ps.status = True, None, "done"
    s.commit()
    return True


def run_samples(
    s: Session,
    run: Run,
    sess: BrowserSession,
    gw: ModelGateway,
    sub: Subject,
    max_samples: int | None = None,
    pause_s: float = 0.0,  # 兼容旧参数：节奏由 geo/platforms/pacing.py 按平台配置控制
    max_attempts: int = 2,
) -> dict:
    if blocked := _block_mixed_panel(s, run, sub):
        return blocked
    stats = {"done": 0, "failed": 0, "attempts": 0}
    profile = sess.profile
    try:
        skey = registry.key_for_profile(profile)
    except registry.SurfaceNotReady:
        skey = profile
    paused: dict | None = None
    todo = s.scalars(
        select(PlannedSample)
        .where(PlannedSample.run_id == run.id, PlannedSample.status == "planned")
        .order_by(PlannedSample.replicate_index, PlannedSample.panel, PlannedSample.id)
    ).all()
    # 不混用账号：只执行属于本会话 profile 的连接的单元，其余留给各自连接的会话
    mine = {c.id for c in s.scalars(select(Connection).where(Connection.profile == sess.profile))}
    todo = [t for t in todo if t.connection_id in mine]
    fatal: str | None = None
    pcfg = pacing.config(skey)
    max_attempts = max(1, min(max_attempts, int(pcfg.get("max_attempts") or max_attempts)))
    deferred: list[float] = []
    # Older releases could commit a valid attempt before marking its unit done.
    # Reuse completed observations before any pacing, browser or provider request.
    saved: dict = {}
    if todo:
        for previous in s.scalars(
            select(SampleAttempt)
            .where(SampleAttempt.planned_sample_id.in_([ps.id for ps in todo]))
            .order_by(SampleAttempt.is_valid.desc(), SampleAttempt.attempt_no.desc())
        ):
            saved.setdefault(previous.planned_sample_id, previous)
    for ps in todo[: max_samples or len(todo)]:
        prev = saved.get(ps.id)
        if prev is not None and prev.is_valid:
            ps.status = "done"
            stats["done"] += 1
            s.commit()
            continue
        if (
            prev is not None
            and prev.acquisition_status == "complete"
            and prev.answer_text
            and prev.turn_finished
            and prev.text_complete
            and (prev.error == "judge_pending" or (prev.error or "").startswith("judge_failed:"))
        ):
            prompt = s.get(PromptRevision, ps.prompt_revision_id).prompt
            ok = _finish_judgment(s, ps, prev, gw, prompt, sub)
            stats["done" if ok else "failed"] += 1
            continue
        cfg = s.get(StandardConfig, ps.standard_config_id)
        if cfg.config.get("track") == "api_answer":
            spec = registry.spec_for_key(skey)
            if not registry.api_answer.is_api_spec(spec) or any(
                cfg.config.get(field) != current
                for field, current in registry.api_answer.standard_config(spec).items()
                if field != "comparison_fields"
            ):
                fatal = "adapter_changed"
                break
        g = pacing.gate(profile, skey)
        if not g["ok"]:
            if g.get("wait_s") is None:
                # 负责人停用 / 账号保护停用：不会自动恢复，等真人处理（剩余单元保留 planned）
                fatal = g["reason"]
                break
            # 冷却/会话休息/非提问时段/当日额度：不硬试，整批暂停，到点由调度自动续跑（剩余单元保留 planned，分母不变）
            paused = {
                "reason": g["reason"],
                "resume_after": time.time() + g["wait_s"],
                "why": g.get("why"),
            }
            break
        pr = s.get(PromptRevision, ps.prompt_revision_id)
        if (m := RISK.search(pr.prompt)) is not None:
            # 发送前内容把关：打听名单/政府国企关系/关键基础设施/投诉维权等高风险问法不发（平台可能判违规）
            s.add(
                SampleAttempt(
                    planned_sample_id=ps.id,
                    attempt_no=1
                    + s.scalar(
                        select(func.coalesce(func.max(SampleAttempt.attempt_no), 0)).where(
                            SampleAttempt.planned_sample_id == ps.id
                        )
                    ),
                    acquisition_status="failed",
                    error=f"policy_blocked_not_sent:{m.group(0)}",
                    requested_config={},
                    observed_config={},
                    started_at=datetime.now(UTC),
                    ended_at=datetime.now(UTC),
                    protocol_match="unknown",
                )
            )
            ps.status = "failed"
            stats["failed"] += 1
            stats["policy_blocked"] = stats.get("policy_blocked", 0) + 1
            s.commit()
            continue
        if (again := pacing.recently_sent(profile, skey, pr.prompt)) is not None:
            deferred.append(again)  # 同账号近期问过同一问题：留到之后再问，不重复刷
            continue
        conn = s.get(Connection, ps.connection_id)
        valid = None
        base = s.scalar(
            select(func.coalesce(func.max(SampleAttempt.attempt_no), 0)).where(
                SampleAttempt.planned_sample_id == ps.id
            )
        )
        for n in range(
            base + 1, base + max_attempts + 1
        ):  # 补采时接着已有编号，只增加尝试，不增加分母
            pacing.wait_interval(profile, skey)  # 同账号两题之间至少 min_interval_s
            t0 = datetime.now(UTC)
            try:
                ob = registry.observe(sess, pr.prompt)
            except BudgetExceeded:
                raise  # 全局额度：交给上层收口，不逐题记失败
            except Exception as e:  # noqa: BLE001
                from geo.platforms.qwen_web.skill import Observation

                ob = Observation("failed", error=f"exception:{type(e).__name__}")
            stats["attempts"] += 1
            if ob.error != "account_restricted" and (
                note := restricted_notice(ob.answer_text)
            ):  # 各平台技能都适用：回答本身就是封禁/禁言提示
                ob.error, ob.acquisition_status = "account_restricted", "failed"
                ob.evidence = (ob.evidence or []) + [{"kind": "restricted_notice", "text": note}]
            if ob.error == "account_restricted":
                note = next(
                    (
                        e.get("text")
                        for e in ob.evidence or []
                        if e.get("kind") == "restricted_notice"
                    ),
                    "",
                )
                pacing.hold(profile, f"平台提示账号受限：{note}"[:200])
            if ob.error not in ("login_required", "account_restricted") and not (
                ob.error == "captcha_required" and ob.acquisition_status == "failed"
            ):
                pacing.record_sent(profile, skey, pr.prompt)  # 问题确实发出去了才计入
            _bind_account(s, conn, ob.observed_config)
            at = SampleAttempt(
                planned_sample_id=ps.id,
                attempt_no=n,
                acquisition_status=ob.acquisition_status,
                response_kind=(
                    (
                        "refusal"
                        if ob.observed_config.get("provider_refusal") or is_refusal(ob.answer_text)
                        else "answer"
                    )
                    if ob.turn_finished
                    else None
                ),
                turn_finished=ob.turn_finished,
                text_complete=ob.text_complete,
                citations_complete=ob.citations_complete,
                requested_config=cfg.config,
                observed_config=ob.observed_config,
                answer_text=ob.answer_text or None,
                citations=ob.citations,
                evidence_refs=ob.evidence,
                error=ob.error,
                started_at=t0,
                ended_at=datetime.now(UTC),
                protocol_match=_protocol(
                    cfg.config, ob.observed_config, conn.account_label if conn else None
                ),
            )
            if ob.acquisition_status == "complete" and (
                not at.turn_finished
                or not at.text_complete
                or (at.response_kind != "refusal" and not (at.answer_text or "").strip())
            ):
                at.acquisition_status = "failed"
                at.error = "inconsistent_completion"
            if at.acquisition_status == "complete" and at.response_kind == "refusal":
                # 平台拒答：本单元已有确定结果（重试不会变），不判读；指标记 unknown(platform_refused)
                at.judgment = {"refused": True}
                at.is_valid = True
                valid = at
            elif at.acquisition_status == "complete":
                # A judge outage must not trigger a new paid observation.
                at.error = "judge_pending"
                s.add(at)
                s.commit()
                if _finish_judgment(s, ps, at, gw, pr.prompt, sub):
                    valid = at
                break
            s.add(at)
            if valid:
                ps.status = "done"
            elif ob.error in FATAL_OBSERVATION_ERRORS or n == base + max_attempts:
                ps.status = "failed"
            s.commit()
            if valid or ob.error in FATAL_OBSERVATION_ERRORS:
                if ob.error:
                    fatal = ob.error  # 登录失效/验证码：停止整批，剩余单元保留 planned
                break
            if pause_s:
                time.sleep(pause_s)
        ps.status = "done" if valid else "failed"
        stats["done" if valid else "failed"] += 1
        if valid is not None and valid.response_kind == "refusal":
            stats["refused"] = stats.get("refused", 0) + 1
        s.commit()
        cd = pacing.record_outcome(
            profile,
            skey,
            refused=valid is not None and valid.response_kind == "refusal",
            captcha=fatal == "captcha_required",
        )
        if cd and not fatal:
            # 重新生成后仍拒答：账号可能已被限制 → 停批冷却（不继续硬试，负责人 2026-12-11 要求）
            paused = {"reason": cd["reason"], "resume_after": cd["until"]}
            log.warning("platform refusal on %s; cooldown until %s", profile, cd["until"])
            break
        if fatal:
            log.warning(
                "observation needs human: %s; stop remaining samples for run %s", fatal, run.id
            )
            break
    left = s.scalar(
        select(func.count())
        .select_from(PlannedSample)
        .where(PlannedSample.run_id == run.id, PlannedSample.status == "planned")
    )
    if deferred and not fatal and not paused and left:
        paused = {"reason": "dedupe_wait", "resume_after": min(deferred)}
    if fatal and left:
        # 需要真人（验证码/登录失效）：持久化为 needs_user，页面/值守可等待真人后补采
        run.status = "needs_user"
        stats["needs_user"] = fatal
    elif paused and left:
        run.status = "paused"
        snap = dict(run.snapshot or {})
        snap["pause"] = {
            **paused,
            "profile": profile,
            "resume_after_iso": datetime.fromtimestamp(paused["resume_after"], UTC).isoformat(),
        }
        run.snapshot = snap
        stats["paused"] = snap["pause"]
    else:
        run.status = "done" if not left else "partial"
    s.flush()
    return stats


def due_paused_runs(s: Session) -> list:
    """到点可以续跑的暂停 run（冷却/会话休息结束）。一次只取一个：同账号串行、慢节奏。"""
    now = time.time()
    for r in s.scalars(select(Run).where(Run.status == "paused").order_by(Run.created_at)):
        if r.purpose in {"retest", "retest_base"}:
            if os.getenv("GEO_AUTO_RETEST") != "1":
                continue
            if r.purpose == "retest_base" and os.getenv("GEO_RETEST_API_BASELINE") != "1":
                continue
        p = (r.snapshot or {}).get("pause") or {}
        if float(p.get("resume_after") or 0) <= now:
            pf = p.get("profile") or "qwen"
            try:
                key = registry.key_for_profile(pf)
            except registry.SurfaceNotReady:
                key = pf
            if pacing.gate(pf, key)["ok"]:
                return [r]
    return []


def resume_paused(s: Session, gw: ModelGateway | None = None) -> str | None:
    """调度调用：续跑一个到点的暂停 run（同步执行，调度线程里一次推进一个）。"""
    runs = due_paused_runs(s)
    if not runs:
        return None
    run = s.scalar(
        select(Run)
        .where(Run.id == runs[0].id, Run.status == "paused")
        .execution_options(populate_existing=True)
        .with_for_update(skip_locked=True)
    )
    if run is None:
        return None
    from geo.observations.retest import is_pre_publication
    from geo.planning.loop import prepub_claim_valid

    if is_pre_publication(run) and not prepub_claim_valid(s, run):
        run.status = "cancelled"
        s.commit()
        return None
    run.status = "running"
    s.commit()
    run_all_surfaces(s, run, gw or ModelGateway(), s.get(Subject, run.subject_id))
    s.commit()
    return str(run.id)


def _bind_account(s: Session, conn: Connection | None, observed: dict | None) -> None:
    """连接还只有占位标签（default / profile 名，尚未登记实际账号）时，把页面上**实际读到**的账号登记为该连接的
    账号身份（样本里记 account_bound=true 可追溯）。之后读到别的账号 → 核对为 deviated（换账号应新建连接）；
    读不到账号仍是 unknown——不放宽成“profile 绑定就等于同一账号”。"""
    seen = str((observed or {}).get("account") or "").strip()[:128]
    if conn is None or not seen or conn.account_label not in ("default", conn.profile):
        return
    clash = s.scalar(
        select(Connection.id).where(
            Connection.surface_id == conn.surface_id,
            Connection.account_label == seen,
            Connection.id != conn.id,
        )
    )
    if clash is not None:  # 该账号已登记在另一个连接上：不改，按核对规则处理
        return
    conn.account_label = seen
    observed["account_bound"] = True


def _protocol(requested: dict, observed: dict, account_label: str | None = None) -> str:
    """requested/observed 逐项核对：关键字段读不到→unknown（不冒充 matched）；账号按连接绑定核对。"""
    if not observed:
        return "unknown"
    fields = list(requested.get("comparison_fields", []))
    if requested.get("track") == "api_answer" and "adapter" not in fields:
        fields.append("adapter")
    for k in fields:
        if k == "account":
            seen = str(observed.get("account") or "").strip()
            if not seen:
                return "unknown"
            if account_label and seen.lower() != str(account_label).strip().lower():
                return "deviated"
            continue
        if observed.get(k) is None:
            return "unknown"
        if observed[k] != requested.get(k):
            return "deviated"
    return "matched"


def _judge(gw: ModelGateway, prompt: str, answer: str, sub: Subject) -> dict:
    j = judge_answer(gw, prompt, answer, sub.name, aliases_for(sub))
    return {
        "mention": j.mention,
        "recommended": j.recommended,
        "conditional": j.conditional,
        "label": j.label,
        "evidence": j.evidence,
        "rank": j.rank,
        "judge_version": j.judge_version,
        "note": j.note,
    }


def sample_rows(s: Session, run_id):
    """Return one row per planned unit, including units without attempts."""
    # Two bounded queries. Never join attempts into the denominator: retries
    # must not multiply rows, and unattempted units must remain visible.
    units = s.execute(
        select(
            PlannedSample,
            PromptRevision,
            Query,
            Surface.key,
            StandardConfig.config["citation_capability"].as_string(),
        )
        .join(PromptRevision, PromptRevision.id == PlannedSample.prompt_revision_id)
        .join(Query, Query.id == PromptRevision.query_id)
        .join(Surface, Surface.id == PlannedSample.surface_id)
        .join(StandardConfig, StandardConfig.id == PlannedSample.standard_config_id)
        .join(Run, Run.id == PlannedSample.run_id)
        # A historical cross-subject reference is outside this population.
        .where(PlannedSample.run_id == run_id, PlannedSample.id.in_(owned_units(run_id)))
        .order_by(PlannedSample.replicate_index, PlannedSample.panel, PlannedSample.id)
    ).all()
    by_unit: dict = {}
    for attempt in s.scalars(
        select(SampleAttempt)
        .join(PlannedSample, PlannedSample.id == SampleAttempt.planned_sample_id)
        .where(PlannedSample.run_id == run_id)
        .order_by(SampleAttempt.planned_sample_id, SampleAttempt.attempt_no)
    ):
        by_unit.setdefault(attempt.planned_sample_id, []).append(attempt)

    for ps, pr, q, key, capability in units:
        yield ps, pr, q, key, capability, by_unit.get(ps.id, [])


def _other_valid_reason(at: SampleAttempt) -> str:
    # Preserve diagnostics for inconsistent legacy data without counting the
    # same planned answer twice. The earliest confirmed attempt takes precedence.
    if at.citations_complete is not True:
        return "citations_incomplete"
    if at.protocol_match != "matched":
        return f"protocol_{at.protocol_match or 'unknown'}"
    return "duplicate_valid"


def sample_records(s: Session, run: Run) -> list[SampleRecord]:
    """把计划单元转为指标记录：每个单元只取有效结果；没有有效结果的按失败记入 unknown。

    panel/意图/推荐资格/问题族取自 run.snapshot（7.4 运行快照）：之后重新推荐归并问题族时，
    历史 run 的口径与前后配对不会被追溯改写；老 run 没有快照时回退到当前库。
    """
    snap_items = {
        str(it.get("prompt_revision_id")): it for it in ((run.snapshot or {}).get("items") or [])
    }
    out = []
    for ps, pr, q, surface_key, capability, attempts in sample_rows(s, run.id):
        snap = snap_items.get(str(pr.id))
        valid = next((a for a in attempts if a.is_valid), None)
        intent = snap.get("intent", q.intent) if snap else q.intent
        family_id = snap.get("family_id", str(q.family_id)) if snap else str(q.family_id)
        panel = snap.get("panel", ps.panel) if snap else ps.panel
        eligible = (
            snap.get("recommendation_eligible", q.recommendation_eligible)
            if snap
            else q.recommendation_eligible
        )
        group = (
            "brand"
            if intent == "品牌核验"
            else "knowledge"
            if intent == "知识/信源"
            else "recommendation"
        )
        base = {
            "planned_id": str(ps.id),
            "family_id": str(family_id),
            "query_id": str(q.id),
            "surface_key": surface_key,
            "citation_capable": capability != "none",
            "prompt_revision_id": str(pr.id),
            "config_id": str(ps.standard_config_id),
            "connection_id": str(ps.connection_id),
            "replicate_index": ps.replicate_index,
            "prompt": pr.prompt,
            "priority": (snap or {}).get("priority", pr.priority),
            "panel": panel,
            "intent_group": group,
            "recommendation_eligible": eligible,
            "data_origin": run.data_origin,
        }
        if valid is None:
            last = attempts[-1] if attempts else None
            out.append(
                SampleRecord(
                    **base,
                    acquisition_status="failed",
                    turn_finished=False,
                    text_complete=False,
                    error=(last.error if last else "not_run") or "unknown",
                )
            )
            continue
        j = valid.judgment if isinstance(valid.judgment, dict) else {}
        observed = valid.observed_config or {}
        citations, intact = normalize_citations(valid.citations)
        complete = valid.citations_complete if intact and capability != "none" else None
        out.append(
            SampleRecord(
                **base,
                acquisition_status=valid.acquisition_status,
                turn_finished=bool(valid.turn_finished),
                text_complete=bool(valid.text_complete),
                protocol_match=valid.protocol_match or "unknown",
                refused=valid.response_kind == "refusal" or is_refusal(valid.answer_text),
                mention=j.get("mention") if type(j.get("mention")) is bool else None,
                recommended=j.get("recommended") if type(j.get("recommended")) is bool else None,
                observed_model=observed.get("model"),
                observed_search=observed.get("network_search"),
                observed_region=observed.get("region"),
                judge_version=j.get("judge_version"),
                judgment=j,
                citations=citations,
                conditional=j.get("conditional") is True,
                citations_complete=complete,
                has_citation=bool(citations) if complete else None,
                attempt_id=str(valid.id),
                answer_text=valid.answer_text or "",
                extra_valid_reasons=[
                    _other_valid_reason(a) for a in attempts if a.is_valid and a.id != valid.id
                ],
            )
        )
    return out


def refill_failed(s: Session, run: Run) -> int:
    """局部故障补采：把失败单元放回待执行队列（同一计划单元，新增尝试；不新建单元，分母不变）。"""
    n = 0
    for ps in s.scalars(
        select(PlannedSample).where(
            PlannedSample.run_id == run.id, PlannedSample.status == "failed"
        )
    ):
        ps.status = "planned"
        n += 1
    if n:
        from sqlalchemy import or_

        from geo.storage.models import Retest

        run.status = "running"
        # A completed comparison is a snapshot. Reopening either panel
        # invalidates it even if the run later goes back to done.
        for rt in s.scalars(
            select(Retest)
            .where(
                Retest.subject_id == run.subject_id,
                Retest.status == "done",
                or_(Retest.baseline_run_id == run.id, Retest.run_id == run.id),
            )
            .order_by(Retest.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ):
            reasons = list(
                dict.fromkeys([*(rt.comparison.get("learning_exclusions") or []), "run_refilled"])
            )
            rt.comparison = {
                **rt.comparison,
                "learning_eligible": False,
                "learning_exclusions": reasons,
            }
    s.flush()
    return n
