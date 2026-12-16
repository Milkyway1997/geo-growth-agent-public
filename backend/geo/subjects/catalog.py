"""Subject directory. One consistent list snapshot, no ORM fan-out or get-or-create race."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from geo.storage.models import KnowledgeItem, QuerySet, Run, Subject


def summary(
    sub: Subject, knowledge_count: int = 0, version: int | None = None, runs: int = 0
) -> dict:
    return {
        "id": str(sub.id),
        "name": sub.name,
        "website": sub.website,
        "region": sub.region,
        "knowledge_count": knowledge_count,
        "query_set_version": version,
        "runs": runs,
    }


def subjects(s: Session) -> list[dict]:
    facts = (
        select(KnowledgeItem.subject_id, func.count().label("n"))
        .where(KnowledgeItem.superseded_by.is_(None))
        .group_by(KnowledgeItem.subject_id)
        .subquery()
    )
    queries = (
        select(QuerySet.subject_id, func.max(QuerySet.version).label("latest"))
        .group_by(QuerySet.subject_id)
        .subquery()
    )
    runs = select(Run.subject_id, func.count().label("n")).group_by(Run.subject_id).subquery()
    rows = s.execute(
        select(Subject, func.coalesce(facts.c.n, 0), queries.c.latest, func.coalesce(runs.c.n, 0))
        .outerjoin(facts, Subject.id == facts.c.subject_id)
        .outerjoin(queries, Subject.id == queries.c.subject_id)
        .outerjoin(runs, Subject.id == runs.c.subject_id)
        .order_by(Subject.created_at, Subject.id)
    )
    return [summary(*row) for row in rows]


def create(
    s: Session,
    *,
    name: str,
    region: str | None,
    website: str | None,
    kind: str,
    business_type: str | None,
) -> dict | None:
    sub = s.scalar(
        insert(Subject)
        .values(
            name=name,
            region=region,
            website=website,
            kind=kind,
            profile={"business_type": business_type} if business_type else {},
        )
        .on_conflict_do_nothing(index_elements=[Subject.name])
        .returning(Subject)
    )
    return summary(sub) if sub else None
