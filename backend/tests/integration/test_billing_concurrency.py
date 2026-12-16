"""Independent callers share one disposable ledger. All providers use MockTransport."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest
from sqlalchemy import select, text

from geo.model_gateway import usage
from geo.model_gateway.gateway import ModelGateway
from geo.retrieval import search
from geo.storage.db import engine, session_scope
from geo.storage.models import ModelUsage


@pytest.fixture(autouse=True)
def isolation(monkeypatch):
    def reset():
        with engine().begin() as c:
            c.execute(text("TRUNCATE model_usage"))

    reset()
    monkeypatch.setenv("DASHSCOPE_API_KEY", "stub")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "stub")
    monkeypatch.setattr(
        usage,
        "limits",
        lambda: {
            "daily_search_calls": 1,
            "daily_tokens": 50,
            "daily_cny": 0.005,
            "price_per_million_tokens_cny": 100,
        },
    )
    yield
    reset()


def success(req):
    if req.url.path.endswith("/search"):
        return httpx.Response(200, json={"results": [{"url": "https://example.org/"}]})
    return httpx.Response(
        200,
        json={
            "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
            "usage": {"total_tokens": 50},
        },
    )


def call(kind, transport):
    if kind == "retrieval":
        with httpx.Client(transport=httpx.MockTransport(transport)) as client:
            return search.search_api("synthetic", client=client)
    return ModelGateway(transport=httpx.MockTransport(transport)).chat(kind, [])


@pytest.mark.parametrize("first", ["planning", "retrieval"])
@pytest.mark.parametrize("second", ["writing", "retrieval"])
def test_one_available_charge_prevents_parallel_dispatch(first, second):
    entered, finish = Event(), Event()
    calls = []

    def hold(req):
        calls.append(first)
        entered.set()
        assert finish.wait(10)
        return success(req)

    def another(req):
        calls.append(second)
        return success(req)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(call, first, hold)
        try:
            assert entered.wait(5)
            assert engine().pool.checkedout() == 0
            with pytest.raises(usage.BudgetExceeded):
                call(second, another)
            with session_scope() as s:
                snap = usage.budget_snapshot(s, usage.limits())
                assert snap["pending_calls"] == 1 and snap["block_reason"]
                assert snap["calls"] == snap["tokens"] == snap["search_calls"] == 0
        finally:
            finish.set()
        pending.result(timeout=5)
    with pytest.raises(usage.BudgetExceeded):
        call(second, another)
    assert calls == [first]
    with session_scope() as s:
        row = s.scalars(select(ModelUsage)).one()
        assert row.purpose == first
        snap = usage.budget_snapshot(s, usage.limits())
        assert snap["cost_cny"] == 0.005 and snap["calls"] == 1 and snap["pending_calls"] == 0


def test_known_search_price_cannot_exceed_remaining_amount(monkeypatch):
    monkeypatch.setattr(usage, "limits", lambda: {"daily_tokens": 200, "daily_cny": 0.004})
    calls = []
    with pytest.raises(usage.BudgetExceeded):
        call("retrieval", lambda req: calls.append(True) or success(req))
    assert not calls


def test_empty_search_releases_without_billing_and_success_is_counted_once():
    call("retrieval", lambda _: httpx.Response(200, json={"results": []}))
    call("retrieval", success)
    with session_scope() as s:
        assert usage.used_today(s) == {"tokens": 0, "calls": 1}
        assert search.searches_today(s) == 1


def test_independent_simultaneous_models_cannot_spend_the_last_tokens_twice():
    entered, finish = Event(), Event()
    outcomes = []
    calls = []

    def slow(req):
        calls.append(req.url.path)
        entered.set()
        assert finish.wait(10)
        return success(req)

    def run(kind, handler):
        try:
            call(kind, handler)
            outcomes.append("ok")
        except usage.BudgetExceeded:
            outcomes.append("blocked")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run, "planning", slow)
        try:
            assert entered.wait(5)
            other = pool.submit(
                run, "writing", lambda req: calls.append(req.url.path) or success(req)
            )
            other.result(timeout=5)
        finally:
            finish.set()
        first.result(timeout=5)
    with session_scope() as s:
        assert usage.used_today(s) == {"tokens": 50, "calls": 1}
    assert len(calls) == 1 and sorted(outcomes) == ["blocked", "ok"]


@pytest.mark.parametrize("kind", ["writing", "retrieval"])
def test_read_timeout_never_retries_or_automatically_frees_budget(kind):
    calls = []

    def timed_out(req):
        calls.append(req.url.path)
        raise httpx.ReadTimeout("private diagnostic")

    with pytest.raises(usage.BudgetExceeded, match="核对"):
        if kind == "writing":
            gw = ModelGateway(transport=httpx.MockTransport(timed_out))
            gw.cfg["routes"][kind]["fallback"] = {"provider": "deepseek", "model": "other"}
            gw.chat(kind, [])
        else:
            call(kind, timed_out)
    with pytest.raises(usage.BudgetExceeded):
        call("planning", timed_out)
    assert len(calls) == 1
    with session_scope() as s:
        row = s.scalars(select(ModelUsage)).one()
        assert row.context == "usage_inflight" and row.purpose == kind


@pytest.mark.parametrize("kind", ["planning", "retrieval"])
def test_interruption_requires_reconciliation_even_after_midnight(kind):
    from datetime import UTC, datetime, timedelta

    def interrupted(req):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        call(kind, interrupted)
    with session_scope() as s:
        row = s.scalars(select(ModelUsage)).one()
        row.created_at = datetime.now(UTC) - timedelta(days=2)
    with pytest.raises(usage.BudgetExceeded):
        call("writing", success)
    with session_scope() as s:
        snap = usage.budget_snapshot(s, usage.limits())
        assert snap["pending_calls"] == 1 and not snap["calls"] and not snap["search_calls"]


@pytest.mark.parametrize("status", [200, 503])
def test_error_response_with_tokens_recorded_once_no_fallback(status):
    from geo.model_gateway.gateway import ModelError

    calls = []

    def bad(req):
        calls.append(1)
        return httpx.Response(status, json={"error": "private", "usage": {"total_tokens": 19}})

    gw = ModelGateway(transport=httpx.MockTransport(bad))
    gw.cfg["routes"]["planning"]["fallback"] = {"provider": "deepseek", "model": "other"}
    with pytest.raises(ModelError, match="invalid_response") as exc:
        gw.chat("planning", [])
    assert len(calls) == 1 and "private" not in str(exc.value)
    with session_scope() as s:
        assert usage.used_today(s) == {"tokens": 19, "calls": 1}


def test_malformed_success_is_unknown_and_blocks_another_charge():
    from geo.model_gateway.gateway import ModelError

    with pytest.raises(ModelError, match="invalid_response"):
        call("writing", lambda _: httpx.Response(200, text="invalid"))
    with pytest.raises(usage.BudgetExceeded):
        call("retrieval", success)
    with session_scope() as s:
        assert s.scalars(select(ModelUsage)).one().context == "usage_unknown"


def test_malformed_search_item_is_billed_but_never_used_as_evidence():
    with pytest.raises(search.SearchError):
        call("retrieval", lambda _: httpx.Response(200, json={"results": [None]}))
    with session_scope() as s:
        assert usage.used_today(s) == {"tokens": 0, "calls": 1}
        assert search.searches_today(s) == 1


def test_failed_settlement_leaves_inflight_until_reconciliation(monkeypatch):
    from geo.storage import db

    def unavailable():
        raise RuntimeError("private diagnostic")

    def request(req):
        monkeypatch.setattr(db, "session_scope", unavailable)
        return success(req)

    with pytest.raises(usage.BudgetExceeded, match="账本") as exc:
        call("writing", request)
    assert "private" not in str(exc.value)
    monkeypatch.setattr(db, "session_scope", session_scope)
    with session_scope() as s:
        assert s.scalars(select(ModelUsage)).one().context == "usage_inflight"
    with pytest.raises(usage.BudgetExceeded):
        call("retrieval", success)


def test_budget_is_rechecked_after_search_backoff(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    calls = []
    sub = SimpleNamespace(id=uuid4())

    def retry(req):
        calls.append("search")
        return httpx.Response(429, json={"error": {"message": "private"}})

    def another_request_during_backoff(_):
        calls.append("backoff")
        call("writing", success)

    monkeypatch.setattr(search, "time", SimpleNamespace(sleep=another_request_during_backoff))
    monkeypatch.setattr(search, "panel_queries", lambda *_: [(uuid4(), uuid4(), "synthetic")])
    monkeypatch.setattr(search, "own_index", lambda *_: {})
    with httpx.Client(transport=httpx.MockTransport(retry)) as client, session_scope() as s:
        out = search.check_subject(s, sub, client)
        assert out.get("stopped") and "private" not in str(out)
        assert calls == ["search", "backoff"]
        assert usage.used_today(s) == {"tokens": 50, "calls": 1}


@pytest.mark.parametrize("kind", ["writing", "retrieval"])
@pytest.mark.parametrize("status", [408, 504])
def test_http_timeout_not_released_by_provider_error_handler(kind, status):
    with pytest.raises(usage.BudgetExceeded):
        call(kind, lambda _: httpx.Response(status, text="private"))
    with pytest.raises(usage.BudgetExceeded):
        call("retrieval", success)
    with session_scope() as s:
        assert s.scalars(select(ModelUsage)).one().context == "usage_inflight"


def test_repeated_receipt_cannot_charge_an_active_operation_twice():
    from geo.model_gateway.gateway import ChatResult, ModelError, Usage

    result = ChatResult(purpose="tool", provider="p", model="m", usage=Usage(total_tokens=8))
    with usage.billable("tool", "p", "m", rejected=ModelError):
        usage.record("tool", result)
        with pytest.raises(usage.BudgetExceeded):
            usage.record("tool", result)
    with session_scope() as s:
        assert usage.used_today(s) == {"tokens": 8, "calls": 1}


def test_receipt_crossing_midnight_charged_on_settlement_day():
    from datetime import UTC, datetime, timedelta

    def after_midnight(req):
        with session_scope() as s:
            row = s.scalars(select(ModelUsage)).one()
            row.created_at = datetime.now(UTC) - timedelta(days=2)
        return success(req)

    call("writing", after_midnight)
    with session_scope() as s:
        assert usage.used_today(s) == {"tokens": 50, "calls": 1}


def _independent_worker():
    """Spawned process uses the disposable test URL inherited from pytest, not a shared pool."""
    import os

    from sqlalchemy.engine import make_url

    url = os.environ["GEO_TEST_DATABASE_URL"]
    assert url == os.environ["GEO_DATABASE_URL"]
    assert make_url(url).database.endswith("_test")
    calls = []
    try:
        call("writing", lambda req: calls.append("sent") or success(req))
    except usage.BudgetExceeded as exc:
        return str(exc), calls
    return "allowed", calls


def test_distinct_worker_process_observes_persisted_reservation():
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    def while_inflight(req):
        with ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn")
        ) as pool:
            reason, sent = pool.submit(_independent_worker).result(timeout=20)
        assert not sent and "在途" in reason
        return success(req)

    call("retrieval", while_inflight)
    with session_scope() as s:
        assert usage.used_today(s) == {"tokens": 0, "calls": 1}


def test_admission_contention_fails_immediately_without_sending_or_holding_a_slot():
    calls = []
    with ThreadPoolExecutor(max_workers=1) as pool, engine().begin() as c:
        c.execute(text("SELECT pg_advisory_xact_lock(:namespace, 1)"), {"namespace": 0x47454F})
        future = pool.submit(call, "writing", lambda req: calls.append(1) or success(req))
        with pytest.raises(usage.BudgetExceeded, match="校验额度"):
            future.result(timeout=3)
    assert not calls
    call("writing", success)
    with session_scope() as s:
        assert usage.used_today(s) == {"tokens": 50, "calls": 1}


@pytest.mark.parametrize("kind", ["writing", "retrieval"])
def test_preflight_connect_failure_is_not_a_billable_receipt(kind):
    from geo.model_gateway.gateway import ModelError

    def connect_failed(req):
        raise httpx.ConnectTimeout("private diagnostic")

    with pytest.raises((ModelError, search.SearchError)) as exc:
        call(kind, connect_failed)
    assert "private" not in str(exc.value)
    with session_scope() as s:
        assert s.scalars(select(ModelUsage)).all() == []
    call("planning", success)


def test_exact_search_price_boundary_and_retry_after_unbilled_failure(monkeypatch):
    monkeypatch.setattr(usage, "limits", lambda: {"daily_tokens": 5, "daily_cny": 0.035})
    with pytest.raises(search.SearchError) as exc:
        call("retrieval", lambda _: httpx.Response(429, json={"error": {"message": "private"}}))
    assert "private" not in str(exc.value)
    for _ in range(7):
        call("retrieval", success)
    with pytest.raises(usage.BudgetExceeded):
        call("retrieval", success)
    with session_scope() as s:
        snap = usage.budget_snapshot(s, usage.limits())
        assert snap["search_calls"] == 7 and snap["cost_cny"] == 0.035 and snap["block_reason"]


def test_six_workers_starting_together_only_dispatch_one_request():
    from threading import Barrier, Lock

    start, complete, guard = Barrier(6), Event(), Lock()
    blocked = []
    sent = []

    def provider(req):
        with guard:
            sent.append(req.url.path)
        assert complete.wait(5)
        return success(req)

    def worker(i):
        start.wait(timeout=5)
        try:
            call("retrieval" if i % 2 else "writing", provider)
        except usage.BudgetExceeded:
            with guard:
                blocked.append(i)
                if len(blocked) == 5:
                    complete.set()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(6)))
    assert len(blocked) == 5 and len(sent) == 1
    with session_scope() as s:
        assert usage.budget_snapshot(s, usage.limits())["cost_cny"] == 0.005


def test_reconciliation_replaces_only_the_guarded_receipt_and_respects_remaining_limit():
    from sqlalchemy import update

    with pytest.raises(usage.BudgetExceeded):
        call("planning", lambda _: httpx.Response(504))
    with session_scope() as s:
        row = s.scalars(select(ModelUsage).with_for_update()).one()
        assert row.context == "usage_inflight"
        apply = (
            update(ModelUsage)
            .where(ModelUsage.id == row.id, ModelUsage.context == "usage_inflight")
            .values(context="reconciled", total_tokens=25)
        )
        assert s.execute(apply).rowcount == 1
        assert s.execute(apply).rowcount == 0
    with pytest.raises(usage.BudgetExceeded, match="余额"):
        call("retrieval", success)
    call("writing", success)
    with session_scope() as s:
        assert usage.used_today(s) == {"tokens": 75, "calls": 2}


def test_partial_fallback_receipt_still_tracks_the_provider_that_charged():
    from geo.model_gateway.gateway import ModelError

    calls = []

    def request(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            return httpx.Response(500)
        return httpx.Response(200, json={"usage": {"total_tokens": 32}})

    gateway = ModelGateway(transport=httpx.MockTransport(request))
    gateway.cfg["routes"]["planning"]["fallback"] = {"provider": "deepseek", "model": "other"}
    with pytest.raises(ModelError, match="invalid_response"):
        gateway.chat("planning", [])
    with session_scope() as s:
        row = s.scalars(select(ModelUsage)).one()
        assert len(calls) == 2 and row.provider == "deepseek" and row.model == "other"
        assert row.total_tokens == 32 and row.used_fallback


@pytest.mark.parametrize("decrease", [False, True])
def test_fallback_is_a_new_attempt_with_fresh_budget_and_owner(monkeypatch, decrease):
    calls = []

    def request(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            if decrease:
                monkeypatch.setattr(usage, "limits", lambda: {"daily_tokens": 0})
            return httpx.Response(500)
        raise httpx.ReadTimeout("private")

    gateway = ModelGateway(transport=httpx.MockTransport(request))
    gateway.cfg["routes"]["planning"]["fallback"] = {"provider": "deepseek", "model": "other"}
    with pytest.raises(usage.BudgetExceeded):
        gateway.chat("planning", [])
    with session_scope() as s:
        if decrease:
            assert len(calls) == 1 and s.scalars(select(ModelUsage)).all() == []
        else:
            row = s.scalars(select(ModelUsage)).one()
            assert len(calls) == 2 and row.provider == "deepseek" and row.model == "other"
            assert row.used_fallback and row.context == "usage_inflight"


def test_usage_endpoint_distinguishes_pending_from_completed_calls():
    from fastapi.testclient import TestClient

    from geo.api.app import app

    client = TestClient(app)

    def in_progress(req):
        report = client.get("/api/usage").json()
        assert report["pending_calls"] == 1 and report["blocked"]
        assert "在途" in report["block_reason"] and not report["by_purpose"]
        assert report["calls"] == report["search_calls"] == report["unknown_calls"] == 0
        return success(req)

    call("retrieval", in_progress)
    report = client.get("/api/usage").json()
    assert report["pending_calls"] == 0 and report["calls"] == report["search_calls"] == 1
    assert report["by_purpose"][0]["purpose"] == "retrieval"


@pytest.mark.parametrize(("month", "day", "utc_hour"), [(11, 1, 7), (3, 8, 8)])
def test_local_midnight_uses_the_offset_at_midnight(monkeypatch, month, day, utc_hour):
    import time
    from datetime import UTC, datetime, timedelta

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, month, day, 4).astimezone(tz) if tz else cls(2026, month, day, 4)

    midnight = datetime(2026, month, day, utc_hour, tzinfo=UTC)
    try:
        with monkeypatch.context() as local, session_scope() as s:
            local.setenv("TZ", "America/Los_Angeles")
            time.tzset()
            local.setattr(usage, "datetime", Clock)
            for minutes in (-30, 30):
                s.add(
                    ModelUsage(
                        created_at=midnight + timedelta(minutes=minutes),
                        purpose="planning",
                        provider="stub",
                        model="fixture",
                        total_tokens=20,
                    )
                )
            s.flush()
            snap = usage.budget_snapshot(s, {"daily_tokens": 20})
            assert snap["tokens"] == 20 and snap["calls"] == 1
            assert snap["block_reason"] and usage.today_start() == midnight
            from geo.planning.loop import _next_budget_day

            next_midnight = midnight + timedelta(hours=25 if month == 11 else 23)
            assert _next_budget_day(midnight + timedelta(minutes=20)) == next_midnight + timedelta(
                minutes=10
            )
    finally:
        time.tzset()
