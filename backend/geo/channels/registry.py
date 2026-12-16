"""渠道登记表：域名 → 渠道，对象类型 → 渠道重要性（先验，estimated）。"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path

import yaml

_DEFAULT = Path(__file__).resolve().parents[3] / "config" / "channels.yaml"

LOCAL_HINTS = (
    "录音棚",
    "咖啡",
    "餐",
    "店",
    "馆",
    "工作室",
    "酒吧",
    "民宿",
    "酒店",
    "美容",
    "健身",
    "教育",
    "培训",
    "诊所",
    "琴行",
)
B2B_HINTS = ("有限公司", "工程", "电气", "安装", "科技", "集团", "制造", "设备", "软件", "咨询")


@lru_cache(maxsize=1)
def load() -> dict:
    p = Path(os.environ.get("GEO_CHANNELS", _DEFAULT))
    return yaml.safe_load(p.read_text("utf-8"))


def channel_of(domain: str) -> str | None:
    d = (domain or "").lower().removeprefix("www.")
    best, best_len = None, 0
    for key, c in load()["channels"].items():
        for dom in c["domains"]:
            if (d == dom or d.endswith("." + dom)) and len(dom) > best_len:
                best, best_len = key, len(dom)
    return best


def business_type(sub) -> tuple[str, str]:
    """返回 (类型, 来源)。优先用 subject.profile.business_type（人工设定）；否则按名称猜测并标注 guessed。"""
    bt = (sub.profile or {}).get("business_type")
    if bt in load()["business_types"]:
        return bt, "set"
    name = sub.name or ""
    if any(k in name for k in B2B_HINTS) and not any(k in name for k in ("录音棚", "咖啡", "餐")):
        return "b2b_service", "guessed"
    if any(k in name for k in LOCAL_HINTS):
        return "local_consumer", "guessed"
    return "local_consumer", "guessed"


def weight(channel_key: str, btype: str) -> float:
    return float(load()["channels"][channel_key]["weight"].get(btype, 0.0))


def norm(s: str | None) -> str:
    return re.sub(r"[\s\W_]+", "", s or "").lower()
