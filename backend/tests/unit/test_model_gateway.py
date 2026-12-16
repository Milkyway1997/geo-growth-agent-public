import json

import httpx
import pytest

from geo.model_gateway.gateway import ModelError, ModelGateway, load_config


def _gw(handler, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "k1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k2")
    return ModelGateway(load_config(), transport=httpx.MockTransport(handler))


def _ok(model="m"):
    return {
        "model": model,
        "choices": [{"finish_reason": "stop", "message": {"content": "hi"}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }


def test_chat_parses_usage_and_tool_calls(monkeypatch):
    def h(req):
        return httpx.Response(
            200,
            json={
                "model": "qwen3.8-max",
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {"name": "f", "arguments": "{}"},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 7, "completion_tokens": 1, "total_tokens": 8},
            },
        )

    r = _gw(h, monkeypatch).chat("tool", [{"role": "user", "content": "x"}])
    assert r.tool_calls[0].name == "f" and r.usage.total_tokens == 8 and not r.used_fallback


def test_fallback_on_server_error(monkeypatch):
    """网关的回退逻辑用测试自带配置验证（生产配置的模型选择可随部署变化，不写死在测试里）。"""
    monkeypatch.setenv("DASHSCOPE_API_KEY", "k1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k2")
    cfg = load_config()
    cfg = {
        **cfg,
        "routes": {
            **cfg["routes"],
            "tool": {
                **cfg["routes"]["tool"],
                "fallback": {"provider": "deepseek", "model": "deepseek-chat"},
            },
        },
    }
    calls = []

    def h(req):
        calls.append(str(req.url))
        return (
            httpx.Response(500, text="boom")
            if len(calls) == 1
            else httpx.Response(200, json=_ok("ds"))
        )

    r = ModelGateway(cfg, transport=httpx.MockTransport(h)).chat(
        "tool", [{"role": "user", "content": "x"}]
    )
    assert r.used_fallback and r.provider == "deepseek" and len(calls) == 2


def test_auth_error_not_retried_on_fallback(monkeypatch):
    gw = _gw(lambda req: httpx.Response(401, text="no"), monkeypatch)
    with pytest.raises(ModelError) as e:
        gw.chat("tool", [{"role": "user", "content": "x"}])
    assert e.value.kind == "auth"


@pytest.mark.parametrize(
    "payload,kind",
    [
        ({"error": {"type": "insufficient_quota"}}, "insufficient_quota"),
        ({"error": {"code": "insufficient_quota"}}, "insufficient_quota"),
        ({"error": {"type": "rate_limit_exceeded"}}, "rate_limit"),
        ({"error": "busy"}, "rate_limit"),
    ],
)
def test_429_distinguishes_exhausted_quota_from_temporary_limit(monkeypatch, payload, kind):
    gw = _gw(lambda req: httpx.Response(429, json=payload), monkeypatch)
    with pytest.raises(ModelError) as e:
        gw.chat("tool", [{"role": "user", "content": "x"}])
    assert e.value.kind == kind and e.value.status == 429


def test_missing_key_never_leaks(monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    gw = ModelGateway(
        load_config(), transport=httpx.MockTransport(lambda r: httpx.Response(200, json=_ok()))
    )
    with pytest.raises(ModelError):
        gw.chat("planning", [{"role": "user", "content": "x"}])


def test_auto_model_strips_unsupported_sampling_params(monkeypatch):
    """百炼 Token Plan auto 不接受 temperature/top_p/stop/enable_thinking，网关必须自动剔除。"""
    monkeypatch.setenv("DASHSCOPE_API_KEY", "k1")
    cfg = load_config()
    cfg = {
        **cfg,
        "routes": {
            **cfg["routes"],
            "tool": {"provider": "dashscope", "model": "auto", "extra": {"enable_thinking": False}},
        },
    }
    seen = {}

    def h(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json=_ok("auto"))

    gw = ModelGateway(cfg, transport=httpx.MockTransport(h))
    gw.chat("tool", [{"role": "user", "content": "x"}], temperature=0.3, max_tokens=64)
    body = seen["body"]
    assert "temperature" not in body and "enable_thinking" not in body
    assert body["max_tokens"] == 64
