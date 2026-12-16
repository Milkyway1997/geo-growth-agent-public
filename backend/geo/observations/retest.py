"""复测：把发布结果与原问题串联。共同面板 = 基线 run 里与行动相关的同一批问题版本；
立即小批只验证链路与口径一致，延后复测按 due_at 触发。比较只对已知样本，缺失不填 0。"""

from __future__ import annotations

import os
import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.queries.planning import plan_run
from geo.storage.models import (
    Action,
    PlannedSample,
    PromptRevision,
    Publication,
    PublishOperation,
    Query,
    QuerySet,
    Retest,
    Run,
    SampleAttempt,
    Subject,
)


def common_panel(s: Session, action: Action, baseline: Run) -> list[uuid.UUID]:
    """行动证据里的问题文字 → 基线 run 中同一问题版本（不换题）。"""
    if action.subject_id != baseline.subject_id:
        return []
    wanted = {e.get("query") for e in (action.evidence or []) if e.get("query")}
    ids = [uuid.UUID(it["prompt_revision_id"]) for it in baseline.snapshot["items"]]
    found = (
        set(
            s.scalars(
                select(PromptRevision.id)
                .join(Query, Query.id == PromptRevision.query_id)
                .where(
                    Query.subject_id == baseline.subject_id,
                    PromptRevision.id.in_(ids),
                    PromptRevision.prompt.in_(wanted),
                )
            )
        )
        if wanted
        else set()
    )
    return [pid for pid in ids if pid in found]


def pick_control(
    s: Session, baseline: Run, panel: list[uuid.UUID], k: int | None = None
) -> list[uuid.UUID]:
    """对照组：基线里与处理组**不同问题族**的非品牌问题（本期不针对它们发内容），数量与处理组相当（最多 6）。
    顺序确定（按问题版本 id），保证同一基线每次挑选一致。"""
    ids = {uuid.UUID(it["prompt_revision_id"]) for it in baseline.snapshot["items"]}
    rows = s.execute(
        select(PromptRevision.id, Query.family_id, Query.intent)
        .join(Query, Query.id == PromptRevision.query_id)
        .where(PromptRevision.id.in_(ids), Query.subject_id == baseline.subject_id)
    ).all()
    wanted = set(panel)
    if not wanted or not wanted.issubset({pid for pid, _, _ in rows}):
        return []
    treated = {fam for pid, fam, _ in rows if pid in wanted}
    cands = sorted(
        (pid for pid, fam, intent in rows if fam not in treated and intent != "品牌核验"), key=str
    )
    return cands[: min(k or len(panel), 6)]


RETEST_PURPOSES = ("retest", "retest_base")  # 复测与复测专用基线：不进趋势/报告的常规监测
API_SURFACES = tuple(
    x.strip() for x in os.environ.get("GEO_API_SURFACES", "deepseek_api").split(",") if x.strip()
) or ("deepseek_api",)
API_SURFACE = API_SURFACES[0]
API_REPLICATES = 3  # API 每题问 3 次，前后两侧样本数一致，配对结果更稳


def active_api_surface() -> str | None:
    """当前可用的 API 轨道（按配置顺序）；没有则 None。"""
    from geo.platforms import registry

    for key in API_SURFACES:
        if registry.track_of(key) != "api_answer":
            continue
        try:
            registry.assert_ready(key)
            return key
        except registry.SurfaceNotReady:
            continue
    return None


def api_track_ready() -> bool:
    """API 轨道可用（Key 已配置、未停用）且显式开启 d0 API 基线（GEO_RETEST_API_BASELINE=1）。"""
    if os.environ.get("GEO_RETEST_API_BASELINE") != "1":
        return False
    return active_api_surface() is not None


PRE_PUBLICATION = (
    "pre_publication"  # 发布前基线（snapshot.phase）：采完早于发布，可作 d7 学习的基线
)
POST_PUBLICATION = "post_publication"  # 发布后 d0 参照：仅供诊断


def start_baseline_run(
    s: Session,
    sub: Subject,
    revision_ids: list,
    replicates: int = API_REPLICATES,
    query_set_id=None,
    *,
    phase: str = POST_PUBLICATION,
    action_id=None,
) -> Run:
    """在 API 轨道上为处理组+对照组建一个基线：每题问 replicates 次。
    phase=post_publication（d0）在发布之后，仅用于诊断，不进入学习；如已引用新链接会额外标识。
    phase=pre_publication 在内容可发布时就采，采完早于发布，d7 复测可据此进入效果记忆。"""
    from geo.observations.executor import ensure_target

    surface = active_api_surface()
    if surface is None:
        from geo.platforms import registry

        raise registry.SurfaceNotReady(f"api_track_unavailable:{list(API_SURFACES)}")
    qs = s.get(QuerySet, query_set_id) if query_set_id else None
    if qs is None:
        qs = s.scalar(
            select(QuerySet).where(QuerySet.subject_id == sub.id).order_by(QuerySet.version.desc())
        )
    _sf, conn, cfg = ensure_target(s, surface)
    run = plan_run(
        s,
        sub,
        qs,
        [(conn, cfg)],
        replicates=replicates,
        purpose="retest_base",
        only_revisions={uuid.UUID(str(x)) for x in revision_ids},
    )
    run.snapshot = {
        **(run.snapshot or {}),
        "phase": phase,
        **({"action_id": str(action_id)} if action_id else {}),
    }
    s.flush()
    return run


