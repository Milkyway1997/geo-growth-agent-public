"""运行计划：把一个 query_set 展开成计划样本单元（唯一键见 7.4）。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.storage.models import (
    Connection,
    PlannedSample,
    PromptRevision,
    Query,
    QueryFamily,
    QuerySet,
    QuerySetItem,
    Run,
    StandardConfig,
    Subject,
)


def owned_units(run_id, subject_id=None):
    """Never display or send foreign revisions from inconsistent historic imports."""
    statement = (
        select(PlannedSample.id)
        .join(Run, Run.id == PlannedSample.run_id)
        .join(QuerySet, QuerySet.id == Run.query_set_id)
        .join(PromptRevision, PromptRevision.id == PlannedSample.prompt_revision_id)
        .join(Query, Query.id == PromptRevision.query_id)
        .join(QueryFamily, QueryFamily.id == Query.family_id)
        .where(
            PlannedSample.run_id == run_id,
            QuerySet.subject_id == Run.subject_id,
            Query.subject_id == Run.subject_id,
            QueryFamily.subject_id == Run.subject_id,
        )
        .correlate(None)
    )
    if subject_id is not None:
        statement = statement.where(Run.subject_id == subject_id)
    return statement


def plan_run(
    s: Session,
    sub: Subject,
    qs: QuerySet,
    targets: list[tuple[Connection, StandardConfig]],
    replicates: int = 2,
    purpose: str = "acceptance",
    only_revisions: set | None = None,
) -> Run:
    """targets：(连接, 标准配置) 列表。only_revisions 可只运行其中一部分问题（6.1）。"""
    if qs is None or qs.subject_id != sub.id:
        raise ValueError("query_set_subject_mismatch")
    items = s.execute(
        select(QuerySetItem, PromptRevision, Query, QueryFamily.subject_id)
        .join(PromptRevision, PromptRevision.id == QuerySetItem.prompt_revision_id)
        .join(Query, Query.id == PromptRevision.query_id)
        .join(QueryFamily, QueryFamily.id == Query.family_id)
        .where(QuerySetItem.query_set_id == qs.id)
        .order_by(QuerySetItem.panel, QuerySetItem.position)
    ).all()
    items = [
        (i, pr, q, owner)
        for i, pr, q, owner in items
        if only_revisions is None or i.prompt_revision_id in only_revisions
    ]
    snap = []
    for i, pr, q, owner in items:
        if q.subject_id != sub.id or owner != sub.id:
            raise ValueError("query_subject_mismatch")
        snap.append(
            {
                "prompt_revision_id": str(pr.id),
                "revision": pr.revision,
                "priority": pr.priority,
                "panel": i.panel,
                "intent": q.intent,
                "recommendation_eligible": q.recommendation_eligible,
                "family_id": str(q.family_id),
            }
        )
    run = Run(
        subject_id=sub.id,
        query_set_id=qs.id,
        purpose=purpose,
        replicates=replicates,
        snapshot={
            "query_set_version": qs.version,
            "items": snap,
            "configs": [{"connection": str(c.id), "config": str(cfg.id)} for c, cfg in targets],
        },
    )
    s.add(run)
    s.flush()
    for i, _, _, _ in items:
        for conn, cfg in targets:
            for r in range(replicates):
                s.add(
                    PlannedSample(
                        run_id=run.id,
                        prompt_revision_id=i.prompt_revision_id,
                        surface_id=conn.surface_id,
                        connection_id=conn.id,
                        standard_config_id=cfg.id,
                        replicate_index=r,
                        panel=i.panel,
                    )
                )
    s.flush()
    return run
