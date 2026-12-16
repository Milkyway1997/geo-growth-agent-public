"""真人提问回收（L3，零自动化）：系统给题单，负责人/员工用自己的手机或账号在 App 里正常提问，
把回答原文和回答里展示的来源链接粘贴回来；系统按同一判读口径计入该平台（单独的 surface，track=consumer）。

口径：
- 每个单元只接受一份有效回答；没问的单元在关闭题单后记 unknown(not_run)，不算未命中。
- 不是新对话（同一对话里接着问）→ protocol_match=deviated，不进指标（上下文/记忆会影响回答）。
- 来源只算真人确认“已复制回答里展示的全部来源”时才是完整的；否则引用指标记 unknown。
- 登记内容不含账号信息；只记“通过工作台录入”。
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from geo.evaluation.refusal import is_refusal
from geo.observations.citations import hostname
from geo.platforms import registry
from geo.queries.customer import RISK
from geo.queries.planning import owned_units
from geo.storage.models import (
    Connection,
    PlannedSample,
    PromptRevision,
    Query,
    QueryFamily,
    QuerySet,
    QuerySetItem,
    Run,
    SampleAttempt,
    StandardConfig,
    Subject,
    Surface,
)

MANUAL_ADAPTER = "manual-0.1"
MANUAL_STATUS = "awaiting_manual"


class ManualError(ValueError):
    pass


def manual_surfaces() -> dict[str, dict]:
    return {k: v for k, v in registry.specs().items() if v.get("kind") == "manual"}


def standard_config() -> dict:
    return {
        "track": "consumer",
        "acquisition": "manual",
        "new_conversation": True,
        "network_search": "unobservable",
        "personalization": "real_user_account",
        "comparison_fields": ["new_conversation"],
        "adapter": MANUAL_ADAPTER,
    }


def parse_urls(raw: str | list[str] | None) -> list[dict]:
    items = raw if isinstance(raw, list) else re.split(r"[\s,，;；]+", raw or "")
    out, seen = [], set()
    for u in items:
        u = str(u).strip().strip("()（）[]【】<>\"'")
        if not u or u in seen:
            continue
        host = hostname(u, url=True)
        if not host:
            raise ManualError("来源列表中含无效链接。请每行填写一条完整的 HTTP 或 HTTPS 网址。")
        seen.add(u)
        out.append(
            {
                "rank": len(out) + 1,
                "title": "",
                "domain": host,
                "url": u,
                "kind": "displayed_citation",
            }
        )
    return out


def pick_prompts(s: Session, sub: Subject, surface_id: uuid.UUID, n: int) -> list[uuid.UUID]:
    """优先固定面板、近 4 周该平台真人问得最少的题，先每个问题族一题；跳过高风险问法。
    同等条件下优先近 7 天 API 联网轨道问过的题（同期同题，双轨校准才有可比的配对）。"""
    qs = s.scalar(
        select(QuerySet).where(QuerySet.subject_id == sub.id).order_by(QuerySet.version.desc())
    )
    if qs is None:
        raise ManualError("还没有问题推荐，先生成推荐")
    since = datetime.now(UTC) - timedelta(days=28)
    asked = dict(
        s.execute(
            select(PlannedSample.prompt_revision_id, func.count())
            .join(SampleAttempt, SampleAttempt.planned_sample_id == PlannedSample.id)
            .join(Run, Run.id == PlannedSample.run_id)
            .where(
                Run.subject_id == sub.id,
                PlannedSample.surface_id == surface_id,
                SampleAttempt.is_valid,
                SampleAttempt.started_at >= since,
            )
            .group_by(PlannedSample.prompt_revision_id)
        ).all()
    )
    from geo.platforms.registry import track_of
    from geo.storage.models import Surface

    api_ids = [sf.id for sf in s.scalars(select(Surface)) if track_of(sf.key) == "api_answer"]
    on_api = (
        set(
            s.scalars(
                select(PlannedSample.prompt_revision_id)
                .join(SampleAttempt, SampleAttempt.planned_sample_id == PlannedSample.id)
                .join(Run, Run.id == PlannedSample.run_id)
                .where(
                    Run.subject_id == sub.id,
                    PlannedSample.surface_id.in_(api_ids),
                    SampleAttempt.is_valid,
                    SampleAttempt.started_at >= datetime.now(UTC) - timedelta(days=7),
                )
            )
        )
        if api_ids
        else set()
    )
    rows = []
    for it, pr, q in s.execute(
        select(QuerySetItem, PromptRevision, Query)
        .join(PromptRevision, PromptRevision.id == QuerySetItem.prompt_revision_id)
        .join(Query, Query.id == PromptRevision.query_id)
        .join(QueryFamily, QueryFamily.id == Query.family_id)
        .where(
            QuerySetItem.query_set_id == qs.id,
            Query.subject_id == sub.id,
            QueryFamily.subject_id == sub.id,
        )
    ).all():
        if RISK.search(pr.prompt):
            continue
        rows.append(
            (
                0 if it.panel == "fixed" else 1,
                asked.get(pr.id, 0),
                0 if pr.id in on_api else 1,
                it.position,
                pr.id,
                q.family_id,
            )
        )
    rows.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
    picked, fams = [], set()
    for r in rows:  # 先每个问题族一题
        if r[5] not in fams:
            picked.append(r[4])
            fams.add(r[5])
        if len(picked) >= n:
            return picked
    for r in rows:
        if r[4] not in picked:
            picked.append(r[4])
        if len(picked) >= n:
            break
    return picked


def create_run(s: Session, sub: Subject, surface_key: str, n: int = 6) -> Run:
    from geo.observations.executor import ensure_target
    from geo.queries.planning import plan_run

    if surface_key not in manual_surfaces():
        raise ManualError(f"不是真人提问平台：{surface_key}")
    sf, conn, cfg = ensure_target(s, surface_key)
    picks = pick_prompts(s, sub, sf.id, max(1, min(n, 12)))
    if not picks:
        raise ManualError("没有可用的问题（高风险问法已排除）")
    qs = s.scalar(
        select(QuerySet).where(QuerySet.subject_id == sub.id).order_by(QuerySet.version.desc())
    )
    run = plan_run(
        s, sub, qs, [(conn, cfg)], replicates=1, purpose="manual", only_revisions=set(picks)
    )
    run.status = MANUAL_STATUS
    s.flush()
    return run


def items(s: Session, run: Run) -> list[dict]:
    out = []
    latest = (
        select(SampleAttempt.id)
        .where(SampleAttempt.planned_sample_id == PlannedSample.id)
        .correlate(PlannedSample)
        .order_by(SampleAttempt.attempt_no.desc())
        .limit(1)
        .scalar_subquery()
    )
    for ps, pr, at in s.execute(
        select(PlannedSample, PromptRevision, SampleAttempt)
        .join(PromptRevision, PromptRevision.id == PlannedSample.prompt_revision_id)
        .outerjoin(SampleAttempt, SampleAttempt.id == latest)
        .where(
            PlannedSample.run_id == run.id,
            PlannedSample.id.in_(owned_units(run.id, run.subject_id)),
        )
        .order_by(PlannedSample.panel, PlannedSample.id)
    ):
        j = (at.judgment or {}) if at else {}
        out.append(
            {
                "planned_id": str(ps.id),
                "prompt": pr.prompt,
                "panel": ps.panel,
                "status": ps.status,
                "answer_text": at.answer_text if at else None,
                "source_urls": [c["url"] for c in (at.citations or []) if c.get("url")]
                if at
                else [],
                "sources_complete": bool(at and at.citations_complete),
                "new_conversation": (at.observed_config or {}).get("new_conversation") is True
                if at
                else True,
                "citations": len(at.citations or []) if at else 0,
                "protocol_match": at.protocol_match if at else None,
                "error": at.error if at else None,
                "judgment": {
                    "refused": bool(j.get("refused")),
                    "mention": j.get("mention"),
                    "label": j.get("label"),
                    "rank": j.get("rank"),
                },
            }
        )
    return out


def record(
    s: Session,
    gw,
    run: Run,
    planned_id: uuid.UUID,
    answer_text: str,
    source_urls: str | list[str] | None,
    new_conversation: bool,
    sources_complete: bool,
) -> SampleAttempt:
    from geo.model_gateway.usage import BudgetExceeded
    from geo.observations.executor import _judge, _protocol

    s.refresh(run, with_for_update=True)
    if run.purpose != "manual" or run.status != MANUAL_STATUS:
        raise ManualError("题单已结束，不能追加或替换已登记的样本")
    ps = s.scalar(
        select(PlannedSample)
        .where(
            PlannedSample.id == planned_id,
            PlannedSample.id.in_(owned_units(run.id, run.subject_id)),
        )
        .execution_options(populate_existing=True)
    )
    if ps is None or ps.run_id != run.id:
        raise ManualError("题单里没有这一题")
    if ps.status == "done":
        raise ManualError("这一题已登记过有效回答")
    sf = s.get(Surface, ps.surface_id)
    if sf is None or sf.key not in manual_surfaces():
        raise ManualError("不是真人提问题单")
    text = (answer_text or "").strip()
    if len(text) < 5:
        raise ManualError("请粘贴完整的回答原文")
    pr = s.get(PromptRevision, ps.prompt_revision_id)
    sub = s.get(Subject, run.subject_id)
    cfg = s.get(StandardConfig, ps.standard_config_id)
    conn = s.get(Connection, ps.connection_id)
    cites = parse_urls(source_urls)
    observed = {"new_conversation": bool(new_conversation), "acquisition": "manual"}
    n = 1 + s.scalar(
        select(func.coalesce(func.max(SampleAttempt.attempt_no), 0)).where(
            SampleAttempt.planned_sample_id == ps.id
        )
    )
    refused = is_refusal(text)
    at = SampleAttempt(
        planned_sample_id=ps.id,
        attempt_no=n,
        acquisition_status="complete",
        response_kind="refusal" if refused else "answer",
        turn_finished=True,
        text_complete=True,
        citations_complete=True if sources_complete else None,
        requested_config=cfg.config,
        observed_config=observed,
        answer_text=text,
        citations=cites,
        evidence_refs=[{"kind": "manual_entry", "entered_via": "workbench"}],
        started_at=datetime.now(UTC),
        ended_at=datetime.now(UTC),
        protocol_match=_protocol(cfg.config, observed, conn.account_label if conn else None),
    )
    if refused:
        at.judgment, at.is_valid = {"refused": True}, True
    else:
        try:
            at.judgment = _judge(gw, pr.prompt, text, sub)
            at.is_valid = True
        except BudgetExceeded:
            # The human has already collected this observation. Preserve the
            # evidence for an explicit retry without marking it comparable.
            at.error = "judge_failed:BudgetExceeded"
        except Exception as e:  # noqa: BLE001 判读失败：保留原文，可重新提交
            at.error = f"judge_failed:{type(e).__name__}"
    s.add(at)
    ps.status = "done" if at.is_valid else "failed"
    s.flush()
    left = s.scalar(
        select(func.count())
        .select_from(PlannedSample)
        .where(PlannedSample.run_id == run.id, PlannedSample.status != "done")
    )
    if not left:
        run.status = "done"
    s.flush()
    return at


def close(s: Session, run: Run) -> dict:
    """结束题单：没问的单元保留为未执行（指标记 unknown，不算未命中）。"""
    s.refresh(run, with_for_update=True)
    left = s.scalar(
        select(func.count())
        .select_from(PlannedSample)
        .where(PlannedSample.run_id == run.id, PlannedSample.status != "done")
    )
    run.status = "partial" if left else "done"
    s.flush()
    return {"status": run.status, "not_asked": left}
