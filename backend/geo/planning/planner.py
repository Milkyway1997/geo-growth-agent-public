"""精准发布计划（闭环第 3 环）：本周给哪些问题族发内容、发到哪个渠道、哪些问题族留作对照。

算法（planner-v2）：
1. 需求 need_f = (1 − p_mention_f) × (0.5 + 0.5 × priority_f) × (0.75 + 0.5 × winnable_f)：越少被提及、业务越重要、
   越“打得赢”，越值得做。p_mention 是 Beta(1,1) 收缩值；没有可判读样本的问题族不进计划（unknown 不当作“没提及”）。
   winnable_f（v2）＝该问题族里 AI 推荐同类商家时写出的理由中，我方资料有真实事实可写的比例（口碑、价格除外），
   (W+1)/(T+2) 收缩；没有数据时 0.5 → 乘数正好 1，与 v1 相同。
2. 渠道适配 fit_fc = (k_fc + m·p_c) / (n_f + m)：该问题族的回答里该渠道被展示的比例，向渠道总体比例 p_c 收缩
   （m = FIT_STRENGTH）。数据少时以总体和先验为主，数据多了以该主题的实测为主。
3. 效果 e_c：处理组改善率 θ_t 的后验期望（Beta，先验见下），对照组 θ_c 同理
   （按同一对象、入口和配对处理渠道取对照；样本不足时用假定漂移 ASSUMED_DRIFT）；e_c = max(UPLIFT_FLOOR, θ_t − θ_c)。
   θ_t 的先验以“对照 + PRIOR_T_LIFT”为中心、强度 PRIOR_T_STRENGTH：没有历史时各渠道机会均等（乐观 → 会被尝试）；
   历史多了，效果估计向实测收敛，证据显示无效的渠道被选得越来越少（“越用越准”）。
   先验属于产品假设，敏感性实验见 benchmarks/strategy.py。
4. 价值 v_fc = need_f × (FIT_FLOOR + (1 − FIT_FLOOR)·fit_fc) × e_c。FIT_FLOOR 保证没被引用过的渠道也有机会被试。
5. 对照：候选问题族按 need 排序、相邻两两配对，每对按种子确定一个处理、一个对照（配对随机化）。
   近 30 天发过内容的问题族不能当对照（被污染）；仍在对照期的问题族本周不发。
6. 产能：只用副账号（role=secondary, status=active）；每账号每周上限 weekly_cap，账号建立不满 14 天时上限 ≤ 2（预热）。
   没有登记账号时按默认首批渠道给“建议计划”，并标注 account_missing（不会发布）。

全部参数都写在本文件常量里，结果带 basis 便于复核；同一输入 + 同一种子 → 同一计划。
"""

from __future__ import annotations

import hashlib
import math
import random
from dataclasses import dataclass, field

PLANNER_VERSION = "planner-v2"
FIT_STRENGTH = 4.0
FIT_FLOOR = 0.35
ASSUMED_DRIFT = 0.25
MIN_CONTROL = 3
WARMUP_DAYS = 14
WARMUP_CAP = 2
DEFAULT_CHANNELS = ("douyin", "baijiahao")  # 建议渠道（本地消费类）
DEFAULT_CHANNELS_BY_TYPE = {  # 没登记副账号时的建议渠道
    "local_consumer": ("douyin", "baijiahao"),
    "b2b_service": ("baijiahao", "sohu"),
    "online_retail": ("douyin", "xiaohongshu"),
}
DEFAULT_CAP = 2


@dataclass
class FamilyIn:
    family_id: str
    label: str
    p_mention: float
    known_n: int
    priority: float
    channel_answers: dict[str, int]
    cite_n: int
    publishable: bool = True  # False：品牌核验题等
    recently_published: bool = False  # 近 30 天发过内容 → 不能做对照
    in_control: bool = False  # 仍在对照期 → 本周不发
    winnable: float = 0.5  # v2：同行被推荐的理由里我方有事实可写的比例（收缩后）；无数据 0.5


