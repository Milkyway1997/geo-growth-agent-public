"""运行发起：从当前推荐版本选题并规划计划单元（界面与脚本共用）。"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.observations.executor import ensure_target
from geo.queries.planning import plan_run
from geo.storage.models import (
    PromptRevision,
    Query,
    QueryFamily,
    QuerySet,
    QuerySetItem,
    Run,
    Subject,
)


class NoRecommendation(Exception):
    pass


def pick_revisions(
    items: list[tuple[QuerySetItem, Query]], n: int, recent: dict | None = None
) -> list[uuid.UUID]:
    """按意图分散选题（固定面板优先、同意图先各取一条），不够再按顺序补满（7.5 的 6 个不同意图）。
    recent（轮转用）：{prompt_revision_id: 近 7 天在该平台的有效样本数}，少的优先——每天问一部分，一周覆盖全面板。"""
    picked: list[uuid.UUID] = []
    seen: set[str] = set()
    rc = recent or {}
    ordered = sorted(
        items,
        key=lambda x: (x[0].panel != "fixed", rc.get(x[0].prompt_revision_id, 0), x[0].position),
    )
    for i, q in ordered:
        if q.intent not in seen and len(picked) < n:
            picked.append(i.prompt_revision_id)
            seen.add(q.intent)
    for i, _q in ordered:
        if len(picked) >= n:
            break
        if i.prompt_revision_id not in picked:
            picked.append(i.prompt_revision_id)
    return picked


def _recent_counts(s: Session, surface_ids: list, subject_id: uuid.UUID) -> dict:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func

    from geo.storage.models import PlannedSample, SampleAttempt

    since = datetime.now(UTC) - timedelta(days=7)
    return dict(
        s.execute(
            select(PlannedSample.prompt_revision_id, func.count())
            .join(SampleAttempt, SampleAttempt.planned_sample_id == PlannedSample.id)
            .join(Run, Run.id == PlannedSample.run_id)
            .where(
                Run.subject_id == subject_id,
                PlannedSample.surface_id.in_(surface_ids),
                SampleAttempt.is_valid,
                SampleAttempt.started_at >= since,
            )
            .group_by(PlannedSample.prompt_revision_id)
        ).all()
    )


def start_run(
    s: Session,
    sub: Subject,
    n_queries: int = 6,
    replicates: int = 2,
    purpose: str = "acceptance",
    surfaces: list[str] | None = None,
    rotate: bool = False,
) -> Run:
    qs = s.scalar(
        select(QuerySet).where(QuerySet.subject_id == sub.id).order_by(QuerySet.version.desc())
    )
    if qs is None:
        raise NoRecommendation("还没有问题推荐，先生成推荐")
    items = list(
        s.execute(
            select(QuerySetItem, Query, PromptRevision.prompt)
            .join(PromptRevision, PromptRevision.id == QuerySetItem.prompt_revision_id)
            .join(Query, Query.id == PromptRevision.query_id)
            .join(QueryFamily, QueryFamily.id == Query.family_id)
            .where(
                QuerySetItem.query_set_id == qs.id,
                Query.subject_id == sub.id,
                QueryFamily.subject_id == sub.id,
            )
        ).all()
    )
    from geo.queries.customer import RISK

    # 自动采样不排高风险问法（发送前也会拦截；这里不让它们占计划单元）
    items = [(i, q) for i, q, prompt in items if not RISK.search(prompt)]
    if not items or n_queries < 1 or replicates < 1 or surfaces == []:
        raise NoRecommendation("没有可执行的监测单元，请核对题单、筛选规则、平台及重复次数")
    targets = [ensure_target(s, k) for k in (surfaces or ["qwen_web"])]
    recent = _recent_counts(s, [sf.id for sf, _c, _g in targets], sub.id) if rotate else None
    run = plan_run(
        s,
        sub,
        qs,
        [(c, g) for _sf, c, g in targets],
        replicates=replicates,
        purpose=purpose,
        only_revisions=set(pick_revisions(items, n_queries, recent)),
    )
    run.status = "running"
    return run