def is_pre_publication(run: Run | None) -> bool:
    return bool(run) and (run.snapshot or {}).get("phase") == PRE_PUBLICATION


def api_config_current(s: Session, run: Run) -> bool | None:
    """基线 run 里每个 API 轨道的标准配置是否仍是当前适配器的配置。
    True：一致（或不含 API 轨道）；False：适配器/模型已变，复测无法与它配对；None：Key 未配置等，暂时无法判断。"""
    from geo.observations.executor import ensure_target
    from geo.platforms import registry
    from geo.storage.models import Surface

    unknown = False
    for k in run_surface_keys(s, run):
        if registry.track_of(k) != "api_answer":
            continue
        try:
            _sf, _conn, cfg = ensure_target(s, k)
        except registry.SurfaceNotReady:
            unknown = True
            continue
        used = set(
            s.scalars(
                select(PlannedSample.standard_config_id)
                .join(Surface, Surface.id == PlannedSample.surface_id)
                .where(PlannedSample.run_id == run.id, Surface.key == k)
            )
        )
        if used != {cfg.id}:
            return False
    return None if unknown else True


def baseline_cites(s: Session, run: Run, url: str | None) -> bool:
    """基线回答是否已经引用了这次发布的页面（说明 d0 采样时页面已被收录，前后对比会低估效果）。"""
    if not url:
        return False
    from geo.publish.evidence import content_key

    target = content_key(url)  # 平台内容 ID 优先（同一篇的手机版/电脑版链接视为同一篇）
    for at in s.scalars(
        select(SampleAttempt)
        .join(PlannedSample, PlannedSample.id == SampleAttempt.planned_sample_id)
        .where(PlannedSample.run_id == run.id, SampleAttempt.is_valid)
    ):
        if any(
            c.get("kind") == "displayed_citation" and content_key(c.get("url") or "") == target
            for c in at.citations or []
        ):
            return True
    return False


def run_surface_keys(s: Session, run: Run) -> list[str]:
    from geo.storage.models import Surface

    return sorted(
        s.scalars(
            select(Surface.key)
            .join(PlannedSample, PlannedSample.surface_id == Surface.id)
            .where(PlannedSample.run_id == run.id)
            .distinct()
        )
    )


def start_retest_run(s: Session, rt: Retest, replicates: int | None = None) -> Run:
    """在与基线相同的（可自动采样的）平台上复测；基线是 API 轨道就用 API 轨道。基线含 API 轨道而 API 不可用时
    报 api_baseline_unavailable、保持待测。纯真人题单和不可用的平台不能改用其它账号自动提问。"""
    from geo.observations.executor import ensure_target
    from geo.platforms import registry

    sub = s.get(Subject, rt.subject_id)
    base = s.get(Run, rt.baseline_run_id) if rt.baseline_run_id else None
    if base and base.subject_id != rt.subject_id:
        raise ValueError("retest_subject_mismatch")
    # 用基线 run 当时的问题集，不用“最新问题集”：重建/刷新探索题后旧 revision 可能已不在最新集，
    # 否则 plan_run 会把复测过滤成 0 单元（审查 P2-5）。
    qs = s.get(QuerySet, base.query_set_id) if base and base.query_set_id else None
    if qs is None:
        qs = s.scalar(
            select(QuerySet).where(QuerySet.subject_id == sub.id).order_by(QuerySet.version.desc())
        )
    base_keys = run_surface_keys(s, base) if base else []
    targets = []
    unavailable_api = []
    for k in base_keys:
        if registry.is_manual_key(k):
            continue
        try:
            surface, conn, cfg = ensure_target(s, k)
        except registry.SurfaceNotReady:
            if registry.track_of(k) == "api_answer":
                unavailable_api.append(k)
            continue
        if registry.track_of(k) == "api_answer":
            baseline_configs = set(
                s.scalars(
                    select(PlannedSample.standard_config_id).where(
                        PlannedSample.run_id == base.id, PlannedSample.surface_id == surface.id
                    )
                )
            )
            if baseline_configs != {cfg.id}:
                raise registry.SurfaceNotReady(f"api_config_changed:{k}")
        targets.append((conn, cfg))
    if unavailable_api:
        # 混合基线（API+消费端）也要求 API 轨道可用；否则比较会缺一边，复测口径不完整。
        raise registry.SurfaceNotReady(
            f"api_baseline_unavailable:{unavailable_api}（API Key 恢复后到期复测自动继续）"
        )
    if not targets:
        raise registry.SurfaceNotReady("baseline_requires_manual_or_unavailable")
    run = plan_run(
        s,
        sub,
        qs,
        targets,
        replicates=replicates or (base.replicates if base else 1) or 1,
        purpose="retest",
        only_revisions={
            uuid.UUID(x) for x in [*rt.prompt_revision_ids, *(rt.control_revision_ids or [])]
        },
    )
    rt.run_id, rt.status = run.id, "running"
    s.flush()
    return run