@dataclass
class ChannelIn:
    key: str
    p_overall: float  # 渠道总体被展示概率（收缩值）
    capacity: int  # 本周可发篇数（同渠道共享历史，已扣除近七天已发）
    accounts: list[str] = field(default_factory=list)
    account_missing: bool = False
    # 效果记忆（该对象、入口、渠道）：处理组与对照组的配对计数
    room: int = 0
    improved: int = 0
    control_room: int = 0
    control_improved: int = 0


def need(f: FamilyIn) -> float:
    return (1 - f.p_mention) * (0.5 + 0.5 * f.priority) * (0.75 + 0.5 * f.winnable)


def fit(f: FamilyIn, c: ChannelIn, strength: float = FIT_STRENGTH) -> float:
    return (f.channel_answers.get(c.key, 0) + strength * c.p_overall) / (f.cite_n + strength)


UPLIFT_FLOOR = 0.01  # 证据显示无效的渠道仍保留极小机会（防止早期噪声把渠道永久判死）
PRIOR_T_STRENGTH = 50.0  # 处理组改善率的先验强度（相当于多少个配对问题）
PRIOR_T_LIFT = 0.15  # 先验：发内容后改善率比对照高多少（乐观先验，促使未试过的渠道被试）


def effect_sample(c: ChannelIn, rng: random.Random | None) -> tuple[float, dict]:
    """渠道效果 = 处理组改善率 − 对照组改善率（“发了比不发多改善多少”）。
    调用方将对照分配给配对处理的渠道。返回排序权重及保留正负号的估计明细。"""
    controlled = c.control_room >= MIN_CONTROL
    ca, cb = 1 + c.control_improved, 1 + max(0, c.control_room - c.control_improved)
    ctl_mean = ca / (ca + cb) if controlled else ASSUMED_DRIFT
    m0 = min(0.95, ctl_mean + PRIOR_T_LIFT)
    a = PRIOR_T_STRENGTH * m0 + c.improved
    b = PRIOR_T_STRENGTH * (1 - m0) + max(0, c.room - c.improved)
    if rng is None:  # 期望值（展示用）
        t, ctl = a / (a + b), ctl_mean
    else:
        t = rng.betavariate(a, b)
        ctl = rng.betavariate(ca, cb) if controlled else ASSUMED_DRIFT
    u = t - ctl
    return max(UPLIFT_FLOOR, u), {
        "treated": [c.improved, c.room],
        "control": [c.control_improved, c.control_room] if controlled else "assumed",
        "uplift": round(u, 3),
        "learned": c.room > 0,
    }


def _coin(seed: str, key: str) -> bool:
    return hashlib.sha256(f"{seed}|{key}".encode()).digest()[0] % 2 == 0


