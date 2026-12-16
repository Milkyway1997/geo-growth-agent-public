"""API 回答与人工采样分开统计。只有官方工具返回的可核对引用才能参与引文指标。
失败和无联网能力的样本保留未知，不能当成零引用。
"""

from __future__ import annotations

import os
from urllib.parse import urlparse

from geo.platforms.qwen_web.skill import Observation

API_ADAPTER = "api-answer-0.2"  # 明确拒答与缺失引用的判定已变，旧复测需重建基线


class ApiSession:
    """API 轨道没有浏览器：给执行器一个带 profile 的占位会话（按 profile 记节奏/额度，与网页账号互不影响）。"""

    def __init__(self, profile: str):
        self.profile = profile

    def close(self) -> None:  # 与 BrowserSession 接口一致
        return None


def is_api_spec(spec: dict | None) -> bool:
    return bool(spec) and spec.get("kind") == "api"


def adapter_version(spec: dict) -> str:
    from geo.model_gateway.gateway import load_config

    route = spec.get("route")
    model = load_config()["routes"].get(route, {}).get("model")
    return f"{API_ADAPTER}:{route}:{model}"


def missing_credential(spec: dict) -> str | None:
    """检查供应商密钥是否已配置（只看有没有，不读取、不输出值）。"""
    from geo.model_gateway.gateway import always_searches, load_config

    cfg = load_config()
    route = cfg["routes"].get(spec.get("route") or "")
    if not route:
        return f"models.yaml 没有路由 {spec.get('route')}"
    env = cfg["providers"][route["provider"]]["api_key_env"]
    if not os.getenv(env, "").strip():
        return f"未配置 {env}"
    if not route.get("model"):
        return "未配置 " + cfg["providers"][route["provider"]]["model_env"]
    if spec.get("text_only") and (
        spec.get("tools") or always_searches(route["provider"], route["model"])
    ):
        return "无联网轨道不接受搜索专用模型或工具"
    return None


def standard_config(spec: dict) -> dict:
    return {
        "track": "api_answer",
        "new_conversation": True,
        "network_search": "disabled"
        if spec.get("text_only")
        else "tool_auto",  # 官方联网工具，由模型决定是否搜索（DeepSeek 不能强制）
        "route": spec.get("route"),
        "region": "unknown",  # API 不支持传用户位置：本地问题以消费端抽检为准
        "personalization": "none",
        "citation_capability": "none" if spec.get("text_only") else "annotations",
        "comparison_fields": ["new_conversation", "adapter"],
        "adapter": adapter_version(spec),
    }


def _source(raw: object) -> tuple[str, str] | None:
    if not isinstance(raw, str) or any(ch.isspace() for ch in raw):
        return None
    try:
        parsed = urlparse(raw)
        if parsed.scheme not in ("http", "https") or parsed.username is not None:
            return None
        host = parsed.hostname
        if not host or parsed.port == 0:
            return None
        return parsed._replace(fragment="").geturl(), host
    except ValueError:  # 端口或地址格式不合法，不能当作已观察到的来源
        return None


def citations_from(annotations: list[dict]) -> list[dict]:
    """正文 url_citation → 引用列表（同一 URL 合并，按首次出现排序，记被引用的片段数）。"""
    out: dict[str, dict] = {}
    for a in annotations or []:
        c = a.get("url_citation") if a.get("type") == "url_citation" else None
        source = _source(c.get("url")) if isinstance(c, dict) else None
        if source is None:
            continue
        url, host = source
        if url in out:
            out[url]["spans"] += 1
            continue
        out[url] = {
            "rank": len(out) + 1,
            "title": c.get("title") if isinstance(c.get("title"), str) else "",
            "domain": host,
            "url": url,
            "kind": "displayed_citation",
            "spans": 1,
        }
    return list(out.values())


def _gateway():
    from geo.model_gateway.gateway import ModelGateway

    return ModelGateway()


def observe(prompt: str, key: str, spec: dict, gw=None) -> Observation:
    from geo.model_gateway.gateway import ModelError, always_searches

    gw = gw or _gateway()
    cfg = {"adapter": adapter_version(spec), "new_conversation": True, "surface": key}
    if spec.get("text_only") and spec.get("tools"):
        return Observation("failed", error="api_error:config", observed_config=cfg)
    try:
        res = gw.chat(
            spec["route"],
            [{"role": "user", "content": prompt}],
            tools=spec.get("tools") or None,
        )
    except ModelError as e:
        err = "rate_limited" if e.kind == "rate_limit" else f"api_error:{e.kind}"
        return Observation("failed", error=err, observed_config=cfg)
    count = (res.server_tool_use or {}).get("tool_search")
    searches = count if type(count) is int and count >= 0 else None
    cfg.update(
        {
            "model": res.model,
            "network_search": "disabled"
            if spec.get("text_only")
            else ("unknown" if searches is None else "used" if searches else "not_used"),
            "search_calls": searches,
            "finish_reason": res.finish_reason,
            "provider_refusal": res.provider_refusal,
        }
    )
    if spec.get("text_only") and (
        always_searches(res.provider, res.model)
        or any(a.get("type") == "url_citation" for a in res.annotations)
        or any(
            res.server_tool_use.get(k)
            for k in ("tool_search", "web_search_requests", "x_search_requests")
        )
    ):
        # 别名可能指向专用搜索模型。保留已记账的调用，拒绝混入纯文本样本。
        cfg["network_search"] = "unexpected"
        return Observation("failed", error="api_error:config", observed_config=cfg)
    text = (res.content or "").strip()
    if not text and not res.provider_refusal:
        return Observation("failed", error="empty_answer", observed_config=cfg)
    finished = res.provider_refusal or res.finish_reason == "stop"
    cites = [] if spec.get("text_only") else citations_from(res.annotations)
    # 调用过检索工具不代表收齐引用。保留可解析条目，但遗漏或损坏的来源不能计为未引用。
    complete_citations = (
        finished
        and bool(searches)
        and bool(cites)
        and sum(c["spans"] for c in cites) == len(res.annotations)
    )
    return Observation(
        "complete" if finished else "partial",
        answer_text=text,
        turn_finished=finished,
        text_complete=finished,
        citations_complete=True if complete_citations else None,
        citations=cites,
        observed_config=cfg,
        error=None if finished else f"finish_{res.finish_reason}",
        evidence=[
            {
                "kind": "api_usage",
                "prompt_tokens": res.usage.prompt_tokens,
                "completion_tokens": res.usage.completion_tokens,
                "total_tokens": res.usage.total_tokens,
                "server_tool_use": res.server_tool_use,
            }
        ],
    )
