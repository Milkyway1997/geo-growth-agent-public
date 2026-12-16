"""效果记忆与学习。
- paired_outcomes：按“问题版本”配对基线与复测，只用前后都可判读的问题。
- record_effect：每次复测完成写一条 EffectRecord（幂等）。
- learned_L：用同类历史记录估计“行动后改善概率” L，层级回退 + 收缩估计；样本不足保持先验 0.5 并标 estimated。
只说明相关，不证明因果；失败/未判读的问题不计入，也不当作未改善。"""

from __future__ import annotations

import hashlib
import json
import math
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from geo.channels.registry import business_type
from geo.storage.models import (
    Action,
    ContentItem,
    EffectRecord,
    PlannedSample,
    Publication,
    Retest,
    Run,
    Subject,
)

MIN_N = 5  # 至少这么多“有改善空间的配对问题”才开始偏离先验
PRIOR_L = 0.5


def paired_comparison(s: Session, rt: Retest, *, align_versions: bool = False) -> dict:
    from geo.learning.pairing import contrast
    from geo.metrics.core import SampleRecord
    from geo.observations.executor import sample_records
    from geo.observations.retest import run_surface_keys

    treated = {str(x) for x in rt.prompt_revision_ids}
    control = {str(x) for x in (rt.control_revision_ids or [])}
    runs = [s.get(Run, rid) for rid in (rt.baseline_run_id, rt.run_id)]
    common = set(run_surface_keys(s, runs[0])) & set(run_surface_keys(s, runs[1]))
    panels = []
    for run in runs:
        if getattr(run, "subject_id", None) != getattr(rt, "subject_id", None):
            raise ValueError("retest_subject_mismatch")
        rows = []
        for r in sample_records(s, run):
            if not getattr(r, "prompt_revision_id", None):
                # Older record providers exposed only the planned unit key.
                ps = s.get(PlannedSample, uuid.UUID(r.planned_id))
                r = SampleRecord(
                    planned_id=r.planned_id,
                    family_id="",
                    query_id="",
                    surface_key=r.surface_key,
                    panel="fixed",
                    intent_group=r.intent_group,
                    recommendation_eligible=False,
                    mention=r.mention,
                    prompt_revision_id=str(ps.prompt_revision_id),
                    config_id=str(getattr(ps, "standard_config_id", "")),
                    connection_id=str(getattr(ps, "connection_id", "")),
                    replicate_index=getattr(ps, "replicate_index", 0),
                    protocol_match=getattr(r, "protocol_match", "matched"),
                    refused=getattr(r, "refused", False),
                    acquisition_status=getattr(r, "acquisition_status", "complete"),
                    turn_finished=getattr(r, "turn_finished", True),
                    text_complete=getattr(r, "text_complete", True),
                    data_origin=getattr(r, "data_origin", "live"),
                )
            rows.append(r)
        panels.append(rows)
    stats = None
    if align_versions:
        from geo.learning.pairing import align_mentions
        from geo.observations.executor import aliases_for

        subject = s.get(Subject, rt.subject_id)
        names = [subject.name, *aliases_for(subject)]
        digest = hashlib.sha256(json.dumps(names, ensure_ascii=False).encode()).hexdigest()
        previous = (rt.comparison or {}).get("rejudged") or {}
        if previous.get("names_sha256") and previous["names_sha256"] != digest:
            raise ValueError("paired_aliases_changed")
        panels[0], panels[1], stats = align_mentions(*panels, treated | control, names)
        stats["names_sha256"] = digest
    result = contrast(*panels, treated, control, common)
    if stats and stats["rejudged"]:
        result["rejudged"] = stats
    return result


def paired_outcomes(s: Session, rt: Retest) -> dict:
    return paired_comparison(s, rt)["paired"]