def _learning_exclusions(s: Session, rt: Retest, base: Run, after: Run, out: dict) -> list[str]:
    from sqlalchemy import func

    reasons = []
    if rt.kind not in {"d7", "scheduled"}:
        reasons.append("not_primary_horizon")
    if base.purpose == "retest_base" and not is_pre_publication(base):
        reasons.append("post_publication_reference")
    if base.status != "done" or after.status != "done":
        reasons.append("incomplete_run")
    if base.data_origin != "live" or after.data_origin != "live":
        reasons.append("non_live")
    if len(out["surfaces"]) != 1:
        reasons.append("no_single_surface")
    if not out["paired"]["paired_known"]:
        reasons.append("no_known_pairs")
    if set(rt.prompt_revision_ids) & set(rt.control_revision_ids or []):
        reasons.append("overlap")
    if not any(x["control"]["paired_known"] for x in out["by_surface"].values()):
        reasons.append("no_matched_control")

    pub = s.get(Publication, rt.publication_id) if rt.publication_id else None
    from geo.publish.evidence import live_publication_filters
    from geo.storage.models import ContentItem

    if (
        not pub
        or not (pub.remote_url or "").strip()
        or not s.scalar(
            select(Publication.id)
            .join(ContentItem, Publication.item_id == ContentItem.id)
            .where(
                Publication.id == pub.id,
                *live_publication_filters(),
                ContentItem.action_id == rt.action_id,
                ContentItem.subject_id == rt.subject_id,
            )
        )
    ):
        reasons.append("unverified_publication")
    else:
        published = pub.updated_at or pub.verified_at
        declaration = pub.declaration or {}
        if declaration.get("mode") == "agent" and declaration.get("submit_time_known") is not True:
            reasons.append("unconfirmed_submit_time")
        elif declaration.get("mode") != "agent" and s.scalar(
            select(PublishOperation.id)
            .where(
                PublishOperation.publication_id == pub.id,
                PublishOperation.kind == "agent",
                PublishOperation.phase.in_(("committing", "committed")),
                PublishOperation.expected_outcome["mode"].astext.is_distinct_from("draft"),
            )
            .limit(1)
        ):
            # A manually repaired link cannot prove when an earlier automatic submit took effect.
            reasons.append("unconfirmed_submit_time")
        if is_pre_publication(base):
            from geo.planning.loop import PREPUB_FRESH

            if not rt.action_id or base.snapshot.get("action_id") != str(rt.action_id):
                reasons.append("prepub_action_mismatch")
            if base.snapshot.get("prepub_item") != {
                "id": str(pub.item_id),
                "version": pub.published_version,
                "channel": pub.target_key,
            }:
                reasons.append("prepub_content_mismatch")
            if published and base.created_at < published - PREPUB_FRESH:
                reasons.append("stale_prepub_baseline")
        if baseline_cites(s, base, pub.remote_url):
            out["baseline_contaminated"] = True
            reasons.append("baseline_cites_publication")
        windows = {
            rid: (earliest, latest)
            for rid, earliest, latest in s.execute(
                select(
                    PlannedSample.run_id,
                    func.min(SampleAttempt.started_at),
                    func.max(func.coalesce(SampleAttempt.ended_at, SampleAttempt.started_at)),
                )
                .join(SampleAttempt, SampleAttempt.planned_sample_id == PlannedSample.id)
                .where(PlannedSample.run_id.in_([base.id, after.id]), SampleAttempt.is_valid)
                .group_by(PlannedSample.run_id)
            )
        }
        if not published or base.id not in windows or after.id not in windows:
            reasons.append("missing_timestamps")
        else:
            if windows[base.id][1] >= published or base.created_at >= published:
                out["baseline_contaminated"] = True
                reasons.append("baseline_after_publication")
            if rt.kind in {"d7", "scheduled"} and (
                windows[after.id][0] < published + timedelta(days=6)
                or windows[after.id][1] > published + timedelta(days=8)
            ):
                reasons.append("outside_d7_window")
    return reasons


def compare(s: Session, rt: Retest, gw=None) -> dict:
    """同一批单元前后配对。保留诊断记录，污染、错窗或跨平台汇总不进入策略。
    保留旧调用方的 gw 参数。跨版本只在内存中对齐提及，不调用模型或覆盖原始证据。"""
    from geo.learning.memory import paired_comparison, record_effect

    s.flush()
    s.refresh(rt, with_for_update=True)
    base, after = s.get(Run, rt.baseline_run_id), s.get(Run, rt.run_id)
    out = paired_comparison(s, rt, align_versions=True)
    out["replicates"] = after.replicates
    out["learning_exclusions"] = _learning_exclusions(s, rt, base, after, out)
    out["learning_eligible"] = not out["learning_exclusions"]
    out["note"] = "同入口、配置、连接、版本、重复序号成对比较。差值只描述同期变化，不证明因果。"
    rt.comparison, rt.status = out, "done"
    record_effect(s, rt, counts=out["paired"])
    s.flush()
    return out
