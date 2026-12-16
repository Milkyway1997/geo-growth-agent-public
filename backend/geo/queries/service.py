"""推荐落库：生成 → 去重 → 面板分配 → 问题族 → 版本化 query_set。
出题用 question-gen-v3.3（客户需求→客户口吻→规则过滤→真实度/拒答风险审核，见 customer.py）。
刷新：固定面板沿用上一版并只补缺位（被平台拒答过的固定题换掉），探索位更新（5.4、6.4）；明确的业务调整另走 rebuild_fixed=True 并记录理由。"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from geo.channels.registry import business_type
from geo.model_gateway.gateway import ModelGateway
from geo.queries.customer import GEN_VERSION, SCENARIO_PREFIX, customer_candidates
from geo.queries.generate import THIN_LIMIT, ungrounded_terms
from geo.queries.ranking import (
    ALGO_VERSION,
    INTENT_BRAND,
    INTENT_KNOWLEDGE,
    MAX_PER_NEED,
    Candidate,
    Panel,
    assign_panels,
    dedupe,
    normalize,
)
from geo.storage.models import PromptRevision, Query, QueryFamily, QuerySet, QuerySetItem, Subject
from geo.subjects.service import active_knowledge

# 非品牌为主（让 AI 主动列商家），品牌核验少而精。
# 反馈建议 20/2/2；品牌核验保留 4 条以保证品牌事实准确率有最低样本，知识/信源 4 条用于观察平台信源。
QUOTA = {"recommend": 16, "knowledge": 4, "brand": 4}
EXPLORATION = 6
GROUP_LABEL = {
    "recommend": "供应商/场景类（供应商发现、比较、能力匹配、区域、场景采购、服务组合）",
    "knowledge": "知识/信源",
    "brand": "品牌核验（问题里包含对象名称）",
}


def _group(intent: str) -> str:
    if intent == INTENT_KNOWLEDGE:
        return "knowledge"
    if intent == INTENT_BRAND:
        return "brand"
    return "recommend"


def _fill(
    pool: list[Candidate], need: dict[str, int], n_expl: int, *, prior_fixed=(), prior_expl=()
) -> Panel:
    return assign_panels(
        pool,
        fixed_recommend=need.get("recommend", 0),
        fixed_knowledge=need.get("knowledge", 0),
        fixed_brand=need.get("brand", 0),
        exploration=n_expl,
        previous_fixed=tuple(prior_fixed),
        previous_exploration=tuple(prior_expl),
    )


def refused_prompts(s: Session, subject_id: uuid.UUID) -> list[str]:
    """该对象被平台拒答过的问题原文（真实采样里的拒答回答）。"""
    from geo.evaluation.refusal import is_refusal
    from geo.storage.models import PlannedSample, Run, SampleAttempt

    rows = s.execute(
        select(PromptRevision.prompt, SampleAttempt.answer_text, SampleAttempt.response_kind)
        .join(PlannedSample, PlannedSample.id == SampleAttempt.planned_sample_id)
        .join(PromptRevision, PromptRevision.id == PlannedSample.prompt_revision_id)
        .join(Query, Query.id == PromptRevision.query_id)
        .join(Run, Run.id == PlannedSample.run_id)
        .where(
            Query.subject_id == subject_id,
            Run.subject_id == subject_id,
            Run.data_origin == "live",
            SampleAttempt.is_valid.is_(True),
            SampleAttempt.acquisition_status == "complete",
        )
    ).all()
    seen: list[str] = []
    for p, a, kind in rows:
        if (kind == "refusal" or is_refusal(a)) and p not in seen:
            seen.append(p)
    return seen


def build_recommendation(
    s: Session,
    sub: Subject,
    gw: ModelGateway,
    n_candidates: int = 70,
    rebuild_fixed: bool = False,
    note: str | None = None,
) -> QuerySet:
    """固定面板：首次按配额生成；刷新时沿用上一版，只补缺的配额位（不替换已有问题，保证前后可比）。
    某类不足时针对缺口补生成一轮；仍不足就如实少出并在 note 里写明缺口（不凑数）。
    资料很少时：固定面板只收资料能支撑的问题；探索位允许假设，但 reason 标“假设：”。"""
    prev = s.scalar(
        select(QuerySet).where(QuerySet.subject_id == sub.id).order_by(QuerySet.version.desc())
    )
    knowledge = active_knowledge(s, sub.id)
    thin = len(knowledge) < THIN_LIMIT
    corpus = "".join(f"{k.title}{k.content}" for k in knowledge) + sub.name + (sub.region or "")
    btype, _ = business_type(sub)
    refused = refused_prompts(s, sub.id)
    gen_report: dict = {"gen_version": GEN_VERSION, "refused_known": len(refused)}

    # 竞品场景：AI 推荐同类商家时常给、我方少被提到的理由 → 只出探索题（检验假设，不进固定面板）
    from geo.evaluation.competitors import scenario_factors

    scen = [r["name"] for r in scenario_factors(s, sub)]
    if scen:
        gen_report["competitor_scenarios"] = scen

    def gen(n: int, focus: dict[str, int] | None = None) -> list[Candidate]:
        rep: dict = {}
        out = customer_candidates(
            gw,
            sub.name,
            sub.region,
            btype,
            knowledge,
            n_needs=16,
            focus=focus,
            refused=refused,
            report=rep,
            scenario_factors=scen or None,
        )
        gen_report.setdefault("rounds", []).append({"focus": focus, **rep})
        return out

    def panel_unique(pool):
        # Geography metadata alone does not change the question sent to an API.
        # Keep distinct candidates for scoring, but never issue an identical prompt twice.
        seen = set()
        for c in dedupe(pool):
            key = normalize(c.prompt)
            if key not in seen:
                yield c
                seen.add(key)
            else:
                gen_report["duplicate_text"] = gen_report.get("duplicate_text", 0) + 1

    cands = list(panel_unique(gen(n_candidates)))
    version = (prev.version if prev else 0) + 1
    kept = []
    prior_fixed = []
    have = {g: 0 for g in QUOTA}
    if prev and not rebuild_fixed:
        rows = s.execute(
            select(PromptRevision, Query)
            .join(QuerySetItem, QuerySetItem.prompt_revision_id == PromptRevision.id)
            .join(Query, Query.id == PromptRevision.query_id)
            .join(QueryFamily, QueryFamily.id == Query.family_id)
            .where(
                QuerySetItem.query_set_id == prev.id,
                QuerySetItem.panel == "fixed",
                Query.subject_id == sub.id,
                QueryFamily.subject_id == sub.id,
            )
            .order_by(QuerySetItem.position)
        ).all()
        gen_report["replaced_refused_fixed"] = [pr.prompt for pr, _ in rows if pr.prompt in refused]
        for pr, q in rows:
            if pr.prompt in refused:
                continue
            kept.append((pr, q))
            have[_group(q.intent)] += 1
            demand = (pr.factors or {}).get("demand_key")
            if isinstance(demand, str):
                prior_fixed.append(Candidate(q.keyword, pr.prompt, q.intent, need=demand))
    kept_revs = [pr for pr, _ in kept]
    taken = {normalize(pr.prompt) for pr in kept_revs}

    def usable(pool: list[Candidate]) -> tuple[list[Candidate], list[Candidate]]:
        """返回 (可进固定面板的, 只能进探索位的)。"""
        fixed_ok, expl_only = [], []
        for c in pool:
            if normalize(c.prompt) in taken:
                continue
            if c.reason.startswith(SCENARIO_PREFIX):  # 竞品场景题是待验证的假设：只进探索位
                expl_only.append(c)
                continue
            # 知识/信源类是通用问题，不预设对象有某项业务，不受此限
            if thin and c.intent != INTENT_KNOWLEDGE and ungrounded_terms(c.prompt, corpus):
                expl_only.append(c)
            else:
                fixed_ok.append(c)
        return fixed_ok, expl_only

    need = {g: max(0, QUOTA[g] - have[g]) for g in QUOTA}
    fixed_ok, expl_only = usable(cands)
    panel = _fill(fixed_ok, need, 0, prior_fixed=prior_fixed)
    new_fixed = list(panel.fixed)
    got = {g: sum(1 for c in new_fixed if _group(c.intent) == g) for g in QUOTA}
    short = {g: need[g] - got[g] for g in QUOTA if need[g] - got[g] > 0}
    # 探索位也从推荐类里取：固定面板用掉后剩余不足 6 条时一并补生成（配额 16 条推荐后更容易不够）
    picked = {id(c) for c in new_fixed}
    spare = sum(
        1 for c in fixed_ok + expl_only if c.recommendation_eligible and id(c) not in picked
    )
    topup = dict(short)
    if spare < EXPLORATION:
        topup["recommend"] = topup.get("recommend", 0) + EXPLORATION - spare
    if topup:  # 针对缺口补生成一轮
        focus = {g: n + 3 for g, n in topup.items()}  # 多要几条，给过滤留余量
        try:
            extra = gen(sum(topup.values()) + 2 * len(topup), focus)
        except RuntimeError:
            extra = []
        seen = {normalize(c.prompt) for c in cands}
        extra = [c for c in panel_unique(extra) if normalize(c.prompt) not in seen]
        cands += extra
        ok2, only2 = usable(extra)
        expl_only += only2
        chosen = {id(c) for c in new_fixed}
        more = (
            _fill(
                [c for c in ok2 if id(c) not in chosen],
                short,
                0,
                prior_fixed=prior_fixed + new_fixed,
            ).fixed
            if short
            else []
        )
        new_fixed += more
        got = {g: sum(1 for c in new_fixed if _group(c.intent) == g) for g in QUOTA}
        short = {g: need[g] - got[g] for g in QUOTA if need[g] - got[g] > 0}
    chosen = {id(c) for c in new_fixed}
    rest = [c for c in fixed_ok + expl_only if id(c) not in chosen]
    rest += [
        c
        for c in cands
        if id(c) not in chosen and c not in rest and normalize(c.prompt) not in taken
    ]
    # 探索位：先放竞品场景题（每个理由最多 1 条、合计不超过一半），其余照常按新场景/多样性选
    scen_c, scen_seen = [], set()
    for c in rest:
        tag = c.reason[len(SCENARIO_PREFIX) :][:6]
        if c.need and sum(item.need == c.need for item in scen_c) >= MAX_PER_NEED:
            continue
        if (
            c.recommendation_eligible
            and c.reason.startswith(SCENARIO_PREFIX)
            and tag not in scen_seen
        ):
            scen_c.append(c)
            scen_seen.add(tag)
    scen_c = scen_c[: EXPLORATION // 2]
    expl = (
        scen_c
        + _fill(
            [c for c in rest if c not in scen_c and not c.reason.startswith(SCENARIO_PREFIX)],
            {"recommend": 0, "knowledge": 0, "brand": 0},
            EXPLORATION - len(scen_c),
            prior_expl=scen_c,
        ).exploration
    )
    for c in expl:
        if (
            (thin or ungrounded_terms(c.prompt, corpus))
            and not c.reason.startswith("假设：")
            and not c.reason.startswith(SCENARIO_PREFIX)  # 竞品场景本身就标明是待验证的假设
        ):
            c.reason = "假设：" + c.reason  # 探索位是待验证的假设，明确标出
    from geo.queries.families import group_questions
    from geo.queries.history import materialize

    prompts = [r.prompt for r in kept_revs] + [c.prompt for c in new_fixed + expl]
    if not prompts:
        raise RuntimeError("无可用问题，未生成新版本。请检查资料和审核结果后重试")
    groups = group_questions(gw, prompts)
    gen_report.update(
        {
            "rank_version": ALGO_VERSION,
            "family_method": "partition" if groups else "lexical",
            "exploration_shortfall": EXPLORATION - len(expl),
        }
    )
    # Model calls have finished. Lock only while accepting a version, refreshing
    # the profile so an unrelated simultaneous edit is not overwritten.
    s.refresh(sub, with_for_update=True)
    current = latest_query_set(s, sub.id)
    if (current.version if current else 0) != version - 1:
        raise RuntimeError("问题集已有新版本，请刷新后重试")
    qs = QuerySet(subject_id=sub.id, version=version, note=None)
    s.add(qs)
    s.flush()
    fixed_revs, expl_revs = materialize(s, sub.id, kept, new_fixed, expl, groups)
    for i, r in enumerate(fixed_revs):
        s.add(QuerySetItem(query_set_id=qs.id, prompt_revision_id=r.id, panel="fixed", position=i))
    for i, r in enumerate(expl_revs):
        s.add(
            QuerySetItem(
                query_set_id=qs.id, prompt_revision_id=r.id, panel="exploration", position=i
            )
        )
    parts = [note or ("initial" if not prev else ("rebuild" if rebuild_fixed else "refresh"))]
    if new_fixed and kept_revs:
        parts.append(f"补齐固定位 {len(new_fixed)} 条")
    if short:
        parts.append(
            "缺口："
            + "，".join(f"{GROUP_LABEL[g].split('（')[0]}少 {n} 条" for g, n in short.items())
        )
    if len(expl) < EXPLORATION:
        parts.append(f"探索位缺口 {EXPLORATION - len(expl)} 条")
    if gen_report.get("replaced_refused_fixed"):
        parts.append(f"替换被平台拒答的固定题 {len(gen_report['replaced_refused_fixed'])} 条")
    if thin:
        parts.append("资料少：固定面板只收资料能支撑的问题")
    n_scen = sum(1 for c in expl if c.reason.startswith(SCENARIO_PREFIX))
    if n_scen:
        parts.append(f"竞品场景探索题 {n_scen} 条（{'、'.join(scen)}）")
    qs.note = "；".join(parts)
    sub.profile = {
        **(sub.profile or {}),
        "last_recommend_report": {"version": version, **gen_report},
    }
    s.flush()
    return qs


def families_count(s: Session, qs: QuerySet) -> dict:
    """条数与问题族数分开报（6.5）。"""
    rows = s.execute(
        select(func.count(QuerySetItem.id), func.count(func.distinct(Query.family_id)))
        .join(PromptRevision, PromptRevision.id == QuerySetItem.prompt_revision_id)
        .join(Query, Query.id == PromptRevision.query_id)
        .where(QuerySetItem.query_set_id == qs.id, Query.subject_id == qs.subject_id)
    ).one()
    return {"items": rows[0], "families": rows[1]}


def latest_query_set(s: Session, subject_id: uuid.UUID) -> QuerySet | None:
    """该对象最新一版推荐问题快照。"""
    return s.scalar(
        select(QuerySet)
        .where(QuerySet.subject_id == subject_id)
        .order_by(QuerySet.version.desc())
        .limit(1)
    )


def latest_family_ids(s: Session, subject_id: uuid.UUID) -> set[str] | None:
    """最新问题集里的问题族 ID；没有问题时返回 None（旧对象/测试兜底：不做过滤）。

    问题重建（rebuild_fixed）会换题并产生新 QueryFamily；旧跑批的统计仍挂在旧 family 上。
    计划/对照只能基于**当前问题集**里的族，否则会排出已不存在的主题，复测无法配对。
    """
    qs = latest_query_set(s, subject_id)
    if qs is None:
        return None
    rows = s.execute(
        select(Query.family_id)
        .join(PromptRevision, PromptRevision.query_id == Query.id)
        .join(QuerySetItem, QuerySetItem.prompt_revision_id == PromptRevision.id)
        .join(QueryFamily, QueryFamily.id == Query.family_id)
        .where(
            QuerySetItem.query_set_id == qs.id,
            Query.subject_id == subject_id,
            QueryFamily.subject_id == subject_id,
        )
    ).all()
    return {str(fid) for (fid,) in rows}