def record_effect(s: Session, rt: Retest, *, counts: dict | None = None) -> EffectRecord | None:
    previous = s.scalar(
        select(EffectRecord).where(EffectRecord.retest_id == rt.id).with_for_update()
    )
    if previous is not None and counts is None:
        return None
    act = s.get(Action, rt.action_id)
    sub = s.get(Subject, rt.subject_id)
    pub = s.get(Publication, rt.publication_id) if rt.publication_id else None
    if act.subject_id != rt.subject_id or (
        pub and s.get(ContentItem, pub.item_id).subject_id != rt.subject_id
    ):
        raise ValueError("retest_subject_mismatch")
    channel = (
        pub.target_key
        if pub
        else (
            act.target
            if act.cluster.startswith("channel_") or act.kind == "publish_content"
            else None
        )
    )
    horizon = {"immediate": 0, "d14": 14, "d30": 30}.get(rt.kind, 7)  # scheduled/d7 → 主观察期 7 天
    values = dict(
        retest_id=rt.id,
        horizon_days=horizon,
        subject_id=sub.id,
        business_type=business_type(sub)[0],
        action_kind=act.kind,
        cluster=act.cluster,
        channel=channel,
        **(counts if counts is not None else paired_outcomes(s, rt)),
    )
    if previous is not None:
        if previous.subject_id != rt.subject_id:
            raise ValueError("retest_subject_mismatch")
        rec = previous
        for field, value in values.items():
            setattr(rec, field, value)
    else:
        rec = EffectRecord(**values)
        s.add(rec)
    s.flush()
    return rec


def _wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return round((c - h) / d, 3), round((c + h) / d, 3)


PRIMARY_HORIZON = 7  # 学习用的主观察期（天）；立即复测(0)只验证链路，14 天看持续性
MIN_CONTROL = 3  # 对照组至少这么多“有改善空间的配对问题”才用实测对照；否则用保守的假定漂移
ASSUMED_DRIFT = (
    0.25  # 无对照时，假定“没发内容也会自然从未提及变成提及”的概率（保守估计，标注为假定）
)


def effect_surface():
    return Retest.comparison["surfaces"][0].astext


def eligible_effects(statement, subject_id: uuid.UUID):
    """One scoped filter shared by the action score, channel planner and memory API.

    Linked historical comparisons without an eligibility decision must be
    recomputed before training. Standalone summary imports have no run links.
    """
    from sqlalchemy import and_, or_

    from geo.publish.evidence import live_publication_filters

    def completed(rid):
        return (
            select(Run.id)
            .where(
                Run.id == rid,
                Run.subject_id == subject_id,
                Run.status == "done",
                Run.data_origin == "live",
            )
            .exists()
        )

    published = (
        select(Publication.id)
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .where(
            Publication.id == Retest.publication_id,
            *live_publication_filters(),
            func.length(func.trim(Publication.remote_url)) > 0,
            Publication.target_key == EffectRecord.channel,
            ContentItem.subject_id == subject_id,
            ContentItem.action_id == Retest.action_id,
        )
        .exists()
    )
    return (
        statement.select_from(EffectRecord)
        .join(Retest, Retest.id == EffectRecord.retest_id)
        .where(
            EffectRecord.subject_id == subject_id,
            Retest.subject_id == subject_id,
            EffectRecord.horizon_days == PRIMARY_HORIZON,
            Retest.status == "done",
            select(Action.id)
            .where(Action.id == Retest.action_id, Action.subject_id == subject_id)
            .exists(),
            ~Retest.comparison.contains({"baseline_contaminated": True}),
            or_(
                and_(
                    Retest.comparison.contains({"learning_eligible": True}),
                    func.jsonb_typeof(Retest.comparison["surfaces"]) == "array",
                    func.jsonb_typeof(Retest.comparison["surfaces"][0]) == "string",
                    func.length(func.trim(effect_surface())) > 0,
                    Retest.comparison["surfaces"][1].is_(None),
                    Retest.kind.in_(("d7", "scheduled")),
                    completed(Retest.baseline_run_id),
                    completed(Retest.run_id),
                    published,
                ),
                and_(
                    Retest.run_id.is_(None),
                    Retest.baseline_run_id.is_(None),
                    Retest.publication_id.is_(None),
                    Retest.comparison == {},
                ),
            ),
        )
    )


