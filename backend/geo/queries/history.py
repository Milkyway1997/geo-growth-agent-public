"""Materialize new panel members without rewriting any historical family."""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import select

from geo.queries.ranking import ALGO_VERSION, Candidate, normalize, priority, similarity
from geo.storage.models import PromptRevision, Query, QueryFamily

FAMILY_SIM = 0.5


def _key(prompt, region, intent):
    # Original text is what will be asked. Formatting changes are new evidence.
    return prompt, normalize(region or ""), intent


def materialize(
    s,
    subject_id,
    kept: list[tuple[PromptRevision, Query]],
    fixed: list[Candidate],
    exploration: list[Candidate],
    groups: list[list[int]] | None,
):
    """Reuse only exact spelling in the same region and intent, with stable eligibility.

    The model sees fixed (retained + new) then exploration. A group may attach
    new questions to a single compatible historical family. It must never fuse
    old families or split an existing one in hindsight.
    """
    candidates = fixed + exploration
    by_key = {}
    if candidates:
        for pr, q in s.execute(
            select(PromptRevision, Query)
            .join(Query, Query.id == PromptRevision.query_id)
            .join(QueryFamily, QueryFamily.id == Query.family_id)
            .where(
                Query.subject_id == subject_id,
                QueryFamily.subject_id == subject_id,
                Query.active.is_(True),
                PromptRevision.prompt.in_([c.prompt for c in candidates]),
            )
            .order_by(PromptRevision.created_at.desc(), PromptRevision.id.desc())
        ):
            by_key.setdefault(_key(pr.prompt, q.region, q.intent), (pr, q))

    rows = list(kept)
    for c in candidates:
        existing = by_key.get(_key(c.prompt, c.region, c.intent))
        rows.append(
            existing
            if existing and existing[1].recommendation_eligible == c.recommendation_eligible
            else None
        )
    cluster = {index: gi for gi, group in enumerate(groups or []) for index in group}
    anchors = defaultdict(set)
    local = defaultdict(list)

    def scope(q):
        return normalize(q.region or ""), q.recommendation_eligible, q.intent == "品牌核验"

    for i, row in enumerate(rows):
        if row:
            pr, q = row
            if i in cluster:
                anchors[cluster[i], scope(q)].add(q.family_id)
            local[scope(q)].append((q.family_id, pr.prompt))

    revisions = []
    for i, c in enumerate(candidates, len(kept)):
        if rows[i]:
            revisions.append(rows[i][0])
            continue
        bucket = scope(c)
        ids = anchors[cluster[i], bucket] if i in cluster else set()
        fid = next(iter(ids)) if len(ids) == 1 else None
        if i not in cluster:
            fid = next(
                (old for old, text in local[bucket] if similarity(text, c.prompt) >= FAMILY_SIM),
                None,
            )
        if fid is None:
            fam = QueryFamily(subject_id=subject_id, label=c.keyword[:200])
            s.add(fam)
            s.flush()
            fid = fam.id
            ids.add(fid)
        local[bucket].append((fid, c.prompt))
        q = Query(
            subject_id=subject_id,
            family_id=fid,
            keyword=c.keyword[:200],
            intent=c.intent,
            recommendation_eligible=c.recommendation_eligible,
            region=c.region,
        )
        s.add(q)
        s.flush()
        score = priority(c)
        durable_need = (
            c.need if c.need and (c.need.startswith("need:") or c.need == "capability") else None
        )
        pr = PromptRevision(
            query_id=q.id,
            revision=1,
            prompt=c.prompt,
            reason=c.reason,
            source=c.source,
            priority=score,
            factors={**c.factors, "d_estimated": c.d_estimated, "demand_key": durable_need},
            algo_version=ALGO_VERSION,
        )
        s.add(pr)
        revisions.append(pr)
    s.flush()
    return [pr for pr, _ in kept] + revisions[: len(fixed)], revisions[len(fixed) :]
