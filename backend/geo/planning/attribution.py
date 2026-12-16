"""信源归因（闭环第 2 环）：按**问题族**汇总消费端回答真实展示的引用来源，回答“平台回答这类问题时靠哪些渠道”。

口径（与 7.6/7.7 一致）：
- 提及率分母：可判读样本（完成、未截断、协议匹配、已判读）；失败/超时是 unknown，不算未提及。
- 渠道分母：引用提取完整且协议匹配的回答；只有 displayed_citation 计入。
- 同一问题的重复采样不是独立样本：报告里同时给出“回答数”和“涉及问题数/轮次数”，不做显著性检验。
- 只汇总 live 数据（fixture 不混入真实趋势）。
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.channels.registry import business_type, channel_of, load, weight
from geo.metrics.core import citation_exclusion, known_mention
from geo.observations.citations import is_own
from geo.storage.models import (
    QueryFamily,
    Run,
    Subject,
)

RUN_WINDOW = 6  # 最近几次 run 参与归因（越新越能反映平台当前的信源）
ATTR_VERSION = "attribution-v2"


@dataclass
class FamilyStats:
    family_id: str
    label: str
    intent_group: str  # recommendation | knowledge | brand
    eligible: bool  # 推荐资格（提问前确定）
    priority: float  # 0-1，来自推荐问题的业务优先级
    surface: str | None = None
    prompts: dict[str, str] = field(default_factory=dict)  # prompt_revision_id -> 原文
    known_n: int = 0  # 可判读回答数
    mention_n: int = 0
    unknown_n: int = 0
    runs: set = field(default_factory=set)
    cite_n: int = 0  # 引用可核对的回答数（渠道分母）
    channel_answers: Counter = field(default_factory=Counter)
    domains: Counter = field(default_factory=Counter)
    own_cited: int = 0
    cited_titles: dict = field(
        default_factory=dict
    )  # 渠道（或域名）-> 被引用页面标题（去重，最多 5 个）

    @property
    def p_mention(self) -> float:
        """Beta(1,1) 收缩后的提及概率；没有可判读样本时为 0.5（未知，不是 0）。"""
        return (self.mention_n + 1) / (self.known_n + 2)

    def to_dict(self, top: int = 6) -> dict:
        return {
            "family_id": self.family_id,
            "label": self.label,
            "intent_group": self.intent_group,
            "eligible": self.eligible,
            "priority": round(self.priority, 3),
            "prompts": list(self.prompts.values())[:3],
            "known_n": self.known_n,
            "mention_n": self.mention_n,
            "unknown_n": self.unknown_n,
            "p_mention": round(self.p_mention, 3),
            "runs": len(self.runs),
            "citation_checked_n": self.cite_n,
            "channels": [
                {"channel": c, "answers": n, "share": round(n / self.cite_n, 3)}
                for c, n in self.channel_answers.most_common(top)
            ],
            "top_domains": [{"domain": d, "answers": n} for d, n in self.domains.most_common(top)],
            "own_cited": self.own_cited,
        }


def recent_runs(s: Session, sub: Subject, window: int = RUN_WINDOW) -> list[Run]:
    """常规观测窗口：只取日常监测/验收/实验 run；复测与复测专用基线（d0）只用于效果对比，不进来源归因/排期。"""
    return list(
        s.scalars(
            select(Run)
            .where(
                Run.subject_id == sub.id,
                Run.data_origin == "live",
                Run.purpose.notin_(("retest", "retest_base")),
            )
            .order_by(Run.created_at.desc())
            .limit(window)
        )
    )


def _by_surface(s: Session, sub: Subject, runs: list[Run] | None = None) -> tuple[dict, Counter]:
    from geo.observations.executor import sample_records

    runs = recent_runs(s, sub) if runs is None else runs
    groups = {}
    counts = Counter()
    for run in runs:
        if (
            run.subject_id != sub.id
            or run.data_origin != "live"
            or run.purpose in ("retest", "retest_base")
        ):
            continue
        records = sample_records(s, run)
        labels = dict(
            s.execute(
                select(QueryFamily.id, QueryFamily.label).where(
                    QueryFamily.subject_id == sub.id,
                    QueryFamily.id.in_({uuid.UUID(r.family_id) for r in records}),
                )
            ).all()
        )
        for r in records:
            counts[r.surface_key] += 1
            fams = groups.setdefault(r.surface_key, {})
            fs = fams.get(r.family_id)
            if fs is None:
                fs = fams[r.family_id] = FamilyStats(
                    family_id=r.family_id,
                    label=labels.get(uuid.UUID(r.family_id), r.family_id[:8]),
                    intent_group=r.intent_group,
                    eligible=r.recommendation_eligible,
                    priority=0.5,
                    surface=r.surface_key,
                )
            fs.prompts.setdefault(r.prompt_revision_id, r.prompt)
            if isinstance(r.priority, int | float):
                fs.priority = max(fs.priority, min(1.0, r.priority / 100))
            if not known_mention(r):
                fs.unknown_n += 1
                continue
            fs.known_n += 1
            fs.mention_n += bool(r.mention)
            fs.runs.add(str(run.id))
            if citation_exclusion(r):
                continue
            fs.cite_n += 1
            chans, doms, own = set(), set(), False
            for c in r.citations:
                if c.get("kind") != "displayed_citation" or not c.get("domain"):
                    continue
                doms.add(c["domain"].lower().removeprefix("www."))
                own |= is_own(c["domain"], sub.website)
                k = channel_of(c["domain"])
                if k:
                    chans.add(k)
                t = (c.get("title") or "").strip()[:80]
                bucket = fs.cited_titles.setdefault(k or "other", [])
                if t and t not in bucket and len(bucket) < 5:
                    bucket.append(t)
            fs.channel_answers.update(chans)
            fs.domains.update(doms)
            fs.own_cited += own
    return groups, counts


def primary_surface(counts: Counter) -> str | None:
    """A deterministic, outcome-blind default for a single planning reference."""
    return min(counts, key=lambda k: (-counts[k], k), default=None)


def family_stats(
    s: Session, sub: Subject, runs: list[Run] | None = None, *, surface: str | None = None
) -> dict[str, FamilyStats]:
    groups, counts = _by_surface(s, sub, runs)
    return groups.get(surface or primary_surface(counts), {})


def channel_priors(fams: dict[str, FamilyStats], btype: str, strength: float = 5.0) -> dict:
    """渠道总体被展示概率 p_c：全部可核对回答里该渠道出现的比例，用对象类型的先验权重做收缩。
    回答很少时接近先验（标注 estimated），回答多了以实测为主。"""
    n = sum(f.cite_n for f in fams.values())
    k = Counter()
    for f in fams.values():
        k.update(f.channel_answers)
    out = {}
    for c in load()["channels"]:
        prior = 0.3 * weight(c, btype)  # 先验：重要性权重 → 保守的出现概率
        out[c] = {
            "p": (k[c] + strength * prior) / (n + strength),
            "answers": k[c],
            "n": n,
            "estimated": n < 10,
        }
    return out


def attribution_report(s: Session, sub: Subject, surface: str | None = None) -> dict:
    runs = recent_runs(s, sub)
    groups, counts = _by_surface(s, sub, runs)
    selected = surface or primary_surface(counts)
    fams = groups.get(selected, {})
    btype, bsrc = business_type(sub)
    pri = channel_priors(fams, btype)
    cfg = load()["channels"]
    overall = sorted(
        (
            {
                "channel": c,
                "name": cfg[c]["name"],
                "category": cfg[c]["category"],
                "answers": v["answers"],
                "share": round(v["answers"] / v["n"], 3) if v["n"] else None,
                "p_smoothed": round(v["p"], 3),
            }
            for c, v in pri.items()
            if v["answers"]
        ),
        key=lambda x: -x["answers"],
    )
    rows = sorted(
        (f.to_dict() for f in fams.values() if f.intent_group != "brand"),
        key=lambda d: (d["p_mention"], -d["priority"]),
    )
    return {
        "version": ATTR_VERSION,
        "surface": selected,
        "surfaces": dict(sorted(counts.items())),
        "reference_surface": primary_surface(counts),
        "business_type": btype,
        "business_type_source": bsrc,
        "runs": [str(r.id) for r in runs],
        "answers_known": sum(f.known_n for f in fams.values()),
        "answers_unknown": sum(f.unknown_n for f in fams.values()),
        "answers_citation_checked": sum(f.cite_n for f in fams.values()),
        "channels_overall": overall,
        "families": rows,
        "note": "按平台分别汇总，默认选计划单元最多的平台，同量按平台键排序。同一问题的重复回答不是独立样本，比例只表示方向。"
        "只统计页面真实展示的引用；搜索聚合页（神马、百度 App）反映被抓取的底层内容，不能直接发布。",
    }
