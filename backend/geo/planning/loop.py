"""闭环自动衔接：发布回读通过 → 自动安排复测（含对照组）→ 调度到期复测 → 写入效果记忆。

- 只有 verification == "passed" 的发布才安排复测（“工具返回成功”不算发布完成）。
- 只对**真实渠道**的发布安排（测试 CMS 不公开，AI 看不到，复测没有意义）。
- 每个发布安排两次：d7（主观察期，用于学习）、d14（持续性）。
- 处理组 = 该问题族在基线 run 里的问题版本；对照组 = 计划里配对的对照问题族（没有计划时自动挑不同问题族）。
- 幂等：同一发布已有复测就不再创建；复测运行等待真人（验证码/登录失效）时保持 running，处理后下次调度继续。
- 优先匹配发布前已完成的观测。可选的发布后 d0 参照单独标记，仅供诊断。
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from geo.jobs.errors import failure_summary
from geo.model_gateway.usage import BudgetExceeded, MissingUsage
from geo.publish.evidence import live_publication_filters
from geo.storage.models import (
    Action,
    ChannelAccount,
    ContentItem,
    ContentVersion,
    PlannedSample,
    PromptRevision,
    Publication,
    PublishOperation,
    Query,
    Retest,
    Run,
    SampleAttempt,
    Subject,
)

log = logging.getLogger("geo.loop")
HORIZONS = (
    ("d7", 7),
    ("d14", 14),
)  # 立即复测看不出效果（平台还没收录），只增加采样负担与验证码风险，不做
MAX_CONTROL = 6


def _family_revisions(s: Session, run: Run, family_id: str) -> list[uuid.UUID]:
    out = []
    for it in (run.snapshot or {}).get("items") or []:
        fid = it.get("family_id")
        if fid is None:
            pr = s.get(PromptRevision, uuid.UUID(it["prompt_revision_id"]))
            fid = str(s.get(Query, pr.query_id).family_id)
        if fid == family_id:
            out.append(uuid.UUID(it["prompt_revision_id"]))
    return out


def _baseline(
    s: Session,
    sub_id: uuid.UUID,
    before: datetime,
    family_id: str | None,
    action: Action,
    *,
    include_prepub: bool = True,
    publication: Publication | None = None,
):
    """优先本行动的有效专采，再找单入口常规基线。混合或配置过期的面板仅作题目来源。"""
    from geo.observations.retest import api_config_current, common_panel, run_surface_keys
    from geo.platforms.registry import track_of

    regular = Run.purpose.notin_(("retest", "retest_base"))
    # 发布前基线只给它自己的行动用：别的行动的基线题少，对照组可能正是那次发布的处理组。
    prepub = and_(
        Run.purpose == "retest_base",
        Run.snapshot["phase"].as_string() == "pre_publication",
        Run.snapshot["action_id"].as_string() == str(action.id),
        Run.created_at >= before - PREPUB_FRESH,
        Run.created_at < before,
        ~select(SampleAttempt.id)
        .join(PlannedSample, PlannedSample.id == SampleAttempt.planned_sample_id)
        .where(
            PlannedSample.run_id == Run.id,
            SampleAttempt.is_valid.is_(True),
            func.coalesce(SampleAttempt.ended_at, SampleAttempt.started_at) >= before,
        )
        .exists(),
    )
    first = stale = None
    for run in s.scalars(
        select(Run)
        .where(
            Run.subject_id == sub_id,
            Run.data_origin == "live",
            Run.created_at <= before,
            Run.status == "done",
            or_(regular, prepub) if include_prepub else regular,
        )
        .order_by((Run.purpose == "retest_base").desc(), Run.created_at.desc(), Run.id)
        .limit(20)
    ):
        panel = _family_revisions(s, run, family_id) if family_id else common_panel(s, action, run)
        if not panel:
            continue
        if run.purpose == "retest_base":
            expected = (
                _binding(publication.item_id, publication.published_version, publication.target_key)
                if publication
                else None
            )
            if _usable_prepub(s, run, expected):
                return run, panel
            continue
        keys = run_surface_keys(s, run)
        if len(keys) != 1:
            stale = stale or (run, panel)
        elif track_of(keys[0]) == "api_answer":
            if api_config_current(s, run) is True:
                return run, panel
            stale = stale or (run, panel)
        else:
            first = first or (run, panel)
    return first or stale or (None, [])


def _control(s: Session, action: Action, base: Run, panel: list[uuid.UUID]) -> list[uuid.UUID]:
    from geo.observations.retest import pick_control
    from geo.planning.service import control_for_action

    ctl_fam = control_for_action(s, action)
    control = _family_revisions(s, base, ctl_fam)[:MAX_CONTROL] if ctl_fam else []
    return control or pick_control(s, base, panel)


def _api_current(s: Session, run: Run) -> bool:
    """只用单一 API 入口且配置仍一致的基线进行配对。"""
    from geo.observations.retest import api_config_current, run_surface_keys
    from geo.platforms.registry import track_of

    keys = run_surface_keys(s, run)
    return (
        len(keys) == 1 and track_of(keys[0]) == "api_answer" and api_config_current(s, run) is True
    )


def schedule_retests(s: Session, pub: Publication) -> list[Retest]:
    """发布回读通过后调用；返回新建的复测（已存在则返回空列表）。"""
    from geo.channels.registry import load

    if pub.verification != "passed" or pub.target_key not in load()["channels"]:
        return []
    # Serialize registration and readback scheduling on the same publication.
    if not s.scalar(
        select(Publication.id)
        .where(Publication.id == pub.id, *live_publication_filters())
        .with_for_update()
    ):
        return []
    if (pub.declaration or {}).get("guard_violations"):
        return []
    if s.scalar(select(Retest).where(Retest.publication_id == pub.id)):
        return []
    item = s.get(ContentItem, pub.item_id)
    action = s.get(Action, item.action_id) if item and item.action_id else None
    if action is None or action.subject_id != item.subject_id:
        return []
    fam = action.cluster.removeprefix("topic:") if action.cluster.startswith("topic:") else None
    when = pub.updated_at or pub.verified_at or datetime.now(UTC)
    base, panel = _baseline(s, action.subject_id, when, fam, action, publication=pub)
    if base is None and pub.verified_at and pub.verified_at > when:
        # Backfill can have only a post-publication reference. Keep the check
        # schedule, but the comparison must mark it ineligible for learning.
        base, panel = _baseline(
            s, action.subject_id, pub.verified_at, fam, action, include_prepub=False
        )
    if base is None:
        log.info("publication %s 找不到含该问题的基线 run，不安排复测", pub.id)
        return []
    control = _control(s, action, base, panel)
    from geo.observations.retest import api_track_ready, run_surface_keys, start_baseline_run

    if len(run_surface_keys(s, base)) != 1 and not api_track_ready():
        return []  # Mixed panels cannot supply a single comparable endpoint.
    # 已有发布前、配置一致的 API 基线（含内容可发布时专采的那次）就用它：d7 才能进入效果记忆。
    # 只有找不到时才补发布后 d0（API 轨道、每题 3 次，由调度线程尽快采样）——它仅供诊断。
    if api_track_ready() and not _api_current(s, base):
        base = start_baseline_run(
            s,
            s.get(Subject, action.subject_id),
            [*panel, *control],
            query_set_id=base.query_set_id,
            action_id=action.id,
        )
    out = []
    for kind, days in HORIZONS:
        rt = Retest(
            subject_id=action.subject_id,
            action_id=action.id,
            publication_id=pub.id,
            baseline_run_id=base.id,
            prompt_revision_ids=[str(p) for p in panel],
            control_revision_ids=[str(p) for p in control],
            kind=kind,
            due_at=when + timedelta(days=days),
        )
        s.add(rt)
        out.append(rt)
    s.flush()
    return out


def due_retests(s: Session, now: datetime | None = None) -> list[Retest]:
    now = now or datetime.now(UTC)
    return list(
        s.scalars(
            select(Retest)
            .where(Retest.status.in_(["planned", "running"]), Retest.due_at <= now)
            .order_by(Retest.due_at)
        )
    )


def _can_advance(s: Session, rt: Retest) -> bool:
    if rt.status not in {"planned", "running"} or not rt.baseline_run_id:
        return False
    if _waiting(rt.comparison, datetime.now(UTC)):
        return False
    if rt.publication_id and not s.scalar(
        select(Publication.id)
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .join(Action, Action.id == ContentItem.action_id)
        .where(
            Publication.id == rt.publication_id,
            *live_publication_filters(),
            ContentItem.subject_id == rt.subject_id,
            Action.id == rt.action_id,
            Action.subject_id == rt.subject_id,
            Publication.remote_url.is_not(None),
        )
    ):
        return False
    if not rt.publication_id and not s.scalar(
        select(Action.id).where(Action.id == rt.action_id, Action.subject_id == rt.subject_id)
    ):
        return False
    base = s.get(Run, rt.baseline_run_id, populate_existing=True)
    if not base or base.status != "done" or base.subject_id != rt.subject_id:
        return False
    if rt.run_id is None:
        return True
    run = s.get(Run, rt.run_id)
    return bool(run and run.subject_id == rt.subject_id and run.status in {"planned", "done"})


def advance_retest(s: Session, rt: Retest, gw, sample=None) -> str:
    """已落库的 planned 可以续采。paused/partial/needs_user 不结算，避免把半轮结果写入学习。"""
    from geo.observations.executor import run_all_surfaces
    from geo.observations.retest import compare, start_retest_run

    # Recheck after acquiring the row. The claim survives commits inside sampling.
    locked = s.scalar(
        select(Retest)
        .where(Retest.id == rt.id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if locked is None or not _can_advance(s, locked):
        return "done" if rt.status == "done" else "running"
    if rt.run_id is None:
        from geo.platforms.registry import SurfaceNotReady

        try:
            run = start_retest_run(s, rt)
        except SurfaceNotReady as e:
            return _not_started(s, rt, e.args[0] if e.args and type(e.args[0]) is str else "")
    else:
        # A refill or another worker can update a Run independently of its Retest.
        run = s.scalar(
            select(Run)
            .where(
                Run.id == rt.run_id,
                Run.subject_id == rt.subject_id,
                Run.purpose == "retest",
                Run.status.in_(("planned", "done")),
            )
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if run is None:
            return "running"
    if run.status == "planned":
        run.status = "running"
        s.commit()
        try:
            (sample or run_all_surfaces)(s, run, gw, s.get(Subject, rt.subject_id))
        except BudgetExceeded as exc:
            _budget_stop(s, run, exc, rt)
            return rt.status
        except Exception:
            s.rollback()
            if run.status == "running":
                run.status = "partial"
                s.commit()
            raise
        s.commit()
        if run.status == "done":
            # Sampling commits release the first claim. Another worker may already have compared.
            s.refresh(rt, with_for_update=True)
            if rt.run_id != run.id or not _can_advance(s, rt):
                return rt.status
    if run.status != "done":
        return "running"
    compare(s, rt, gw)
    s.flush()
    return rt.status


# 永久性原因：基线所用的 API 适配器/模型已变（新旧回答不能配对）、基线只能真人采。重试不会变好，标 blocked 不再每轮重试。
_PERMANENT = ("api_config_changed", "baseline_requires_manual_or_unavailable")
WAIT_RETRY = timedelta(minutes=30)  # 可恢复的原因（如 API Key 暂缺）：30 分钟后再试，不每轮刷日志


def _not_started(s: Session, rt: Retest, reason: str) -> str:
    """复测开不了：永久性原因标 blocked（页面说明原因，不写效果记录）；API Key 暂缺等可恢复原因保持待测。"""
    code = reason.split(":", 1)[0].split("（", 1)[0]
    if code not in (*_PERMANENT, "api_baseline_unavailable"):
        code = "surface_not_ready"
    comp = dict(rt.comparison or {})
    if code in _PERMANENT:
        comp.update(
            {
                "blocked": code,
                "blocked_detail": code,
                "learning_eligible": False,
                "learning_exclusions": [code],
                "note": "复测没有开始：基线与现在的测量配置不同（或只能真人采），前后回答不能配对；"
                "不写效果记录。之后的发布会在内容可发布时先采发布前基线。",
            }
        )
        rt.comparison, rt.status = comp, "blocked"
        log.info("retest %s blocked: %s", rt.id, code)
    else:
        comp["waiting"] = code
        comp["retry_after"] = (datetime.now(UTC) + WAIT_RETRY).isoformat()
        rt.comparison = comp
        log.info("retest %s waiting: %s", rt.id, code)
    s.flush()
    return rt.status


PREPUB_FRESH = timedelta(days=7)  # 发布前基线的有效期：超过就重采（离发布太远，同期变化掺进来）
PREPUB_ATTEMPTS = 2  # 同一行动 7 天内最多建 2 次（采样失败时重建一次，不无限重试）
PREPUB_ITEM_AGE = timedelta(days=14)  # 只为近 14 天起草/改过的可发布内容采


def prepub_worker_enabled() -> bool:
    """Match the API worker lifecycle before asking an operator to wait for sampling."""
    from geo.observations.retest import api_track_ready

    return (
        os.getenv("GEO_START_WORKER", "1") == "1"
        and os.getenv("GEO_START_SCHEDULER", "1") == "1"
        and api_track_ready()
    )


def _waiting(meta: dict | None, now: datetime) -> bool:
    retry = (meta or {}).get("retry_after")
    if retry is None:
        return False
    try:
        return datetime.fromisoformat(retry) > now
    except (TypeError, ValueError):
        return True  # Malformed legacy times cannot authorize a paid retry.


def _prepub_runs(s: Session, action: Action, now: datetime) -> list[Run]:
    return list(
        s.scalars(
            select(Run)
            .where(
                Run.subject_id == action.subject_id,
                Run.purpose == "retest_base",
                Run.data_origin == "live",
                Run.created_at >= now - PREPUB_FRESH,
                Run.snapshot["phase"].as_string() == "pre_publication",
                Run.snapshot["action_id"].as_string() == str(action.id),
            )
            .order_by(Run.created_at.desc(), Run.id)
            .execution_options(populate_existing=True)
        )
    )


def prepub_baseline_state(
    s: Session, action: Action, now: datetime | None = None, *, item: ContentItem | None = None
) -> str | None:
    """该行动的发布前基线：ready（已采完、配置一致）| sampling（几分钟内采完）|
    deferred（当日额度用尽，次日续采：不拦发布）| None（没有）。"""
    now = now or datetime.now(UTC)
    binding = _binding(item.id, item.current_version, action.target) if item else None
    return _prepub_state(s, _prepub_runs(s, action, now), now, binding)


def _usable_prepub(s: Session, run: Run, expected: dict | None) -> bool:
    """A finished run can contain only failed units. It must also match the published revision."""
    binding = run.snapshot.get("prepub_item")
    if expected is not None:
        if binding is None and expected["version"] != 1:
            return False
        if binding is not None and binding != expected:
            return False
    return (
        _api_current(s, run)
        and s.scalar(
            select(SampleAttempt.id)
            .join(PlannedSample, PlannedSample.id == SampleAttempt.planned_sample_id)
            .where(PlannedSample.run_id == run.id, SampleAttempt.is_valid.is_(True))
            .limit(1)
        )
        is not None
    )


def _prepub_state(
    s: Session, runs: list[Run], now: datetime, expected: dict | None = None
) -> str | None:
    for run in runs:
        if expected and run.snapshot.get("prepub_item") not in (None, expected):
            continue
        if run.status == "done" and _usable_prepub(s, run, expected):
            return "ready"
        if run.status == "running":
            return "sampling"
        if run.status in {"needs_user", "paused"}:
            return "deferred"
        if run.status == "planned":
            return "deferred" if _waiting(run.snapshot, now) else "sampling"
    return None


def _candidates(now: datetime):
    """Use the current revision and owner both when queueing and immediately before claiming."""
    account = select(ChannelAccount.id).where(
        ChannelAccount.subject_id == Action.subject_id,
        ChannelAccount.channel_key == Action.target,
        ChannelAccount.role == "secondary",
        ChannelAccount.status.in_(("active", "login_required")),
    )
    submitted = select(PublishOperation.id).where(
        PublishOperation.publication_id == Publication.id,
        PublishOperation.kind == "agent",
        PublishOperation.phase.in_(("committing", "committed")),
        PublishOperation.expected_outcome["mode"].astext.is_distinct_from("draft"),
    )
    receipt = select(Publication.id).where(
        Publication.item_id == ContentItem.id,
        or_(
            submitted.exists(),
            and_(*live_publication_filters()),
            and_(
                Publication.target_key == Action.target,
                Publication.remote_state.in_(("published", "pending", "processing")),
            ),
        ),
    )
    return (
        select(ContentItem, ContentVersion.check_report)
        .join(Action, Action.id == ContentItem.action_id)
        .join(
            ContentVersion,
            and_(
                ContentVersion.item_id == ContentItem.id,
                ContentVersion.version == ContentItem.current_version,
            ),
        )
        .where(
            ContentItem.status == "ready",
            ContentVersion.created_at >= now - PREPUB_ITEM_AGE,
            Action.subject_id == ContentItem.subject_id,
            Action.status.in_(("open", "in_progress")),
            account.exists(),
            ~receipt.exists(),
        )
        .execution_options(populate_existing=True)
    )


def _lock_action(s: Session, action_id, subject_id, *, skip_locked: bool = False) -> Action | None:
    return s.scalar(
        select(Action)
        .where(Action.id == action_id, Action.subject_id == subject_id)
        .with_for_update(skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    )


def _binding(item_id, version, channel) -> dict:
    return {"id": str(item_id), "version": version, "channel": channel}


def ensure_prepub_baselines(s: Session, now: datetime | None = None, max_new: int = 1) -> int:
    """扫描可发布内容。发布入口正在处理的行动留到下一轮。"""
    from geo.observations.retest import api_track_ready

    if not api_track_ready():
        return 0
    now = now or datetime.now(UTC)
    made = 0
    for item in s.scalars(_candidates(now).order_by(ContentItem.created_at, ContentItem.id)):
        if made >= max_new:
            break
        made += ensure_prepub_for_item(s, item, now, skip_locked=True)
    return made


def ensure_prepub_for_item(
    s: Session, item: ContentItem, now: datetime | None = None, *, skip_locked: bool = False
) -> bool:
    """按行动串行化，锁内复核资质、既有任务和七天尝试次数。"""
    from geo.content.quality import publish_block
    from geo.observations.retest import api_track_ready, start_baseline_run

    if not item.action_id or not api_track_ready():
        return False
    action = _lock_action(s, item.action_id, item.subject_id, skip_locked=skip_locked)
    if not action:
        return False
    now = now or datetime.now(UTC)
    row = s.execute(
        _candidates(now).where(ContentItem.id == item.id, ContentItem.action_id == action.id)
    ).one_or_none()
    if not row or publish_block(row[0].status, row[1]):
        return False
    runs = _prepub_runs(s, action, now)
    binding = _binding(item.id, item.current_version, action.target)
    if len(runs) >= PREPUB_ATTEMPTS or _prepub_state(s, runs, now, binding):
        return False
    fam = action.cluster.removeprefix("topic:") if action.cluster.startswith("topic:") else None
    base, panel = _baseline(s, action.subject_id, now, fam, action, include_prepub=False)
    if base is None:
        return False
    control = _control(s, action, base, panel)
    run = start_baseline_run(
        s,
        s.get(Subject, action.subject_id),
        [*panel, *control],
        query_set_id=base.query_set_id,
        phase="pre_publication",
        action_id=action.id,
    )
    run.snapshot = {
        **run.snapshot,
        "prepub_item": binding,
    }
    s.flush()
    log.info("content %s 可发布：已建发布前基线（%d+%d 题）", item.id, len(panel), len(control))
    return True


def prepub_claim_valid(s: Session, run: Run, now: datetime | None = None) -> bool:
    """Call under the Run lock. Never charge a deferred panel for an obsolete draft."""
    from geo.content.quality import publish_block
    from geo.observations.retest import (
        active_api_surface,
        api_track_ready,
        is_pre_publication,
        run_surface_keys,
    )

    now = now or datetime.now(UTC)
    if (
        run.purpose != "retest_base"
        or run.data_origin != "live"
        or not is_pre_publication(run)
        or not api_track_ready()
        or not now - PREPUB_FRESH <= run.created_at <= now
    ):
        return False
    try:
        action_id = uuid.UUID(str(run.snapshot.get("action_id")))
    except ValueError:
        return False
    action = _lock_action(s, action_id, run.subject_id)
    if not action or run_surface_keys(s, run) != [active_api_surface()] or not _api_current(s, run):
        return False
    rows = s.execute(_candidates(now).where(ContentItem.action_id == action.id)).all()
    binding = run.snapshot.get("prepub_item")
    # Pre-upgrade tasks did not bind a content version. Only an unambiguous original is usable.
    for item, report in rows:
        expected = _binding(item.id, item.current_version, action.target)
        if binding is None and (len(rows) != 1 or item.current_version != 1):
            continue
        if binding is not None and binding != expected:
            continue
        if not publish_block(item.status, report):
            return not any(
                other.id != run.id
                and (
                    other.status == "running"
                    or (other.status == "done" and _usable_prepub(s, other, expected))
                )
                for other in _prepub_runs(s, action, now)
            )
    return False


def pending_baselines(
    s: Session, now: datetime | None = None, *, prepub_only: bool = False
) -> list[Run]:
    """基线开关可单独领取预采，发布后的诊断仍需复测授权。"""
    now = now or datetime.now(UTC)
    query = select(Run).where(Run.purpose == "retest_base", Run.status == "planned")
    if prepub_only:
        query = query.where(Run.snapshot["phase"].as_string() == "pre_publication")
    return [
        run
        for run in s.scalars(query.order_by(Run.created_at, Run.id))
        if not _waiting(run.snapshot, now)
    ]


def _next_budget_day(now: datetime) -> datetime:
    """每日额度按本地日历日重置：次日 00:10（本地时区）之后再采。"""
    local = now.astimezone().replace(tzinfo=None)
    nxt = (local + timedelta(days=1)).replace(hour=0, minute=10, second=0, microsecond=0)
    return nxt.astimezone(UTC)


def _budget_stop(s: Session, run: Run, exc: BudgetExceeded, rt: Retest | None = None) -> None:
    """只有明确的每日预算耗尽可自动续采。账本异常、在途计费和未知原因均须人工核对。"""
    s.rollback()
    reason = exc.args[0] if len(exc.args) == 1 and type(exc.args[0]) is str else ""
    daily = not isinstance(exc, MissingUsage) and reason.startswith(
        ("今日 token 已达全局上限", "今日估算费用已达上限", "daily budget")
    )
    if rt is not None:
        s.refresh(rt, with_for_update=True)
        if rt.run_id != run.id or rt.status != "running":
            return
    s.refresh(run, with_for_update=True)
    if run.status not in {"running", "partial"}:
        return
    update = {"waiting": "daily_budget" if daily else "check_usage"}
    if daily:
        update["retry_after"] = _next_budget_day(datetime.now(UTC)).isoformat()
    snapshot = dict(run.snapshot or {})
    snapshot.pop("retry_after", None)
    run.snapshot = {**snapshot, **update}
    run.status = "planned" if daily else "needs_user"
    if rt is not None:
        comparison = dict(rt.comparison or {})
        comparison.pop("retry_after", None)
        rt.comparison = {**comparison, **update}
    s.commit()
    log.info("run %s 采样暂停 (%s)", run.id, update["waiting"])


def process_due_retests(
    s: Session,
    gw=None,
    limit: int = 1,
    sample=None,
    *,
    collect_baselines: bool = True,
    prepub_only: bool = False,
) -> int:
    """每轮先采至多一个基线，再推进到期复测。只授权预采时不领取 d0 或任何复测。"""
    from geo.observations.retest import api_track_ready, is_pre_publication

    if prepub_only and (not collect_baselines or not api_track_ready()):
        return 0
    if gw is None:
        from geo.model_gateway.gateway import ModelGateway

        gw = ModelGateway()
    n = 0
    for candidate in pending_baselines(s, prepub_only=prepub_only) if collect_baselines else []:
        run = s.scalar(
            select(Run)
            .where(Run.id == candidate.id, Run.purpose == "retest_base", Run.status == "planned")
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if run is None or _waiting(run.snapshot, datetime.now(UTC)):
            continue
        if is_pre_publication(run):
            if not api_track_ready():
                continue
            if not prepub_claim_valid(s, run):
                run.status = "cancelled"
                run.snapshot = {**run.snapshot, "cancelled_reason": "prepub_ineligible"}
                s.commit()
                continue
        elif prepub_only:
            continue
        run.status = "running"
        s.commit()
        try:
            if sample is None:
                from geo.observations.executor import run_all_surfaces

                sample = run_all_surfaces
            sample(s, run, gw, s.get(Subject, run.subject_id))
            s.commit()
            n += 1
        except BudgetExceeded as exc:
            _budget_stop(s, run, exc)
        except Exception as exc:  # noqa: BLE001 - isolate one job without exposing its traceback
            s.rollback()
            log.error("baseline run %s 采样失败 (%s)", run.id, failure_summary(exc))
            if run.status == "running":
                run.status = "partial"
                s.commit()
        break
    if prepub_only:
        return n
    advanced = 0
    for rt in due_retests(s):
        if advanced >= limit:
            break
        if not _can_advance(s, rt):
            continue
        try:
            status = advance_retest(s, rt, gw, sample)
            s.commit()
            if status in ("planned", "blocked"):  # 没开始采样（等 Key/配置已变）：不占本轮名额
                continue
            n += 1
            advanced += 1
        except Exception as exc:  # noqa: BLE001 - isolate one job without exposing its traceback
            s.rollback()
            log.error("retest %s 推进失败 (%s)", rt.id, failure_summary(exc))
    return n
