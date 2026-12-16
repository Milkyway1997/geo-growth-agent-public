"""消费端注册：按浏览器 profile 选择技能。千问用专用技能，其余用配置驱动的通用技能。
verified=false 的平台默认拒绝运行（GEO_ALLOW_UNVERIFIED_SURFACES=1 仅用于调试，结果会带 -unverified 适配器标记）。"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml

from geo.platforms import api_answer
from geo.platforms.generic_web import skill as generic
from geo.platforms.qwen_web import skill as qwen
from geo.platforms.qwen_web.skill import Observation
from geo.runners.browser import BrowserSession

_CFG = Path(__file__).resolve().parents[3] / "config" / "surfaces.yaml"


class SurfaceNotReady(Exception):
    pass


@lru_cache(maxsize=1)
def specs() -> dict:
    return yaml.safe_load(Path(os.environ.get("GEO_SURFACES", _CFG)).read_text("utf-8"))["surfaces"]


def spec_for_key(key: str) -> dict | None:
    return specs().get(key)


def key_for_profile(profile: str) -> str:
    if profile == "qwen":
        return "qwen_web"
    for k, v in specs().items():
        if v["profile"] == profile:
            return k
    raise SurfaceNotReady(f"unknown_profile:{profile}")


def assert_ready(key: str) -> None:
    if key == "qwen_web":
        return
    sp = spec_for_key(key)
    if sp is None:
        raise SurfaceNotReady(f"unknown_surface:{key}")
    if api_answer.is_api_spec(sp) and (why := api_answer.missing_credential(sp)):
        raise SurfaceNotReady(f"{key}: {why}")
    if api_answer.is_api_spec(sp) and sp.get("text_only"):
        return
    if not sp.get("verified") and os.environ.get("GEO_ALLOW_UNVERIFIED_SURFACES") != "1":
        raise SurfaceNotReady(
            f"{key}: 适配器未经登录实测（verified=false）。请先探查并核对后再启用"
        )


def unavailable(keys: list[str] | None) -> list[dict]:
    """哪些平台现在不能用（缺 Key、未核对、停用）及原因；周期计划创建/列表/到点时用来如实提示，不“假启用”。"""
    out = []
    for k in keys or []:
        try:
            assert_ready(k)
        except SurfaceNotReady as e:
            out.append({"surface": k, "reason": str(e)})
    return out


def adapter_version(key: str) -> str:
    if key == "qwen_web":
        return qwen.ADAPTER_VERSION
    sp = specs()[key]
    if sp.get("kind") == "manual":
        return "manual-0.1"
    return (
        api_answer.adapter_version(sp)
        if api_answer.is_api_spec(sp)
        else generic.adapter_version(key, sp)
    )


def is_manual_key(key: str) -> bool:
    return (spec_for_key(key) or {}).get("kind") == "manual"


def automated_keys() -> list[str]:
    """可由系统自动采样的平台（不含真人提问回收）。"""
    return ["qwen_web"] + [k for k, v in specs().items() if v.get("kind") != "manual"]


def track_of(key: str) -> str:
    sp = spec_for_key(key)
    return (sp or {}).get("track") or "consumer"


def is_manual_profile(profile: str) -> bool:
    try:
        return is_manual_key(key_for_profile(profile))
    except SurfaceNotReady:
        return False


def is_api_profile(profile: str) -> bool:
    try:
        return api_answer.is_api_spec(spec_for_key(key_for_profile(profile)))
    except SurfaceNotReady:
        return False


def observe(sess: BrowserSession, prompt: str) -> Observation:
    key = key_for_profile(sess.profile)
    assert_ready(key)
    if key == "qwen_web":
        return qwen.observe_answer(sess, prompt)
    sp = specs()[key]
    if sp.get("kind") == "manual":
        raise SurfaceNotReady(f"{key}: 真人提问平台不能自动采样")
    if api_answer.is_api_spec(sp):
        return api_answer.observe(prompt, key, sp)
    return generic.observe_answer(sess, prompt, key, sp)
