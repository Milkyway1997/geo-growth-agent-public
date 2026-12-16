"""消费端提问节奏。

这些参数是硬约束，不是建议：
- 打开页面后先等页面稳定（page_settle_s）再发；输入分段、带停顿（typing_*）；
- 同一账号两题之间至少 min_interval_s；一次会话最多 max_per_session 题，然后休息 session_rest_s；
- 平台拒答/验证码后冷却 cooldown_after_refusal_s / cooldown_after_captcha_s，期间不再提问。
状态按浏览器 profile（＝账号）持久化在 runtime/pacing_state.json：后端重启不会清掉冷却。
这是降低对平台的压力，不是规避检测：不换号、不换网络、不绕过验证码。

账号保护规则：
- 每个账号每天最多 daily_cap 题，只在 active_hours（北京时间）里问；题间 4–10 分钟，一次最多 2 题，然后休息 2–4 小时；
- 同一账号 dedupe_window_h 小时内不重复问同一个（或几乎相同的）问题；每个单元只发一次（max_attempts=1，失败留给之后补采）；
- 出现封禁/禁言/违规提示 → 该账号进入“保护停用”（hold），所有自动提问停止，只有负责人确认后才能解除；
  7 天内第 2 次验证码同样进入 hold；配置里 disabled_reason 非空的平台一律不自动提问。

配置：config/surfaces.yaml 的 pacing.defaults 与 pacing.<surface_key>；
GEO_PACING_SCALE 把所有时长按比例缩放（测试用 0；正式运行保持 1）。
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

import yaml

_CFG = Path(__file__).resolve().parents[3] / "config" / "surfaces.yaml"
_STATE = Path(
    os.environ.get(
        "GEO_PACING_STATE",
        Path(__file__).resolve().parents[3] / "runtime" / "pacing_state.json",
    )
)
_LOCK = threading.Lock()

DEFAULTS: dict = {
    "page_settle_s": [30, 75],  # 打开/刷新页面后等待
    "typing_chunk_chars": [2, 6],  # 分段输入：每段字数
    "typing_char_delay_ms": [110, 260],  # 段内逐字延迟
    "typing_pause_s": [0.8, 2.5],  # 段间停顿
    "before_submit_s": [1.5, 4.0],
    "min_interval_s": [240, 600],  # 同账号两题之间
    "max_per_session": 2,  # 一次会话最多几题
    "session_rest_s": [7200, 14400],  # 会话之后休息
    "daily_cap": 6,  # 每账号每天最多几题（北京时间自然日）
    "active_hours": ["09:30", "21:30"],  # 只在这段时间提问（北京时间）
    "dedupe_window_h": 72,  # 同账号多少小时内不重复问同一问题
    "max_attempts": 1,  # 每个计划单元一次只发一次；失败留给之后补采
    "regenerate_on_refusal": 1,  # 拒答后最多点几次“重新生成”
    "refusals_before_cooldown": 1,  # 连续几次（重新生成后仍）拒答就停批冷却
    "cooldown_after_refusal_s": 21600,
    "cooldown_after_captcha_s": 43200,
    "captchas_before_hold": 2,  # 7 天内第几次验证码进入保护停用
    "disabled_reason": "",  # 非空＝负责人停用该平台的自动提问
}
TZ_OFFSET_H = 8  # 北京时间


def scale() -> float:
    try:
        return float(os.environ.get("GEO_PACING_SCALE", "1"))
    except ValueError:
        return 1.0


@lru_cache(maxsize=1)
def _file_cfg() -> dict:
    p = Path(os.environ.get("GEO_SURFACES", _CFG))
    try:
        return (yaml.safe_load(p.read_text("utf-8")) or {}).get("pacing") or {}
    except FileNotFoundError:
        return {}


def config(key: str) -> dict:
    c = _file_cfg()
    return {**DEFAULTS, **(c.get("defaults") or {}), **(c.get(key) or {})}


def pick(v) -> float:
    """[lo, hi] 取随机值；单个数原样。已按 GEO_PACING_SCALE 缩放。"""
    if isinstance(v, (list, tuple)):
        v = random.uniform(float(v[0]), float(v[1]))
    return float(v) * scale()


def sleep(v) -> float:
    s = pick(v)
    if s > 0:
        time.sleep(s)
    return s


# —— 持久状态（按 profile）——
def _load() -> dict:
    try:
        return json.loads(_STATE.read_text("utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(d: dict) -> None:
    _STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(_STATE)


def state(profile: str) -> dict:
    with _LOCK:
        return dict(_load().get(profile) or {})


def _update(profile: str, **kw) -> dict:
    with _LOCK:
        d = _load()
        st = {**(d.get(profile) or {}), **kw}
        d[profile] = st
        _save(d)
        return st


def _now() -> float:
    return time.time()


def _local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts + TZ_OFFSET_H * 3600, UTC).replace(tzinfo=None)


def _day(ts: float) -> str:
    return _local(ts).strftime("%Y-%m-%d")


def _hm(v: str) -> int:
    h, m = str(v).split(":")
    return int(h) * 60 + int(m)


def _next_window_start(now: float, cfg: dict, next_day: bool = False) -> float:
    """下一个可提问时段的开始时间（再加 5–40 分钟随机，不在整点集中提问）。"""
    lo, _hi = cfg["active_hours"]
    loc = _local(now)
    day0 = now - ((loc.hour * 60 + loc.minute) * 60 + loc.second + loc.microsecond / 1e6)
    cand = day0 + _hm(lo) * 60  # 今天（北京时间）窗口开始
    if next_day or cand <= now:
        cand += 86400
    return cand + random.uniform(300, 2400) * (1 if scale() else 0)


def in_active_hours(now: float, cfg: dict) -> bool:
    lo, hi = cfg.get("active_hours") or ["00:00", "24:00"]
    loc = _local(now)
    m = loc.hour * 60 + loc.minute
    return _hm(lo) <= m < _hm(hi)


def gate(profile: str, key: str) -> dict:
    """能否现在提问。返回 {ok, wait_s, reason}；reason: disabled_by_owner | account_hold | cooldown |
    off_hours | daily_cap | session_rest | None。前两种不会自动恢复（wait_s=None）。"""
    cfg, st, now = config(key), state(profile), _now()
    if str(cfg.get("disabled_reason") or "").strip():
        return {
            "ok": False,
            "wait_s": None,
            "reason": "disabled_by_owner",
            "why": cfg["disabled_reason"],
        }
    if st.get("hold"):
        return {"ok": False, "wait_s": None, "reason": "account_hold", "why": st["hold"]}
    until = float(st.get("cooldown_until") or 0)
    if until > now:
        return {
            "ok": False,
            "wait_s": until - now,
            "reason": "cooldown",
            "why": st.get("cooldown_reason"),
        }
    if scale() and not in_active_hours(now, cfg):
        return {"ok": False, "wait_s": _next_window_start(now, cfg) - now, "reason": "off_hours"}
    if (
        scale()  # 测试模式（GEO_PACING_SCALE=0）不限当日额度，额度逻辑由专门的单测覆盖
        and st.get("day") == _day(now)
        and int(st.get("day_count") or 0) >= int(cfg["daily_cap"])
    ):
        return {
            "ok": False,
            "wait_s": _next_window_start(now, cfg, next_day=True) - now,
            "reason": "daily_cap",
        }
    rest_until = float(st.get("rest_until") or 0)
    if rest_until > now:
        return {"ok": False, "wait_s": rest_until - now, "reason": "session_rest"}
    if int(st.get("session_count") or 0) >= int(cfg["max_per_session"]):
        # 会话额度已满但还没定休息时间（如旧状态）：现在开始休息
        rest = pick(cfg["session_rest_s"])
        if rest > 0:
            _update(profile, rest_until=now + rest, session_count=0)
            return {"ok": False, "wait_s": rest, "reason": "session_rest"}
        _update(profile, session_count=0)
    return {"ok": True, "wait_s": 0.0, "reason": None}


def wait_interval(profile: str, key: str) -> float:
    """距上一题不足最小间隔就等够（短等待，在采样线程里睡）。"""
    cfg, st = config(key), state(profile)
    last = float(st.get("last_sent_at") or 0)
    need = pick(cfg["min_interval_s"]) - (_now() - last)
    if last and need > 0:
        time.sleep(need)
        return need
    return 0.0


def _norm_prompt(p: str) -> str:
    import re

    return re.sub(r"[\s，。？！、,.?!“”\"'：:；;（）()]", "", p or "").lower()


def recently_sent(profile: str, key: str, prompt: str) -> float | None:
    """同账号 dedupe_window_h 小时内问过同一（或几乎相同）问题：返回可再问的时间戳；没问过返回 None。"""
    from geo.queries.ranking import similarity

    cfg, st, now = config(key), state(profile), _now()
    win = float(cfg.get("dedupe_window_h") or 0) * 3600 * (1 if scale() else 0)
    if win <= 0:
        return None
    n = _norm_prompt(prompt)
    for ts, q in st.get("recent") or []:
        if now - ts < win and (q == n or similarity(q, n) >= 0.8):
            return ts + win
    return None


def record_sent(profile: str, key: str, prompt: str | None = None) -> None:
    cfg, st, now = config(key), state(profile), _now()
    n = int(st.get("session_count") or 0) + 1
    day = _day(now)
    kw: dict = {
        "last_sent_at": now,
        "session_count": n,
        "day": day,
        "day_count": (int(st.get("day_count") or 0) if st.get("day") == day else 0) + 1,
    }
    if prompt:
        win = float(cfg.get("dedupe_window_h") or 0) * 3600
        recent = [x for x in st.get("recent") or [] if now - x[0] < max(win, 3600)]
        kw["recent"] = (recent + [[now, _norm_prompt(prompt)]])[-200:]
    if n >= int(cfg["max_per_session"]):
        kw.update(rest_until=now + pick(cfg["session_rest_s"]), session_count=0)
    _update(profile, **kw)


def record_outcome(profile: str, key: str, refused: bool, captcha: bool = False) -> dict | None:
    """记录一题结果；需要冷却时写入冷却并返回 {reason, until}。"""
    cfg, st, now = config(key), state(profile), _now()
    if captcha:
        caps = [t for t in st.get("captchas") or [] if now - t < 7 * 86400] + [now]
        until = now + pick(cfg["cooldown_after_captcha_s"])
        _update(
            profile,
            cooldown_until=until,
            cooldown_reason="captcha",
            refusal_streak=0,
            captchas=caps,  # 会话题数不清零（回归场景 M）：出验证码那题已计入，解除冷却后不会当成新会话连发
        )
        if len(caps) >= int(cfg.get("captchas_before_hold") or 2):
            hold(profile, f"7 天内第 {len(caps)} 次出现验证码：账号可能已被平台重点监控")
            return {"reason": "account_hold", "until": None}
        return {"reason": "captcha", "until": until}
    streak = int(st.get("refusal_streak") or 0) + 1 if refused else 0
    if refused and streak >= int(cfg["refusals_before_cooldown"]):
        until = now + pick(cfg["cooldown_after_refusal_s"])
        _update(
            profile,
            cooldown_until=until,
            cooldown_reason="platform_refusal",
            refusal_streak=0,
        )
        return {"reason": "platform_refusal", "until": until}
    _update(profile, refusal_streak=streak)
    return None


def hold(profile: str, why: str) -> None:
    """账号保护停用：所有自动提问停止，不会到点自动恢复（封禁/禁言提示、反复验证码）。"""
    _update(profile, hold=why, hold_at=_now(), session_count=0)


def release_hold(profile: str, note: str) -> None:
    """负责人确认账号已恢复正常（例如申诉解除、真人在窗口里正常使用一段时间）后解除；留痕。"""
    st = state(profile)
    hist = (st.get("hold_history") or []) + [
        {"why": st.get("hold"), "at": st.get("hold_at"), "released_at": _now(), "note": note}
    ]
    _update(profile, hold=None, hold_at=None, hold_history=hist[-20:], captchas=[])


def clear_cooldown(profile: str) -> None:
    """真人处理完验证后手动解除冷却（工作台按钮）。不重置题间间隔。"""
    _update(profile, cooldown_until=0, cooldown_reason=None, refusal_streak=0)


def describe(profile: str, key: str) -> dict:
    st, now = state(profile), _now()

    def iso(t):
        return datetime.fromtimestamp(t, UTC).isoformat() if t and t > now else None

    g = gate(profile, key)
    cfg = config(key)
    return {
        "profile": profile,
        "config": cfg,
        "blocked": None if g["ok"] else g["reason"],
        "blocked_why": g.get("why"),
        "next_ok_at": datetime.fromtimestamp(now + g["wait_s"], UTC).isoformat()
        if not g["ok"] and g.get("wait_s")
        else None,
        "hold": st.get("hold"),
        "today_count": int(st.get("day_count") or 0) if st.get("day") == _day(now) else 0,
        "cooldown_until": iso(float(st.get("cooldown_until") or 0)),
        "cooldown_reason": st.get("cooldown_reason")
        if iso(float(st.get("cooldown_until") or 0))
        else None,
        "rest_until": iso(float(st.get("rest_until") or 0)),
        "session_count": int(st.get("session_count") or 0),
        "last_sent_at": datetime.fromtimestamp(st["last_sent_at"], UTC).isoformat()
        if st.get("last_sent_at")
        else None,
    }


def human_type(page, text: str, key: str) -> None:
    """分段输入：每段若干字逐字延迟，段间停顿（不在 1–2 秒内整段贴入回车）。"""
    cfg = config(key)
    i = 0
    while i < len(text):
        lo, hi = cfg["typing_chunk_chars"]
        n = random.randint(int(lo), int(hi)) if scale() else len(text)
        chunk = text[i : i + n]
        delay = pick(cfg["typing_char_delay_ms"])
        page.keyboard.type(chunk, delay=delay)
        i += n
        if i < len(text):
            sleep(cfg["typing_pause_s"])


def script_send_guard(profile: str, prompt: str) -> str:
    """独立脚本（探查/冒烟/探针）发问题前必须调用：遵守与系统采样相同的账号保护。
    不允许时直接退出（SystemExit），允许时等够题间间隔并返回 surface key；发出后调用 record_sent。"""
    from geo.platforms import registry
    from geo.queries.customer import RISK

    try:
        key = registry.key_for_profile(profile)
    except registry.SurfaceNotReady:
        key = profile
    g = gate(profile, key)
    if not g["ok"]:
        raise SystemExit(
            f"账号保护：{profile} 现在不能提问（{g['reason']}{'：' + str(g.get('why')) if g.get('why') else ''}）。"
            "不要绕过；需要时等时段/额度恢复，或由负责人处理。"
        )
    if m := RISK.search(prompt):
        raise SystemExit(f"内容把关：问题含高风险说法“{m.group(0)}”，不发送。")
    if recently_sent(profile, key, prompt) is not None:
        raise SystemExit("账号保护：该账号近 3 天问过同一问题，不重复问。")
    wait_interval(profile, key)
    return key