def learned_L(
    s: Session,
    btype: str,
    kind: str,
    cluster: str,
    channel: str | None,
    *,
    subject_id: uuid.UUID | None = None,
    surface: str | None = None,
) -> dict:
    """层级回退：(类型,种类,簇,渠道) → (类型,种类,簇) → (种类,簇) → 先验。取第一个样本数≥MIN_N 的层级。
    L = 0.5 + 0.5 × (处理组改善率 − 对照组改善率)：0.5 表示“看不出比不发更好”。两个改善率都做 Beta(1,1) 收缩。
    对照组不足时用假定漂移 ASSUMED_DRIFT 并标注 control=assumed。"""
    if subject_id is None:
        # Preserve the single-workspace call signature, never infer across tenants.
        subjects = s.scalars(select(Subject.id).limit(2)).all()
        subject_id = subjects[0] if len(subjects) == 1 else None
    levels = [
        (
            "type+kind+cluster+channel",
            {"business_type": btype, "action_kind": kind, "cluster": cluster, "channel": channel},
        ),
        ("type+kind+cluster", {"business_type": btype, "action_kind": kind, "cluster": cluster}),
        # 发布类行动的簇是具体问题族（topic:<id>），单族很难攒够样本：回退到“同类对象+同渠道”
        ("type+kind+channel", {"business_type": btype, "action_kind": kind, "channel": channel}),
        ("kind+cluster", {"action_kind": kind, "cluster": cluster}),
    ]
    best = None
    for name, flt in levels:
        if "channel" in name and channel is None:
            continue
        q = select(
            func.coalesce(func.sum(EffectRecord.room_to_improve), 0),
            func.coalesce(func.sum(EffectRecord.improved), 0),
            func.coalesce(func.sum(EffectRecord.worsened), 0),
            func.count(),
            func.coalesce(func.sum(EffectRecord.control_room), 0),
            func.coalesce(func.sum(EffectRecord.control_improved), 0),
        )
        if subject_id is None:
            break
        key = effect_surface()
        q = eligible_effects(q.add_columns(key), subject_id).group_by(key)
        if surface is not None:
            q = q.where(key == surface)
        for k, v in flt.items():
            q = q.where(getattr(EffectRecord, k) == v)
        strata = s.execute(q.limit(2)).all()
        if len(strata) != 1:
            continue
        room, imp, wors, n_rec, croom, cimp, source_surface = strata[0]
        if room >= MIN_N:
            p_t = (imp + 1) / (room + 2)
            controlled = croom >= MIN_CONTROL
            p_c = (cimp + 1) / (croom + 2) if controlled else ASSUMED_DRIFT
            lo, hi = _wilson(imp, room)
            best = {
                "L": round(max(0.0, min(1.0, 0.5 + 0.5 * (p_t - p_c))), 3),
                "L_estimated": False,
                "source": name,
                "surface": source_surface,
                "room_to_improve": room,
                "improved": imp,
                "worsened": wors,
                "records": n_rec,
                "treated_rate": round(p_t, 3),
                "control_rate": round(p_c, 3),
                "control": "measured" if controlled else "assumed",
                "control_room": croom,
                "interval": [lo, hi],
                "interval_method": "wilson（处理组，按配对问题，非独立样本时偏乐观）",
            }
            break
    return best or {
        "L": PRIOR_L,
        "L_estimated": True,
        "source": "prior",
        "room_to_improve": 0,
        "records": 0,
    }


def memory_summary(s: Session, subject_id: uuid.UUID) -> dict:
    sub = s.get(Subject, subject_id)
    btype = business_type(sub)[0]
    dimensions = (
        EffectRecord.business_type,
        EffectRecord.action_kind,
        EffectRecord.cluster,
        EffectRecord.channel,
        effect_surface(),
    )
    room = func.sum(EffectRecord.room_to_improve)
    stmt = eligible_effects(
        select(
            *dimensions,
            func.count(),
            room,
            func.sum(EffectRecord.improved),
            func.sum(EffectRecord.worsened),
        ),
        subject_id,
    )
    rows = [
        {
            "business_type": kind,
            "action_kind": action,
            "cluster": cluster,
            "channel": channel,
            "surface": surface,
            "records": n,
            "room_to_improve": available,
            "improved": improved,
            "worsened": worsened,
            "enough": available >= MIN_N,
        }
        for kind, action, cluster, channel, surface, n, available, improved, worsened in s.execute(
            stmt.group_by(*dimensions).order_by(room.desc(), *dimensions)
        )
    ]
    return {
        "business_type": btype,
        "min_n": MIN_N,
        "total_records": sum(row["records"] for row in rows),
        "groups": rows,
        "note": f"按监测入口分别统计本对象的主观察期记录。无关联的旧汇总单列，不能计入指定入口。回退后仍不足 {MIN_N} 个可改善问题时用先验 0.5。显示相关，不证明因果。",
    }
