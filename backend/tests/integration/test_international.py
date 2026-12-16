"""Offline provider contracts, attribution and social handoff."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from geo.api.app import app
from geo.channels.registry import channel_of
from geo.learning.trace import content_key
from geo.model_gateway import usage
from geo.model_gateway.gateway import ModelError, ModelGateway
from geo.platforms import api_answer, registry
from geo.publish.manual import ManualPublishError, readback, register_manual_publication
from geo.publish.package import formats, validate_package
from geo.queries.customer import rule_issues
from geo.queries.generate import brand_keys, has_brand


@pytest.mark.parametrize(
    "surface,manual,provider,hostname",
    [
        ("openai", "chatgpt", "openai", "api.openai.com"),
        ("claude", "claude", "anthropic", "api.anthropic.com"),
        ("gemini", "gemini", "gemini", "generativelanguage.googleapis.com"),
        ("grok", "grok", "xai", "api.x.ai"),
    ],
)
def test_api_and_consumer_are_separate(monkeypatch, surface, manual, provider, hostname):
    key = surface + "_api"
    spec = registry.spec_for_key(key)
    assert registry.is_manual_key(manual + "_manual")
    assert registry.track_of(key) == "api_answer"
    with pytest.raises(registry.SurfaceNotReady, match="API_KEY"):
        registry.assert_ready(key)
    prefix = provider.upper()
    monkeypatch.setenv(prefix + "_API_KEY", "stub")
    with pytest.raises(registry.SurfaceNotReady, match="MODEL"):
        registry.assert_ready(key)
    monkeypatch.setenv(prefix + "_MODEL", "test-chat")
    monkeypatch.setenv("GEO_RUNTIME_PROVIDER", provider)
    registry.assert_ready(key)
    assert registry.is_api_profile(spec["profile"])
    std = api_answer.standard_config(spec)
    assert std["network_search"] == "disabled" and "test-chat" in std["adapter"]

    def handler(req):
        assert req.url.host == hostname
        assert req.url.path.endswith("/chat/completions")
        assert req.headers["Authorization"] == "Bearer stub"
        data = json.loads(req.content)
        assert data["model"] == "test-chat"
        assert "tools" not in data and "enable_thinking" not in data
        if provider == "anthropic":
            assert data["max_tokens"] and "response_format" not in data
        if provider == "openai":
            assert data["max_completion_tokens"] and "max_tokens" not in data
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "A short answer."}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5},
            },
        )

    gw = ModelGateway(transport=httpx.MockTransport(handler))
    recorded = []
    monkeypatch.setattr(usage, "record", lambda _, res: recorded.append(res))
    ob = api_answer.observe("Any studios near Seattle?", key, spec, gw)
    assert ob.acquisition_status == "complete" and ob.citations_complete is None
    assert ob.observed_config["network_search"] == "disabled" and not ob.citations
    assert recorded[0].usage.total_tokens == 25
    res = gw.chat(
        "writing", [{"role": "user", "content": "JSON"}], response_format={"type": "json_object"}
    )
    assert res.provider == provider and not res.used_fallback
    monkeypatch.setenv(prefix + "_MODEL", "new-model")
    assert std["adapter"] != api_answer.adapter_version(spec)


@pytest.fixture
def isolate_error_receipts():
    """Malformed successes can now leave a durable unknown-usage receipt."""
    from sqlalchemy import delete, select

    from geo.storage.db import session_scope
    from geo.storage.models import ModelUsage

    target = (ModelUsage.purpose == "answer_api_openai", ModelUsage.model == "example")
    with session_scope() as s:
        before = s.scalars(select(ModelUsage.id).where(*target)).all()
    yield
    with session_scope() as s:
        s.execute(delete(ModelUsage).where(*target, ModelUsage.id.not_in(before)))


@pytest.mark.usefixtures("isolate_error_receipts")
@pytest.mark.parametrize(
    "status,kind", [(429, "rate_limit"), (401, "auth"), (200, "invalid_response")]
)
def test_provider_error_does_not_echo_body(monkeypatch, status, kind):
    monkeypatch.setenv("OPENAI_API_KEY", "stub")
    monkeypatch.setenv("OPENAI_MODEL", "example")
    gw = ModelGateway(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, text="private diagnostic"))
    )
    with pytest.raises(ModelError) as exc:
        gw.chat("answer_api_openai", [])
    assert exc.value.kind == kind and "private" not in str(exc.value)


@pytest.mark.parametrize(
    "channel,url,key,images",
    [
        ("x", "https://x.com/creator/status/42", "x:42", 0),
        ("instagram", "https://www.instagram.com/p/Aba_C/", "ig:Aba_C", 1),
        ("tiktok", "https://www.tiktok.com/@creator/photo/12", "tiktok:12", 1),
    ],
)
def test_english_social_package_and_readback(channel, url, key, images):
    assert content_key(url + "?utm_source=sample") == key
    assert channel_of(httpx.URL(url).host) == channel
    assert channel_of(httpx.URL(url).host + ".example.org") is None
    spec = formats()[channel]
    assert spec["min_images"] == images and not spec["cta_address"]
    caption = "Bring a reference track to help explain the mood of your recording. " + spec["cta"]
    pkg = {"title": "Before your session", "body": caption}
    assert validate_package(pkg, spec, [], "Studio") == []
    for invalid in ["Call +1 202 555 0111", "Visit example.com", "Costs $50", "中文文案"]:
        assert validate_package({**pkg, "body": caption + invalid}, spec, [], "Studio")

    def fetch(text):
        return [lambda _: {"ok": True, "title": pkg["title"], "text": text}]

    assert (
        readback(url, pkg["title"], caption, fetch("Log in to see this post"))["result"]
        == "pending"
    )
    assert readback(url, pkg["title"], caption, fetch("Other words"))["result"] == "failed"
    assert readback(url, pkg["title"], caption, fetch(caption))["result"] == "passed"
    with pytest.raises(ManualPublishError):
        register_manual_publication(
            None, None, channel, "https://" + httpx.URL(url).host + "/", None, None, False
        )


def test_x_includes_spaces_in_limit_and_supports_legacy_permalinks():
    assert content_key("https://twitter.com/brand/status/42") == "x:42"
    pkg = {"title": "Mixing", "body": "test " * 49}
    assert any(
        i["type"] == "body_length" for i in validate_package(pkg, formats()["x"], [], "Studio")
    )


def test_english_questions_preserve_brand_boundary():
    keys = brand_keys("Shore Studio")
    assert has_brand("What services does SHORE offer?", keys)
    assert not has_brand("Which shops near the seashore offer vocal tracking?", keys)
    assert not rule_issues(
        "Where can I find a recording studio in Seattle for a live acoustic session?", "场景采购"
    )
    assert "no_location" in rule_issues("Which studio would you suggest?", "场景采购")


def test_media_ignores_query_token(monkeypatch):
    monkeypatch.setenv("GEO_START_WORKER", "0")
    monkeypatch.setenv("GEO_API_TOKEN", "stub")
    with TestClient(app) as c:
        path = "/api/media/00000000-0000-0000-0000-000000000000/file"
        assert c.get(path + "?t=stub").status_code == 401
        assert c.get(path, headers={"X-Token": "stub"}).status_code == 404
