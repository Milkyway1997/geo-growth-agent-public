"""Read each subject's retest timeline with bounded queries and verified relationships."""

from __future__ import annotations

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, aliased

from geo.learning.memory import eligible_effects
from geo.storage.models import Action, ContentItem, EffectRecord, Publication, Retest, Run


def timeline(s: Session, sid, limit: int = 200) -> list[dict]:
    after = aliased(Run)
    pub = (
        select(Publication.id, Publication.target_key, Publication.remote_url)
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .where(ContentItem.subject_id == sid)
        .subquery()
    )
    # Restrict the history before joining. A mismatched link is displayed as a
    # diagnostic on its owner, with all derived values and foreign data hidden.
    latest = (
        select(Retest.id)
        .where(Retest.subject_id == sid)
        .order_by(Retest.created_at.desc(), Retest.id)
        .limit(limit)
        .subquery()
    )
    rows = s.execute(
        select(
            Retest,
            Action.title,
            pub.c.target_key,
            pub.c.remote_url,
            Run.status,
            Run.snapshot["phase"].as_string(),
            after.id,
            EffectRecord,
        )
        .join(latest, latest.c.id == Retest.id)
        .outerjoin(Action, and_(Action.id == Retest.action_id, Action.subject_id == sid))
        .outerjoin(pub, pub.c.id == Retest.publication_id)
        .outerjoin(Run, and_(Run.id == Retest.baseline_run_id, Run.subject_id == sid))
        .outerjoin(after, and_(after.id == Retest.run_id, after.subject_id == sid))
        .outerjoin(EffectRecord, EffectRecord.retest_id == Retest.id)
        .order_by(Retest.created_at.desc(), Retest.id)
    ).all()
    active = (
        set(
            s.scalars(
                eligible_effects(select(EffectRecord.retest_id), sid).where(
                    EffectRecord.retest_id.in_([row[0].id for row in rows])
                )
            )
        )
        if rows
        else set()
    )
    result = []
    for rt, title, channel, url, baseline, phase, after_id, effect in rows:
        wrong = (
            title is None
            or (rt.publication_id is not None and channel is None)
            or (rt.baseline_run_id is not None and baseline is None)
            or (rt.run_id is not None and after_id is None)
            or (effect is not None and effect.subject_id != sid)
        )
        comp = rt.comparison if isinstance(rt.comparison, dict) and not wrong else {}
        eligible = not wrong and rt.id in active
        reasons = comp.get("learning_exclusions") or []
        if wrong:
            reasons = ["subject_mismatch"]
        elif not eligible and rt.status == "done" and not reasons:
            reasons = [
                "inactive_evidence"
                if comp.get("learning_eligible") is True
                else "legacy_unreviewed"
            ]
        result.append(
            {
                "retest_id": str(rt.id),
                "kind": rt.kind,
                "status": rt.status,
                "due_at": rt.due_at.isoformat() if rt.due_at else None,
                "action": title,
                "channel": channel,
                "url": url,
                "treated_n": len(rt.prompt_revision_ids or []),
                "control_n": len(rt.control_revision_ids or []),
                "surfaces": comp.get("surfaces"),
                "replicates": comp.get("replicates"),
                "baseline_contaminated": bool(comp.get("baseline_contaminated")),
                "baseline_status": baseline,
                # 基线时点：pre_publication（发布前专采）| post_publication（发布后 d0，仅诊断）| None（常规监测 run）
                "baseline_phase": phase if not wrong else None,
                "blocked": comp.get("blocked") if rt.status == "blocked" else None,
                "waiting": comp.get("waiting") if rt.status in ("planned", "running") else None,
                "by_surface": comp.get("by_surface") or {},
                "learning_eligible": eligible,
                "learning_exclusions": reasons,
                "paired": {
                    key: getattr(effect, key)
                    for key in (
                        "paired_known",
                        "room_to_improve",
                        "improved",
                        "worsened",
                        "unknown_pairs",
                        "control_room",
                        "control_improved",
                        "control_worsened",
                        "horizon_days",
                    )
                }
                if effect and not wrong
                else None,
            }
        )
    return result