def make_plan(
    families: list[FamilyIn],
    channels: list[ChannelIn],
    seed: str,
    max_items: int | None = None,
    explore: bool = False,
    fit_strength: float | None = None,
    fit_floor: float | None = None,
) -> dict:
    """默认用效果的后验期望（乐观先验 + 题材适配已带来足够的分散尝试）；explore=True 改用 Thompson 采样。
    先验可能失准。排序权重设有探索下限，展示的差值保留负号。"""
    rng = random.Random(int(hashlib.sha256(seed.encode()).hexdigest()[:12], 16))
    fs_, ff_ = fit_strength or FIT_STRENGTH, FIT_FLOOR if fit_floor is None else fit_floor
    cand = [f for f in families if f.publishable and f.known_n > 0 and not f.in_control]
    cand.sort(key=lambda f: (-need(f), f.family_id))
    # 配对随机化：相邻两两成对；能做对照的才配对，否则单列为处理候选
    treat_order: list[tuple[FamilyIn, FamilyIn | None]] = []
    pending: FamilyIn | None = None
    for f in cand:
        if pending is None:
            pending = f
            continue
        a, b = pending, f
        pending = None
        if a.recently_published and b.recently_published:
            treat_order += [(a, None), (b, None)]
            continue
        if a.recently_published or b.recently_published:
            t, ctl = (a, b) if a.recently_published else (b, a)
        else:
            t, ctl = (a, b) if _coin(seed, a.family_id + b.family_id) else (b, a)
        treat_order.append((t, ctl))
    if pending is not None:
        treat_order.append((pending, None))

    cap = {c.key: c.capacity for c in channels}
    total_cap = sum(cap.values()) if max_items is None else min(max_items, sum(cap.values()))
    items, controls, skipped = [], [], []
    for t, ctl in treat_order:
        if len(items) >= total_cap:
            break
        best = None
        for c in channels:
            if cap[c.key] <= 0:
                continue
            e, basis = effect_sample(c, rng if explore else None)
            ft = fit(t, c, fs_)
            v = need(t) * (ff_ + (1 - ff_) * ft) * e
            if best is None or v > best[0]:
                best = (v, c, ft, e, basis)
        if best is None:
            break
        v, c, ft, e, basis = best
        cap[c.key] -= 1
        weight, details = effect_sample(c, None)
        items.append(
            {
                "family_id": t.family_id,
                "label": t.label,
                "channel": c.key,
                "account_missing": c.account_missing,
                "accounts": c.accounts,
                "value": round(v, 4),
                "need": round(need(t), 3),
                "p_mention": round(t.p_mention, 3),
                "known_n": t.known_n,
                "priority": round(t.priority, 3),
                "fit": round(ft, 3),
                "fit_evidence": [t.channel_answers.get(c.key, 0), t.cite_n],
                "effect_sampled": round(e, 3),
                "effect_mean": details["uplift"],
                "effect_weight": round(weight, 3),
                "effect_basis": basis,
                "control_family_id": ctl.family_id if ctl else None,
            }
        )
        if ctl:
            controls.append(
                {"family_id": ctl.family_id, "label": ctl.label, "paired_with": t.family_id}
            )
    used = {i["family_id"] for i in items} | {c["family_id"] for c in controls}
    skipped = [f.family_id for f in cand if f.family_id not in used]
    # 产能没用完时写明原因（例如：某渠道 2 篇产能未排，运营会以为漏排）
    left = {k: v for k, v in cap.items() if v > 0}
    unused = None
    if left:
        unused = {
            "channels": left,
            "candidates": len(cand),
            "as_controls": len(controls),
            "excluded": {
                "not_publishable": sum(1 for f in families if not f.publishable),
                "no_data": sum(1 for f in families if f.publishable and f.known_n <= 0),
                "in_control": sum(
                    1 for f in families if f.publishable and f.known_n > 0 and f.in_control
                ),
            },
            "why": (
                "可排的问题族不够：每两个问题族一个发内容、一个留作对照（才能测出效果），"
                f"本周可排 {len(cand)} 个 → 发 {len(items)} 篇、对照 {len(controls)} 个"
                if len(items) < total_cap
                else "已达本周篇数上限"
            ),
        }
    return {
        "version": PLANNER_VERSION,
        "seed": seed,
        "items": items,
        "controls": controls,
        "not_scheduled": skipped,
        "capacity": {c.key: c.capacity for c in channels},
        "unused_capacity": unused,
        "params": {
            "FIT_STRENGTH": fs_,
            "FIT_FLOOR": ff_,
            "explore": explore,
            "ASSUMED_DRIFT": ASSUMED_DRIFT,
            "UPLIFT_FLOOR": UPLIFT_FLOOR,
            "PRIOR_T_STRENGTH": PRIOR_T_STRENGTH,
            "PRIOR_T_LIFT": PRIOR_T_LIFT,
            "MIN_CONTROL": MIN_CONTROL,
            "WARMUP_DAYS": WARMUP_DAYS,
            "WARMUP_CAP": WARMUP_CAP,
        },
    }


def expected_uplift(c: ChannelIn) -> float:
    """Signed posterior estimate, including potential harm."""
    return effect_sample(c, None)[1]["uplift"]


def ranking_weight(c: ChannelIn) -> float:
    """The optimistic floor applies only to ranking."""
    return effect_sample(c, None)[0]


def entropy(xs: list[str]) -> float:
    """渠道分配的分散程度（模拟评估用）。"""
    n = len(xs)
    if not n:
        return 0.0
    from collections import Counter

    return -sum(k / n * math.log(k / n) for k in Counter(xs).values())
