"""Offline Chat Completions contracts. No vendor accounts or model calls."""

import json

import httpx
import pytest

from geo.model_gateway import usage
from geo.model_gateway.gateway import ModelError, ModelGateway
from geo.platforms import api_answer, registry


@pytest.fixture
def receipts(monkeypatch):
    rows = []
    monkeypatch.setattr(usage, "check_budget", lambda: None)
    monkeypatch.setattr(usage, "record", lambda _, res: rows.append(res))
    return rows


def gateway(monkeypatch, provider, seen, payload, status=200):
    if provider != "deepseek":
        monkeypatch.setenv("GEO_RUNTIME_PROVIDER", provider)
    monkeypatch.setenv(provider.upper() + "_MODEL", "fixture")
    monkeypatch.setenv(provider.upper() + "_API_KEY", "stub")

    def request(req):
        seen.append(json.loads(req.content))
        return httpx.Response(status, json=payload)

    return ModelGateway(transport=httpx.MockTransport(request))


def reply(**fields):
    return {
        "choices": [{"message": {"content": "example", **fields}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }


@pytest.mark.parametrize(
    "provider,token_key",
    [
        ("openai", "max_completion_tokens"),
        ("xai", "max_completion_tokens"),
        ("gemini", "max_tokens"),
        ("anthropic", "max_tokens"),
    ],
)
def test_generation_contract(monkeypatch, receipts, provider, token_key):
    seen = []
    gw = gateway(monkeypatch, provider, seen, reply())
    schema = {
        "type": "json_schema",
        "json_schema": {
            "name": "example",
            "strict": True,
            "schema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    }
    gw.chat("writing", [], response_format=schema, temperature=0.3, max_tokens=123)
    assert seen == [{"messages": [], "model": "fixture", token_key: 123, "response_format": schema}]
    assert receipts[0].usage.total_tokens == 15


def test_claude_rejects_unsupported_schema_instead_of_dropping_it(monkeypatch, receipts):
    seen = []
    gw = gateway(monkeypatch, "anthropic", seen, reply())
    with pytest.raises(ModelError, match="config"):
        gw.chat("writing", [], response_format={"type": "json_schema", "json_schema": {}})
    assert not seen and not receipts


@pytest.mark.parametrize(
    "provider,status,error",
    [
        ("openai", 429, {"type": "rate_limit_error", "code": "credit_balance_exhausted"}),
        ("openai", 429, {"code": "project_spend_limit_exceeded"}),
        ("anthropic", 429, {"details": {"error_code": "enforced_spend_limit_reached"}}),
        ("gemini", 402, {"status": "FAILED_PRECONDITION"}),
    ],
)
def test_exhausted_quota_does_not_trigger_billable_fallback(
    monkeypatch, receipts, provider, status, error
):
    seen = []
    gw = gateway(monkeypatch, provider, seen, {"error": error}, status=status)
    gw.cfg["routes"]["writing"]["fallback"] = {"provider": provider, "model": "other"}
    with pytest.raises(ModelError) as exc:
        gw.chat("writing", [])
    assert exc.value.kind == "insufficient_quota" and exc.value.status == status
    assert len(seen) == 1 and not receipts


def test_refusal_never_runs_a_tool_or_exposes_the_payload(monkeypatch, receipts):
    payload = reply(refusal="private", tool_calls=[{"unexpected": "private"}])
    gw = gateway(monkeypatch, "openai", [], payload)
    with pytest.raises(ModelError) as exc:
        gw.chat("tool", [])
    assert exc.value.kind == "refusal" and "private" not in str(exc.value)
    assert len(receipts) == 1 and not receipts[0].tool_calls and not receipts[0].content


def test_grok_usage_keeps_provider_total_and_reasoning_when_reconstructable(monkeypatch, receipts):
    data = reply()
    data["usage"]["completion_tokens_details"] = {"reasoning_tokens": 50}
    gw = gateway(monkeypatch, "xai", [], data)
    assert gw.chat("writing", []).usage.total_tokens == 65
    data["usage"]["total_tokens"] = 72
    assert gw.chat("writing", []).usage.total_tokens == 72
    # OpenAI completion tokens already include reasoning tokens.
    data["usage"]["total_tokens"] = 15
    gw = gateway(monkeypatch, "openai", [], data)
    assert gw.chat("writing", []).usage.total_tokens == 15


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "invalid",
        {"url": "file://example.org/test"},
        {"url": "https://[bad"},
        {"url": "https://name@example.org/"},
    ],
)
def test_incomplete_source_metadata_is_unknown(monkeypatch, receipts, bad):
    malformed = {"type": "url_citation", "url_citation": bad}
    good = {"type": "url_citation", "url_citation": {"url": "https://example.org/page"}}
    data = reply(annotations=[good, malformed])
    data["usage"]["server_tool_use"] = {"tool_search": 1}
    gw = gateway(monkeypatch, "deepseek", [], data)
    ob = api_answer.observe("Question", "deepseek_api", registry.spec_for_key("deepseek_api"), gw)
    assert ob.acquisition_status == "complete" and ob.citations_complete is None
    assert [c["url"] for c in ob.citations] == ["https://example.org/page"]


def test_search_alone_does_not_prove_citation_coverage(monkeypatch, receipts):
    data = reply()
    data["usage"]["server_tool_use"] = {"tool_search": 1}
    gw = gateway(monkeypatch, "deepseek", [], data)
    ob = api_answer.observe("Question", "deepseek_api", registry.spec_for_key("deepseek_api"), gw)
    assert ob.acquisition_status == "complete" and ob.citations_complete is None


def test_measurement_cannot_fall_back_to_another_model(monkeypatch, receipts):
    seen = []
    gw = gateway(monkeypatch, "openai", seen, {}, 503)
    gw.cfg["routes"]["answer_api_openai"]["fallback"] = {"provider": "openai", "model": "other"}
    with pytest.raises(ModelError, match="http"):
        gw.chat("answer_api_openai", [])
    assert len(seen) == 1 and not receipts


def test_malformed_answer_still_records_returned_usage(monkeypatch, receipts):
    payload = {"choices": [], "usage": {"total_tokens": 17}}
    gw = gateway(monkeypatch, "openai", [], payload)
    with pytest.raises(ModelError, match="invalid_response"):
        gw.chat("answer_api_openai", [])
    assert len(receipts) == 1 and receipts[0].usage.total_tokens == 17


@pytest.mark.parametrize(
    "model",
    ["gpt-5-search-api", "gpt-4o-search-preview-2025-03-11", "gpt-4o-mini-search-preview"],
)
def test_search_model_not_ready_as_offline_surface(monkeypatch, receipts, model):
    seen = []
    gw = gateway(monkeypatch, "openai", seen, reply())
    monkeypatch.setenv("OPENAI_MODEL", model)
    gw.cfg["routes"]["answer_api_openai"]["model"] = model
    with pytest.raises(registry.SurfaceNotReady, match="联网"):
        registry.assert_ready("openai_api")
    with pytest.raises(ModelError, match="config"):
        gw.chat("answer_api_openai", [])
    assert not seen and not receipts


@pytest.mark.parametrize("signal", ["resolved_model", "annotation", "search_count"])
def test_unexpected_search_signal_is_not_an_offline_answer(monkeypatch, receipts, signal):
    data = reply()
    if signal == "resolved_model":
        data["model"] = "gpt-5-search-api"
    elif signal == "annotation":
        data["choices"][0]["message"]["annotations"] = [
            {"type": "url_citation", "url_citation": {"url": "https://example.org/page"}}
        ]
    else:
        data["usage"]["server_tool_use"] = {"web_search_requests": 1}
    gw = gateway(monkeypatch, "openai", [], data)
    ob = api_answer.observe("Question", "openai_api", registry.spec_for_key("openai_api"), gw)
    assert ob.acquisition_status == "failed" and ob.error == "api_error:config"
    assert ob.observed_config["network_search"] == "unexpected" and not ob.answer_text
    assert len(receipts) == 1 and ob.citations_complete is None


def test_unlinked_text_url_does_not_prove_search(monkeypatch, receipts):
    data = reply(content="I can suggest visiting https://example.org for details.")
    gw = gateway(monkeypatch, "openai", [], data)
    ob = api_answer.observe("Question", "openai_api", registry.spec_for_key("openai_api"), gw)
    assert ob.acquisition_status == "complete" and ob.citations_complete is None
    assert ob.observed_config["network_search"] == "disabled"


def test_text_only_surface_never_sends_search_tool(monkeypatch, receipts):
    seen = []
    gw = gateway(monkeypatch, "openai", seen, reply())
    spec = {**registry.spec_for_key("openai_api"), "tools": [{"type": "web_search"}]}
    ob = api_answer.observe("Question", "openai_api", spec, gw)
    assert ob.acquisition_status == "failed" and ob.error == "api_error:config"
    assert not seen and not receipts
