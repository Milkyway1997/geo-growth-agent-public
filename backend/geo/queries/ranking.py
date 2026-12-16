"""问题推荐的纯算法部分（6.3）：规范化去重、优先级 P、MMR 多样性重排、24 固定 + 6 探索分配。
算法版本随结果记录；相似度先用字符二元组 Jaccard（无外部依赖），之后可换语义向量，不改接口。"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

ALGO_VERSION = "rank-v3"  # 分地域去重、保护数字和否定词，并在面板各阶段共享需求上限
WEIGHTS = {"B": 0.25, "D": 0.15, "I": 0.15, "G": 0.15, "N": 0.10, "T": 0.10, "F": 0.10}
assert abs(sum(WEIGHTS.values()) - 1) < 1e-9

INTENT_RECOMMEND = {
    "供应商发现",
    "供应商比较",
    "能力匹配",
    "区域发现",
    "区域比较",
    "场景采购",
    "服务组合",
}
INTENT_KNOWLEDGE = "知识/信源"
INTENT_BRAND = "品牌核验"


@dataclass
class Candidate:
    keyword: str
    prompt: str
    intent: str
    reason: str = ""
    region: str | None = None
    factors: dict[str, float | None] = field(default_factory=dict)  # B D I G N T F，None=未知
    source: str = "model"  # model | consultation | history | staff
    priority: float = 0.0
    d_estimated: bool = False
    need: str | None = None  # 来源客户需求（question-gen-v2）
    rule_issues: list[str] = field(default_factory=list)

    @property
    def recommendation_eligible(self) -> bool:
        """推荐资格在提问前由意图决定并随问题版本保存，不看答案（6.4）。"""
        return self.intent in INTENT_RECOMMEND


def normalize(s: str) -> str:
    """Keep lexical boundaries between Latin words. NFKC covers full-width text."""
    text = " ".join(unicodedata.normalize("NFKC", s).casefold().split())
    text = re.sub(r"(?<![a-z0-9])\s+|\s+(?![a-z0-9])", "", text)
    return re.sub(r"[。?!、;:,“”\"'()《》]|(?<!\d)\.|\.(?!\d)", "", text)


def bigrams(s: str) -> set[str]:
    n = normalize(s).replace(" ", "")
    return {n[i : i + 2] for i in range(len(n) - 1)} or {n}


def _overlap(x: set[str], y: set[str]) -> float:
    common = len(x & y)
    return common / (len(x) + len(y) - common)


def similarity(a: str, b: str) -> float:
    return _overlap(bigrams(a), bigrams(b))


def _constraints(prompt: str) -> tuple[str, ...]:
    # A distance, group size or negation can change the answer despite high overlap.
    prompt = prompt.replace("有没有", "有").replace("能不能", "能").replace("可不可以", "可以")
    return tuple(
        re.findall(
            r"\d+(?:\.\d+)?|不|没|无|非|别|(?:\b(?:not|no|without|never|except)|\b(?:isnt|arent|cant|dont|doesnt|wont|cannot))\b",
            prompt,
        )
    )


def dedupe(cands: list[Candidate], threshold: float = 0.85) -> list[Candidate]:
    """Preserve first occurrence within region and intent, including short queries."""
    kept = []
    seen = set()
    groups = {}
    for c in cands:
        text = normalize(c.prompt)
        scope = (normalize(c.region or ""), c.intent, _constraints(text))
        if (scope, text) in seen:
            continue
        grams = bigrams(c.prompt)
        compact = text.replace(" ", "")
        group = groups.setdefault(scope, [])
        if any(other != compact and _overlap(grams, g) >= threshold for other, g in group):
            continue
        group.append((compact, grams))
        seen.add((scope, text))
        kept.append(c)
    return kept


def valid_factor(x: object) -> bool:
    return type(x) in (int, float) and 0 <= x <= 1 and math.isfinite(x)


def priority(c: Candidate) -> float:
    """P = 100 × Σ w_i·f_i。D 未知时用中性先验 0.5 并标注为估计，其余因子缺失按 0.5 处理同样标注。"""
    c.d_estimated = False
    total = 0.0
    for k, w in WEIGHTS.items():
        v = c.factors.get(k)
        if not valid_factor(v):
            v = 0.5
            if k == "D":
                c.d_estimated = True
        total += w * max(0.0, min(1.0, v))
    # 门控（不在加权和里，避免被其它高分掩盖）：不像真人问的、可能被平台拒答的问题整体降权
    r, s_ = c.factors.get("R"), c.factors.get("S")
    if valid_factor(r):
        total *= 0.4 + 0.6 * max(0.0, min(1.0, r))
    if valid_factor(s_):
        total *= max(0.0, min(1.0, s_))
    c.priority = round(100 * total, 2)
    return c.priority


MAX_PER_NEED = 2


def mmr_select(
    cands: list[Candidate], k: int, lam: float = 0.8, *, previous: tuple[Candidate, ...] = ()
) -> list[Candidate]:
    """Greedy MMR. Keep one running max per candidate, ties resolve by input order."""
    if k <= 0 or not cands:
        return []
    used = Counter(c.need for c in previous if c.need)
    grams = [bigrams(c.prompt) for c in cands]
    relevance = [lam * (priority(c) / 100) for c in cands]
    max_sim = [0.0] * len(cands)
    chosen = []
    pool = list(range(len(cands)))
    while len(chosen) < k:
        pool = [i for i in pool if not cands[i].need or used[cands[i].need] < MAX_PER_NEED]
        if not pool:
            break
        idx = max(pool, key=lambda i: relevance[i] - (1 - lam) * max_sim[i])
        chosen.append(cands[idx])
        pool.remove(idx)
        if cands[idx].need:
            used[cands[idx].need] += 1
        for i in pool:
            max_sim[i] = max(max_sim[i], _overlap(grams[i], grams[idx]))
    return chosen


@dataclass
class Panel:
    fixed: list[Candidate]
    exploration: list[Candidate]


def assign_panels(
    cands: list[Candidate],
    fixed_recommend: int = 16,
    fixed_knowledge: int = 4,
    fixed_brand: int = 4,
    exploration: int = 6,
    lam: float = 0.8,
    *,
    previous_fixed: tuple[Candidate, ...] = (),
    previous_exploration: tuple[Candidate, ...] = (),
) -> Panel:
    """默认 24 固定（16 推荐 + 4 知识 + 4 品牌）+ 6 探索（均为推荐类新采购场景）。
    某类候选不足时不凑数，如实返回更少条（调用方据此补充生成）。"""
    rec = [c for c in cands if c.recommendation_eligible]
    kno = [c for c in cands if c.intent == INTENT_KNOWLEDGE]
    bra = [c for c in cands if c.intent == INTENT_BRAND]
    fixed_rec = mmr_select(rec, fixed_recommend, lam, previous=previous_fixed)
    fixed_kno = mmr_select(kno, fixed_knowledge, lam, previous=(*previous_fixed, *fixed_rec))
    fixed_brand_rows = mmr_select(
        bra, fixed_brand, lam, previous=(*previous_fixed, *fixed_rec, *fixed_kno)
    )
    rest = [c for c in rec if c not in fixed_rec]
    # 探索位优先取"场景采购/服务组合"这类新场景，其次其余推荐类
    scen = [c for c in rest if c.intent in ("场景采购", "服务组合")]
    expl = mmr_select(scen, exploration, lam, previous=previous_exploration)
    if len(expl) < exploration:  # 新场景类不够时，用其余推荐类补齐，不让探索位空着
        expl += mmr_select(
            [c for c in rest if c not in expl],
            exploration - len(expl),
            lam,
            previous=(*previous_exploration, *expl),
        )
    return Panel(
        fixed=fixed_rec + fixed_kno + fixed_brand_rows,
        exploration=expl,
    )
