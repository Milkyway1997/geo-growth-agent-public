"""行动排序与去重（9.5）。ActionScore = 100 × (0.30B + 0.25G + 0.20C + 0.15U + 0.10L) / (1 + E)，
E = 预计活跃分钟 / 参考分钟（默认 30），E ≥ 0，不限于 0–1。等待平台审核的时间不算活跃工时。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

REFERENCE_MINUTES = 30.0
WEIGHTS = {"B": 0.30, "G": 0.25, "C": 0.20, "U": 0.15, "L": 0.10}
assert abs(sum(WEIGHTS.values()) - 1) < 1e-9
SCORE_VERSION = "action-score-v1"

# 工时缺失时的透明先验（分钟，标注为估计）
PRIOR_MINUTES = {
    "fix_meta": 10,
    "fix_status": 20,
    "update_page": 60,
    "new_page": 90,
    "fix_contact": 15,
    "structured_data": 25,
    "internal_links": 20,
    "publish_content": 30,  # 半自动：起草/检查由系统完成，人工粘贴发布与登记链接
    "other": 45,
}


@dataclass
class ActionInput:
    kind: str
    target: str  # 目标页面/渠道
    cluster: str  # 问题簇或问题类型
    B: float
    G: float
    C: float
    U: float
    L: float | None = None  # 无历史同类效果：中性先验 0.5
    active_minutes: float | None = None  # 活跃工作量；等待审核不计入


@dataclass
class ScoredAction:
    score: float
    E: float
    minutes: float
    minutes_estimated: bool
    L_estimated: bool
    version: str = SCORE_VERSION


def effort_E(minutes: float, reference: float = REFERENCE_MINUTES) -> float:
    return max(0.0, minutes) / reference


def _c(x: float) -> float:
    return max(0.0, min(1.0, x))


def score_action(a: ActionInput, reference: float = REFERENCE_MINUTES) -> ScoredAction:
    est = a.active_minutes is None
    minutes = PRIOR_MINUTES.get(a.kind, PRIOR_MINUTES["other"]) if est else a.active_minutes
    L = 0.5 if a.L is None else a.L
    E = effort_E(minutes, reference)
    raw = (
        WEIGHTS["B"] * _c(a.B)
        + WEIGHTS["G"] * _c(a.G)
        + WEIGHTS["C"] * _c(a.C)
        + WEIGHTS["U"] * _c(a.U)
        + WEIGHTS["L"] * _c(L)
    )
    return ScoredAction(
        score=round(100 * raw / (1 + E), 2),
        E=round(E, 4),
        minutes=minutes,
        minutes_estimated=est,
        L_estimated=a.L is None,
    )


def fingerprint(subject_id: str, kind: str, target: str, cluster: str) -> str:
    """相同对象、目标页面、问题类型与问题簇 → 同一指纹；重复发现更新原任务，不重建。"""

    def norm(s: str) -> str:
        return re.sub(r"/+$", "", re.sub(r"^https?://(www\.)?", "", s.strip().lower()))

    key = "|".join([subject_id, kind, norm(target), norm(cluster)])
    return hashlib.sha256(key.encode()).hexdigest()[:24]
