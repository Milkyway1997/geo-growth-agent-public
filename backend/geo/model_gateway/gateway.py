"""ModelGateway：OpenAI 兼容协议适配 + 用途路由 + 用量 + 统一错误。

凭据只在此处从环境变量解析，不进入返回值、日志或模型上下文。
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import httpx
import yaml
from pydantic import BaseModel, Field

from geo.model_gateway import usage

CONFIG_PATH = Path(__file__).resolve().parents[3] / "config" / "models.yaml"


def always_searches(provider: str, model: str) -> bool:
    """OpenAI 的专用 Chat 搜索模型即使不传 tools 也会检索。"""
    return provider == "openai" and model.lower().split("/")[-1].startswith(
        ("gpt-5-search-api", "gpt-4o-search-preview", "gpt-4o-mini-search-preview")
    )


class ModelError(Exception):
    def __init__(self, kind: str, message: str, status: int | None = None):
        super().__init__(f"{kind}: {message}")
        self.kind, self.status = kind, status


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


def _usage(raw: Any, provider: str) -> Usage:
    """无可信总量时交由账本标记未知。Grok 的推理量独立于 completion_tokens。"""
    if not isinstance(raw, dict):
        return Usage()
    prompt = raw.get("prompt_tokens")
    completion = raw.get("completion_tokens")
    total = raw.get("total_tokens")
    details = raw.get("completion_tokens_details")
    reasoning = (
        details.get("reasoning_tokens") if provider == "xai" and isinstance(details, dict) else None
    )
    if any(
        v is not None and (type(v) is not int or v < 0)
        for v in (prompt, completion, total, reasoning)
    ):
        return Usage()
    known = (prompt or 0) + (completion or 0) + (reasoning or 0)
    if total is None and prompt is not None and completion is not None:
        total = known
    if not total or total < known or total > 2**31 - 1:  # PostgreSQL INTEGER
        return Usage()
    return Usage(prompt_tokens=prompt or 0, completion_tokens=completion or 0, total_tokens=total)


_QUOTA_ERRORS = {
    "insufficient_quota",
    "credit_balance_exhausted",
    "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "api_key_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
    "enforced_spend_limit_reached",
}


def _quota_exhausted(status: int, payload: object) -> bool:
    if status == 402:
        return True
    if status != 429:
        return False
    err = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(err, dict):
        return False
    details = err.get("details")
    codes = [err.get("code"), err.get("type")]
    if isinstance(details, dict):
        codes.append(details.get("error_code"))
    return any(isinstance(code, str) and code in _QUOTA_ERRORS for code in codes)


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: str  # 原始 JSON 字符串，由工具层校验


class ChatResult(BaseModel):
    purpose: str
    provider: str
    model: str  # 实际返回的模型名
    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    finish_reason: str | None = None
    usage: Usage = Field(default_factory=Usage)
    latency_ms: int = 0
    used_fallback: bool = False
    provider_refusal: bool = False
    annotations: list[dict] = Field(default_factory=list)  # 联网工具的正文引用（url_citation）
    server_tool_use: dict = Field(
        default_factory=dict
    )  # 服务端工具调用次数（如 DeepSeek tool_search）


def load_config(path: Path | None = None) -> dict[str, Any]:
    cfg = yaml.safe_load((path or CONFIG_PATH).read_text(encoding="utf-8"))
    if path is not None:
        return cfg
    runtime = os.environ.get("GEO_RUNTIME_PROVIDER", "dashscope").strip()
    if runtime not in cfg["providers"] or runtime == "deepseek":
        raise ModelError("config", "Unknown runtime provider")
    for purpose, route in cfg["routes"].items():
        if not purpose.startswith("answer_api_") and runtime != "dashscope":
            route["provider"] = runtime
            route.pop("extra", None)
        provider = cfg["providers"][route["provider"]]
        if var := provider.get("model_env"):
            route["model"] = os.getenv(var, "").strip()
    return cfg


class ModelGateway:
    def __init__(
        self, config: dict[str, Any] | None = None, transport: httpx.BaseTransport | None = None
    ):
        self.cfg = config or load_config()
        self._client = httpx.Client(timeout=120, transport=transport)

    def _provider(self, name: str) -> tuple[str, str]:
        p = self.cfg["providers"][name]
        base = os.environ.get(p["base_url_env"]) or p["base_url_default"]
        key = os.environ.get(p["api_key_env"])
        if not key:
            raise ModelError("auth", f"未配置 {p['api_key_env']}")
        return base.rstrip("/"), key

    def list_models(self, provider: str) -> list[str]:
        base, key = self._provider(provider)
        r = self._client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"})
        if r.status_code != 200:
            raise ModelError("http", f"/models 返回 {r.status_code}", r.status_code)
        return [m["id"] for m in r.json().get("data", [])]

    def _call(
        self,
        purpose: str,
        provider: str,
        model: str,
        messages,
        tools,
        response_format,
        max_tokens,
        temperature,
        extra: dict | None = None,
        timeout: float | None = None,
    ) -> ChatResult:
        base, key = self._provider(provider)
        if not model:
            raise ModelError("config", f"Set {self.cfg['providers'][provider].get('model_env')}")
        if always_searches(provider, model):
            raise ModelError("config", "此模型会自动联网，请改用普通对话模型")
        body: dict[str, Any] = {"model": model, "messages": messages, **(extra or {})}
        if tools:
            body["tools"] = tools
        if provider == "anthropic" and response_format:
            # 兼容层只接受严格 JSON Schema。历史 json_object 任务保留提示词与本地校验。
            if response_format.get("type") in ("json_object", "text"):
                response_format = None
            elif not (
                response_format.get("type") == "json_schema"
                and isinstance(response_format.get("json_schema"), dict)
                and response_format["json_schema"].get("strict") is True
            ):
                raise ModelError("config", "Claude requires strict JSON Schema")
        if response_format:
            body["response_format"] = response_format
        if provider == "anthropic":
            body["max_tokens"] = max_tokens or 4096
        elif max_tokens:
            token_key = "max_completion_tokens" if provider in ("openai", "xai") else "max_tokens"
            body[token_key] = max_tokens
        if temperature is not None and provider not in ("openai", "anthropic", "xai", "gemini"):
            body["temperature"] = temperature
        if model == "auto":
            # 百炼 Token Plan 的 auto：不支持 temperature/top_p/stop/enable_thinking（传了直接 400），
            # 但支持 max_tokens/tools/response_format。模型选择交给供应商，采样参数在这里剔除。
            for unsupported in ("temperature", "top_p", "stop", "enable_thinking"):
                body.pop(unsupported, None)
        t0 = time.monotonic()
        try:
            r = self._client.post(
                f"{base}/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {key}"},
                timeout=timeout or httpx.USE_CLIENT_DEFAULT,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
            raise ModelError("network", type(e).__name__) from None
        except httpx.HTTPError:
            # 请求可能已被执行，不能在没有可信回执时触发 fallback。
            raise usage.BudgetExceeded("模型请求结果未知，请先核对供应商账单") from None
        try:
            payload = r.json()
        except (ValueError, RecursionError):
            payload = None
        raw_usage = payload.get("usage") if isinstance(payload, dict) else None
        if r.status_code != 200 and not raw_usage:
            if r.status_code in (408, 504):
                raise usage.BudgetExceeded("模型请求超时，请先核对供应商账单")
            # 同为 429，供应商明确报告配额耗尽时，短时间退避重试无法恢复。
            if _quota_exhausted(r.status_code, payload):
                raise ModelError(
                    "insufficient_quota", "模型服务额度或计费受限，请核对后继续", r.status_code
                )
            kind = (
                "rate_limit"
                if r.status_code == 429
                else "auth"
                if r.status_code in (401, 403)
                else "http"
            )
            raise ModelError(kind, f"Provider returned HTTP {r.status_code}", r.status_code)
        if r.status_code == 200:
            try:
                return self._parse(payload, purpose, provider, model, t0)
            except (ValueError, KeyError, TypeError, AttributeError, IndexError):
                pass
        # 错误响应附带用量仍需入账。成功但无可解析回执时记未知，不允许切到备用模型。
        receipt = ChatResult(
            purpose=purpose,
            provider=provider,
            model=model,
            usage=_usage(raw_usage, provider),
            latency_ms=int((time.monotonic() - t0) * 1000),
        )
        try:
            usage.record(purpose, receipt)
        except usage.MissingUsage:
            pass  # 未知用量已落账并阻断后续请求，当前保留调用方可识别的响应格式错误。
        raise ModelError("invalid_response", "Invalid chat completion", r.status_code)

    @staticmethod
    def _parse(d, purpose, provider, model, t0):
        ch = d["choices"][0]
        msg = ch["message"]
        raw_usage = d.get("usage")
        refusal = bool(msg.get("refusal")) or ch.get("finish_reason") in (
            "refusal",
            "content_filter",
        )
        if refusal:
            msg = {}  # 明确拒答优先，丢弃伴随的正文、工具及来源，保留用量
        annotations = msg.get("annotations")
        server_tools = raw_usage.get("server_tool_use") if isinstance(raw_usage, dict) else None
        return ChatResult(
            purpose=purpose,
            provider=provider,
            model=d.get("model", model),
            content=msg.get("content"),
            tool_calls=[
                ToolCall(
                    id=c["id"], name=c["function"]["name"], arguments=c["function"]["arguments"]
                )
                for c in msg.get("tool_calls") or []
            ],
            finish_reason=ch.get("finish_reason"),
            usage=_usage(raw_usage, provider),
            provider_refusal=refusal,
            latency_ms=int((time.monotonic() - t0) * 1000),
            annotations=[a if isinstance(a, dict) else {} for a in annotations]
            if isinstance(annotations, list)
            else [],
            server_tool_use=server_tools if isinstance(server_tools, dict) else {},
        )

    def chat(self, purpose: str, messages: list[dict], **kw) -> ChatResult:
        """所有计费调用的唯一入口。每次尝试（含回退）独立检查预算与登记供应商。"""
        primary = self.cfg["routes"][purpose]

        def attempt(fallback: dict | None = None) -> ChatResult:
            route = fallback or primary
            with usage.billable(
                purpose,
                route["provider"],
                route["model"],
                rejected=ModelError,
                used_fallback=fallback is not None,
            ):
                result = self._chat(purpose, messages, fallback=fallback, **kw)
                result.used_fallback = fallback is not None
                usage.record(purpose, result)
                return result

        try:
            res = attempt()
        except ModelError as e:
            fb = primary.get("fallback")
            # 监测回答绑定唯一被测模型，回退会污染该模型的分母。
            if (
                not fb
                or purpose.startswith("answer_api_")
                or e.kind in ("auth", "config", "insufficient_quota", "invalid_response")
            ):
                raise
            res = attempt(fb)
        if res.provider_refusal and not purpose.startswith("answer_api_"):
            raise ModelError("refusal", "模型拒答，未执行工具或采纳内容")
        return res

    def _chat(
        self,
        purpose: str,
        messages: list[dict],
        *,
        fallback: dict | None = None,
        tools: list[dict] | None = None,
        response_format: dict | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> ChatResult:
        primary = self.cfg["routes"][purpose]
        route = fallback or primary
        # 路由可给默认 max_tokens：auto 等思考型路由需要给思考+正文留足余量（否则 finish=length、content 为空）
        max_tokens = max_tokens if max_tokens is not None else primary.get("max_tokens")
        return self._call(
            purpose,
            route["provider"],
            route["model"],
            messages,
            tools,
            response_format,
            max_tokens,
            temperature,
            None if fallback else primary.get("extra"),
            None if fallback else primary.get("timeout"),
        )
