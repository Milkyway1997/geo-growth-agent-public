"""指标核心（7.6、8.2–8.4）：明确分母、unknown 分原因、Wilson 区间、问题族汇总与成簇重采样。

原则：失败/超时/截断/配置偏离/判读缺失进入 unknown，不填 0、不扩大分母；重试不增加分母；
同题重复和跨平台混合不直接塞进 Wilson（返回问题族口径，并说明限制）。"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from dataclasses import dataclass, field

Z = 1.9599639845
DEFINITION_VERSION = "metrics-v3"


def wilson(x: int, n: int, z: float = Z) -> tuple[float, float] | None:
    if n <= 0:
        return None
    p = x / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return center - half, center + half


@dataclass
class SampleRecord:
    """一个计划样本单元的判读结果（每单元只取已确认的有效结果）。"""

    planned_id: str
    family_id: str
    query_id: str
    surface_key: str
    panel: str  # fixed | exploration
    intent_group: str  # recommendation | knowledge | brand
    recommendation_eligible: bool  # 提问前确定
    data_origin: str = "live"
    acquisition_status: str = "complete"  # complete | partial | failed
    turn_finished: bool = True
    text_complete: bool = True
    protocol_match: str = "matched"  # matched | deviated | unknown
    mention: bool | None = None  # None=未判读
    recommended: bool | None = None  # 明确推荐我方；条件推荐不计入 True，另见 conditional
    conditional: bool = False
    citations_complete: bool | None = None
    citation_capable: bool = True  # 入口是否提供可见引用
    own_site_cited: bool | None = None
    has_citation: bool | None = None
    error: str | None = None
    refused: bool = False  # 平台拒答（问题触发安全策略/不当）：unknown，不算未提及

    # Matched observations use immutable acquisition keys, not display names.
    prompt_revision_id: str = ""
    connection_id: str = ""
    config_id: str = ""
    replicate_index: int = 0
    observed_model: str | None = None
    observed_search: str | None = None
    observed_region: str | None = None
    judge_version: str | None = None
    prompt: str = ""
    priority: float | None = None
    citations: list[dict] = field(default_factory=list)
    judgment: dict = field(default_factory=dict)
    attempt_id: str | None = None
    answer_text: str = field(default="", repr=False)
    extra_valid_reasons: list[str] = field(default_factory=list)


@dataclass
class MetricResult:
    name: str
    unit: str
    scope: str
    eligible_n: int
    known_n: int
    unknown_n: int
    positive_n: int
    rate: float | None
    metric_coverage: float | None
    conditional_n: int = 0  # 条件推荐：单列，不计入明确推荐 positive
    unknown_reasons: dict[str, int] = field(default_factory=dict)
    not_applicable_n: int = 0
    interval: tuple[float, float] | None = None
    interval_method: str | None = None
    missingness_bounds: tuple[float, float] | None = None
    notes: list[str] = field(default_factory=list)
    n_queries: int = 0
    n_families: int = 0
    n_surfaces: int = 0
    family_level_rate: float | None = None
    definition_version: str = DEFINITION_VERSION


def _unknown_reason(r: SampleRecord) -> str | None:
    if r.acquisition_status == "failed":
        return f"failed:{r.error or 'unspecified'}"
    if r.acquisition_status not in {"complete", "partial"}:
        return "acquisition_unknown"
    if not r.turn_finished:
        return "turn_unfinished"
    if not r.text_complete or r.acquisition_status == "partial":
        return "text_truncated"
    if r.protocol_match != "matched":
        return f"protocol_{r.protocol_match}"
    if r.refused:
        return "platform_refused"
    return None


def known_mention(r: SampleRecord) -> bool:
    """One eligibility rule for reporting, planning, monthly review and pairing."""
    return r.data_origin == "live" and _unknown_reason(r) is None and type(r.mention) is bool


def citation_exclusion(r: SampleRecord) -> str | None:
    """Shared gate for citation sources, exposure and planning."""
    if r.data_origin != "live":
        return "not_live"
    if reason := _unknown_reason(r):
        return reason
    if not r.citation_capable:
        return "not_applicable"
    if r.citations_complete is not True:
        return "citations_incomplete"
    return None


def family_level(records: list[SampleRecord], positive) -> float | None:
    """先算每个问题族内的均值，再对问题族等权平均（8.3），避免变体多的话题占权重。"""
    by_fam: dict[str, list[bool]] = defaultdict(list)
    for r in records:
        by_fam[r.family_id].append(bool(positive(r)))
    if not by_fam:
        return None
    return sum(sum(v) / len(v) for v in by_fam.values()) / len(by_fam)


def cluster_bootstrap(
    records: list[SampleRecord], positive, n_boot: int = 2000, seed: int = 20261209
) -> tuple[float, float] | None:
    """按问题族成簇重采样的 95% 区间（固定种子）。簇太少或退化时返回 None（调用方说明限制）。"""
    by_fam: dict[str, list[bool]] = defaultdict(list)
    for r in records:
        by_fam[r.family_id].append(bool(positive(r)))
    fams = list(by_fam.values())
    if len(fams) < 5:
        return None
    rnd = random.Random(seed)
    vals = []
    for _ in range(n_boot):
        s = [rnd.choice(fams) for _ in fams]
        vals.append(sum(sum(v) / len(v) for v in s) / len(s))
    vals.sort()
    lo, hi = vals[int(0.025 * n_boot)], vals[int(0.975 * n_boot) - 1]
    return None if lo == hi else (lo, hi)


def binary_metric(
    name: str,
    records: list[SampleRecord],
    *,
    applies,
    judged,
    positive,
    scope: str,
    unit: str = "answers",
) -> MetricResult:
    """答案级二元比例。applies：预先确定的适用条件（不得看答案）；judged：该指标的判读是否已完成。"""
    live = [r for r in records if r.data_origin == "live"]
    elig = [r for r in live if applies(r)]
    na = len(live) - len(elig)
    known, reasons = [], defaultdict(int)
    for r in elig:
        why = _unknown_reason(r)
        if why is None and not judged(r):
            why = "not_judged"
        if why:
            reasons[why] += 1
        else:
            known.append(r)
    pos = sum(1 for r in known if positive(r))
    res = MetricResult(
        name=name,
        unit=unit,
        scope=scope,
        eligible_n=len(elig),
        known_n=len(known),
        unknown_n=len(elig) - len(known),
        positive_n=pos,
        rate=(pos / len(known)) if known else None,
        metric_coverage=(len(known) / len(elig)) if elig else None,
        unknown_reasons=dict(reasons),
        # Identification bounds on these eligible answers (not a confidence interval).
        missingness_bounds=(pos / len(elig), (pos + len(elig) - len(known)) / len(elig))
        if elig
        else None,
        not_applicable_n=na,
        n_queries=len({r.query_id for r in known}),
        n_families=len({r.family_id for r in known}),
        n_surfaces=len({r.surface_key for r in known}),
    )
    if not known:
        res.notes.append("分母为 0，返回 N/A（不是 0%）")
        return res
    res.family_level_rate = family_level(known, positive)
    independent = len(known) == res.n_queries == res.n_families and res.n_surfaces == 1
    if independent:
        res.interval, res.interval_method = wilson(pos, len(known)), "wilson"
    else:
        res.interval, res.interval_method = (
            cluster_bootstrap(known, positive),
            "cluster_bootstrap_by_family",
        )
        res.notes.append(
            "同族观测可能相关，未直接套用 Wilson。区间对应问题族等权均值，小样本覆盖率可能不足"
        )
        if res.interval is None:
            res.notes.append("问题族过少或区间退化，仅展示数据，不作确定性结论")
    if len(known) < 8:
        res.notes.append("样本不足（有效单元 < 8），区间很宽，勿据此下强结论")
    return res


def non_brand_mention_rate(records: list[SampleRecord], scope: str = "all") -> MetricResult:
    return binary_metric(
        "non_brand_mention_rate",
        [r for r in records if scope == "all" or r.panel == scope],
        scope=scope,
        applies=lambda r: r.intent_group != "brand",
        judged=lambda r: type(r.mention) is bool,
        positive=lambda r: r.mention is True,
    )


def non_brand_recommendation_rate(
    records: list[SampleRecord], scope: str = "fixed"
) -> MetricResult:
    rs = [r for r in records if scope == "all" or r.panel == scope]
    m = binary_metric(
        "non_brand_recommendation_rate",
        rs,
        scope=f"{scope}_panel",
        applies=lambda r: r.intent_group != "brand" and r.recommendation_eligible,
        judged=lambda r: type(r.recommended) is bool,
        positive=lambda r: r.recommended is True,
    )
    m.conditional_n = sum(
        1
        for r in rs
        if r.data_origin == "live"
        and r.intent_group != "brand"
        and r.recommendation_eligible
        and type(r.recommended) is bool
        and r.conditional
        and _unknown_reason(r) is None
    )
    if m.conditional_n:
        m.notes = [*m.notes, f"条件推荐 {m.conditional_n} 条单列，不计入明确推荐"]
    return m


def citation_coverage_rate(records: list[SampleRecord], scope: str = "all") -> MetricResult:
    """有可见引用的答案 ÷ 引用状态可判定答案。入口不提供引用能力→不适用，不是 0。"""
    return binary_metric(
        "answer_citation_coverage",
        [r for r in records if scope == "all" or r.panel == scope],
        scope=scope,
        applies=lambda r: r.citation_capable,
        judged=lambda r: r.citations_complete is True and r.has_citation is not None,
        positive=lambda r: r.has_citation is True,
    )


def sampling_coverage(records: list[SampleRecord], planned_count: int) -> float | None:
    ok = sum(1 for r in records if r.data_origin == "live" and _unknown_reason(r) is None)
    return ok / planned_count if planned_count else None
