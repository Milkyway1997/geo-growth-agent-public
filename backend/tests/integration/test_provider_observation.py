"""Model response → acquisition, denominator and budget. All HTTP is synthetic."""

import httpx
import pytest
from sqlalchemy import select, text

from geo.metrics.core import non_brand_mention_rate
from geo.model_gateway import usage
from geo.model_gateway.gateway import ModelGateway
from geo.observations import executor
from geo.observations.service import start_run
from geo.platforms import api_answer, pacing
from geo.queries.service import build_recommendation
from geo.storage.db import engine, session_scope
from geo.storage.models import ModelUsage, PlannedSample, SampleAttempt
from geo.subjects.service import get_or_create_subject

from .test_executor import JudgeGW


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    def reset():
        with engine().begin() as c:
            c.execute(text("TRUNCATE model_usage, subject, surface CASCADE"))

    reset()
    monkeypatch.setenv("OPENAI_MODEL", "fixture")
    monkeypatch.setenv("OPENAI_API_KEY", "stub")
    monkeypatch.setattr(pacing, "_STATE", tmp_path / "pacing.json")
    yield
    reset()


def gateway(monkeypatch, calls, payload, status=200):
    def request(req):
        calls.append(req.url.host)
        return httpx.Response(status, json=payload)

    gw = ModelGateway(transport=httpx.MockTransport(request))
    monkeypatch.setattr(api_answer, "_gateway", lambda: gw)
    return gw


def monitor(s, count):
    sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://example.org", "北京")
    build_recommendation(s, sub, JudgeGW())
    run = start_run(s, sub, count, 1, "scheduled", ["openai_api"])
    s.commit()
    stats = executor.run_samples(s, run, api_answer.ApiSession("api_openai"), JudgeGW(), sub)
    return run, stats


@pytest.mark.parametrize("content", [None, "Example Studio"])
def test_explicit_refusal_is_unknown_without_retry_or_judge(monkeypatch, content):
    calls = []
    payload = {
        "choices": [
            {"message": {"content": content, "refusal": "filtered"}, "finish_reason": "stop"}
        ],
        "usage": {"total_tokens": 11},
    }
    gateway(monkeypatch, calls, payload)
    monkeypatch.setattr(executor, "_judge", lambda *args: pytest.fail("must not judge a refusal"))
    with session_scope() as s:
        run, stats = monitor(s, 1)
        assert len(calls) == 1 and stats["refused"] == 1
        attempt = s.scalars(select(SampleAttempt)).one()
        assert attempt.response_kind == "refusal" and not attempt.answer_text
        assert attempt.observed_config["provider_refusal"] is True
        metric = non_brand_mention_rate(executor.sample_records(s, run))
        assert metric.unknown_reasons == {"platform_refused": 1} and metric.known_n == 0
        assert usage.used_today(s) == {"tokens": 11, "calls": 1}


@pytest.mark.parametrize(
    "status,payload,reason",
    [
        (429, {"error": {"code": "credit_balance_exhausted"}}, "api_error:insufficient_quota"),
        (401, {}, "api_error:auth"),
        (429, {}, "rate_limited"),
    ],
)
def test_provider_blocker_stops_batch(monkeypatch, status, payload, reason):
    calls = []
    gateway(monkeypatch, calls, payload, status)
    with session_scope() as s:
        run, stats = monitor(s, 3)
        assert stats.get("needs_user") == reason and run.status == "needs_user"
        assert s.query(PlannedSample).filter_by(status="planned").count() == 2
        assert len(calls) == 1 and stats["attempts"] == 1


@pytest.mark.parametrize(
    "raw_usage",
    [
        None,
        {"prompt_tokens": 10},
        {"total_tokens": -1},
        {"total_tokens": True},
        {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 5},
    ],
)
def test_uncertain_billing_cannot_lower_cap_or_allow_next_call(monkeypatch, raw_usage):
    calls = []
    payload = {
        "choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}],
        "usage": raw_usage,
    }
    gw = gateway(monkeypatch, calls, payload)
    for _ in range(2):
        with pytest.raises(usage.BudgetExceeded, match="用量"):
            gw.chat("answer_api_openai", [])
    with session_scope() as s:
        row = s.scalars(select(ModelUsage)).one()
        assert len(calls) == 1 and row.context == "usage_unknown" and row.total_tokens == 0


def test_failed_receipt_write_stops_task_without_private_error(monkeypatch, caplog):
    from geo.model_gateway.gateway import ChatResult, Usage
    from geo.storage import db

    def offline():
        raise RuntimeError("private database error")

    monkeypatch.setattr(db, "session_scope", offline)
    result = ChatResult(
        purpose="tool", provider="openai", model="fixture", usage=Usage(total_tokens=3)
    )
    with pytest.raises(usage.BudgetExceeded, match="账本"):
        usage.record("tool", result)
    assert "private" not in caplog.text


@pytest.mark.parametrize("field", ["daily_tokens", "daily_cny"])
@pytest.mark.parametrize("value", [0, -1, True, "unlimited", ".nan"])
def test_invalid_or_zero_cap_is_not_unlimited(tmp_path, monkeypatch, field, value):
    path = tmp_path / "budget.yaml"
    path.write_text(f"{field}: {value}\n")
    monkeypatch.setattr(usage, "PATH", path)
    calls = []
    gw = gateway(monkeypatch, calls, {})
    with pytest.raises(usage.BudgetExceeded):
        gw.chat("answer_api_openai", [])
    assert not calls


def test_budget_summary_matches_unknown_and_blocks_retrieval_too(monkeypatch):
    gw = gateway(monkeypatch, [], {"choices": [{"message": {"content": "answer"}}]})
    with pytest.raises(usage.BudgetExceeded):
        gw.chat("answer_api_openai", [])
    with session_scope() as s:
        totals = usage.budget_snapshot(s, usage.limits())
        assert totals["unknown_calls"] == 1 and totals["block_reason"]
        with pytest.raises(usage.BudgetExceeded):
            usage.check_budget()


def test_usage_api_follows_cost_and_unknown_receipt_stop(monkeypatch):
    from fastapi.testclient import TestClient

    from geo.api.app import app

    client = TestClient(app)
    monkeypatch.setattr(
        usage, "limits", lambda: {"daily_cny": 0, "daily_tokens": 500, "daily_search_calls": 0}
    )
    snapshot = client.get("/api/usage").json()
    assert snapshot["blocked"] and snapshot["daily_search_calls"] == 0
    assert "费用" in snapshot["block_reason"]
    monkeypatch.setattr(usage, "limits", lambda: {"daily_tokens": 500})
    with pytest.raises(usage.BudgetExceeded):
        gateway(monkeypatch, [], {"choices": [{"message": {"content": "sample"}}]}).chat(
            "answer_api_openai", []
        )
    snapshot = client.get("/api/usage").json()
    assert snapshot["unknown_calls"] == 1 and snapshot["blocked"]
    assert "用量" in snapshot["block_reason"]
