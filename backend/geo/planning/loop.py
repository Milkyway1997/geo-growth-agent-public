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
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.publish.evidence import live_publication_filters
from geo.storage.models import (
    Action,
    ContentItem,
    PromptRevision,
    Publication,
    Query,
    Retest,
    Run,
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
    s: Session, sub_id: uuid.UUID, before: datetime, family_id: str | None, action: Action
):
    """发布前最近一次含该问题族（或行动证据问题）的真实 run。
    按既有策略优先 API。复测在与基线相同的平台上进行，不假定 API 等价于消费端。"""
    from geo.observations.retest import common_panel, run_surface_keys
    from geo.platforms.registry import track_of

    first = None
    for run in s.scalars(
        select(Run)
        .where(
            Run.subject_id == sub_id,
            Run.data_origin == "live",
            Run.created_at <= before,
            Run.status == "done",
            Run.purpose.notin_(("retest", "retest_base")),
        )
        .order_by(Run.created_at.desc())
        .limit(20)
    ):
        panel = _family_revisions(s, run, family_id) if family_id else common_panel(s, action, run)
        if not panel:
            continue
        if any(track_of(k) == "api_answer" for k in run_surface_keys(s, run)):
            return run, panel
        first = first or (run, panel)
    return first or (None, [])


def schedule_retests(s: Session, pub: Publication) -> list[Retest]:
    """发布回读通过后调用；返回新建的复测（已存在则返回空列表）。"""
    from geo.channels.registry import load
    from geo.observations.retest import pick_control
    from geo.planning.service import control_for_action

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
    base, panel = _baseline(s, action.subject_id, when, fam, action)
    if base is None and pub.verified_at and pub.verified_at > when:
        # Backfill can have only a post-publication reference. Keep the check
        # schedule, but the comparison must mark it ineligible for learning.
        base, panel = _baseline(s, action.subject_id, pub.verified_at, fam, action)
    if base is None:
        log.info("publication %s 找不到含该问题的基线 run，不安排复测", pub.id)
        return []
    ctl_fam = control_for_action(s, action)
    control = _family_revisions(s, base, ctl_fam)[:MAX_CONTROL] if ctl_fam else []
    if not control:
        control = pick_control(s, base, panel)
    from geo.observations.retest import api_track_ready, start_baseline_run

    if api_track_ready():  # d0 基线：API 轨道、每题 3 次；由调度线程尽快采样
        base = start_baseline_run(
            s,
            s.get(Subject, action.subject_id),
            [*panel, *control],
            query_set_id=base.query_set_id,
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
    base = s.get(Run, rt.baseline_run_id)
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
    run = start_retest_run(s, rt) if rt.run_id is None else s.get(Run, rt.run_id)
    if run.status == "planned":
        run.status = "running"
        s.commit()
        try:
            (sample or run_all_surfaces)(s, run, gw, s.get(Subject, rt.subject_id))
        except Exception:
            s.rollback()
            if run.status == "running":
                run.status = "partial"
                s.commit()
            raise
        s.commit()
    if run.status != "done":
        return "running"
    compare(s, rt)
    s.flush()
    return rt.status


def pending_baselines(s: Session, now: datetime | None = None) -> list[Run]:
    """已建好、还没采完的 d0 基线（API 轨道，不占浏览器）；因每日额度用尽而延后的，到点再采。"""
    now = now or datetime.now(UTC)
    out = []
    for run in s.scalars(
        select(Run)
        .where(Run.purpose == "retest_base", Run.status == "planned")
        .order_by(Run.created_at)
    ):
        after = (run.snapshot or {}).get("retry_after")
        if after and datetime.fromisoformat(after) > now:
            continue
        out.append(run)
    return out


def _next_budget_day(now: datetime) -> datetime:
    """每日额度按本地日历日重置：次日 00:10（本地时区）之后再采。"""
    local = now.astimezone().replace(tzinfo=None)
    nxt = (local + timedelta(days=1)).replace(hour=0, minute=10, second=0, microsecond=0)
    return nxt.astimezone(UTC)


def process_due_retests(
    s: Session, gw=None, limit: int = 1, sample=None, *, collect_baselines: bool = True
) -> int:
    """调度线程每次 tick 调用：先采一个待采的 d0 基线（API 轨道），再推进到期复测，一次最多 limit 个
    （网页端复测要占用浏览器，串行慢慢来）。"""
    if gw is None:
        from geo.model_gateway.gateway import ModelGateway

        gw = ModelGateway()
    n = 0
    from geo.model_gateway.usage import BudgetExceeded

    for run in pending_baselines(s)[:1] if collect_baselines else []:
        claimed = s.scalar(
            select(Run)
            .where(Run.id == run.id, Run.status == "planned")
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if claimed is None:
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
        except BudgetExceeded:
            # 每日额度用尽：已采的保留，剩余单元仍是 planned；基线延到次日续采，不拿半截基线去对比
            s.rollback()
            run = s.get(Run, run.id)
            run.status = "planned"
            run.snapshot = {
                **(run.snapshot or {}),
                "retry_after": _next_budget_day(datetime.now(UTC)).isoformat(),
            }
            s.commit()
            log.info("baseline run %s 额度用尽，次日续采", run.id)
        except Exception:
            s.rollback()
            log.exception("baseline run %s 采样失败", run.id)
            if run.status == "running":
                run.status = "partial"
                s.commit()
    advanced = 0
    for rt in due_retests(s):
        if advanced >= limit:
            break
        if not _can_advance(s, rt):
            continue
        try:
            advance_retest(s, rt, gw, sample)
            s.commit()
            n += 1
            advanced += 1
        except Exception:
            s.rollback()
            log.exception("retest %s 推进失败", rt.id)
    return n
