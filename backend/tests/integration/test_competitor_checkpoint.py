"""Competitor cache checkpoints use synthetic answers and a real disposable usage ledger."""

import json
from datetime import timedelta
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import select, text, update

from geo.evaluation import competitors as C
from geo.model_gateway import usage
from geo.model_gateway.gateway import ChatResult, ModelGateway
from geo.storage.db import engine, session_scope
from geo.storage.models import ModelUsage, SampleAttempt, Subject

from .test_closed_loop import _world, clean  # noqa: F401


@pytest.fixture(autouse=True)
def ledger(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fixture")
    monkeypatch.setenv("GEO_RUNTIME_PROVIDER", "dashscope")
    monkeypatch.setattr(usage, "limits", lambda: {"daily_tokens": 20})
    with engine().begin() as c:
        c.execute(text("TRUNCATE model_usage"))
    yield
    with engine().begin() as c:
        c.execute(text("TRUNCATE model_usage"))


def seed():
    with session_scope() as s:
        sub, _, _ = _world(s)
        records = list(C._records(s, sub))
        assert len(records) >= 4
        for n, (_, at) in enumerate(records):
            at.answer_text = f"Synthetic respondent {n}"
        return sub.id, [at.id for _, at in records]


def cached(s):
    return set(
        s.scalars(
            select(SampleAttempt.id).where(
                SampleAttempt.judgment["entities_version"].as_string() == C.ENTITIES_VERSION
            )
        )
    )


def test_real_ledger_cutoff_keeps_two_answers_and_resumes_without_rebilling():
    sid, attempts = seed()
    calls = []

    def success(req):
        assert engine().pool.checkedout() == 0
        calls.append(json.loads(req.content)["messages"][0]["content"])
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": '{"entities":[]}'}}],
                "usage": {"total_tokens": 10},
            },
        )

    gateway = ModelGateway(transport=httpx.MockTransport(success))
    try:
        with pytest.raises(usage.BudgetExceeded), session_scope() as s:
            C.refresh(s, s.get(Subject, sid), gateway, max_new=3, checkpoint=True)

        with session_scope() as s:
            assert usage.used_today(s) == {"tokens": 20, "calls": 2}
            assert cached(s) == set(attempts[:2])
            # Move only synthetic receipts to the preceding day. Keep the same daily cap.
            s.execute(update(ModelUsage).values(created_at=usage.today_start() - timedelta(days=1)))
        with session_scope() as s:
            assert C.refresh(s, s.get(Subject, sid), gateway, max_new=1, checkpoint=True) == 1
            assert cached(s) == set(attempts[:3])
            assert usage.used_today(s) == {"tokens": 10, "calls": 1}
        assert len(calls) == len(set(calls)) == 3
    finally:
        gateway._client.close()


def test_default_still_participates_in_the_callers_transaction():
    sid, _ = seed()
    gw = Mock()
    gw.chat.return_value.content = '{"entities":[]}'
    with session_scope() as s:
        assert C.refresh(s, s.get(Subject, sid), gw, max_new=1) == 1
        assert len(cached(s)) == 1
        s.rollback()
    with session_scope() as s:
        assert not cached(s)


@pytest.mark.parametrize("change", ["annotation", "cache", "answer", "invalidated"])
def test_user_edits_during_model_call_are_preserved(change):
    sid, attempts = seed()
    aid = attempts[0]
    gw = Mock()

    def edit_during_request(*args, **kwargs):
        with session_scope() as other:
            other.execute(text("SET LOCAL lock_timeout = '2s'"))
            at = other.get(SampleAttempt, aid, with_for_update=True)
            at.judgment = {**at.judgment, "review": "keep", "mention": True}
            if change == "cache":
                at.judgment = {
                    **at.judgment,
                    "entities_version": C.ENTITIES_VERSION,
                    "entities": [{"name": "Manual"}],
                }
            if change == "answer":
                at.answer_text = "Replacement answer"
            if change == "invalidated":
                at.is_valid = False
        return ChatResult(
            purpose="extraction", provider="fixture", model="mock", content='{"entities":[]}'
        )

    gw.chat.side_effect = edit_during_request
    with session_scope() as s:
        n = C.refresh(s, s.get(Subject, sid), gw, max_new=1, checkpoint=True)
    with session_scope() as s:
        j = s.get(SampleAttempt, aid).judgment
        assert j["review"] == "keep" and j["mention"] is True
        assert gw.chat.call_count == 1
        if change == "annotation":
            assert n == 1 and j["entities_version"] == C.ENTITIES_VERSION
        elif change == "cache":
            assert n == 0 and j["entities"] == [{"name": "Manual"}]
        else:
            assert n == 0 and "entities_version" not in j


@pytest.mark.parametrize("entry", ["api", "weekly"])
def test_background_entry_points_keep_cache_when_later_request_stops(entry, monkeypatch):
    from types import SimpleNamespace

    from geo.api import product
    from geo.jobs.product_jobs import get_job
    from geo.scheduler.runner import weekly_review

    sid, attempts = seed()
    gw = Mock()
    response = ChatResult(
        purpose="extraction", provider="fixture", model="mock", content='{"entities":[]}'
    )
    gw.chat.side_effect = [response, response, usage.BudgetExceeded("fixture")]
    if entry == "api":
        monkeypatch.setattr(product, "ModelGateway", lambda: gw)
        monkeypatch.setattr(
            product,
            "threading",
            SimpleNamespace(Thread=lambda target, **kwargs: SimpleNamespace(start=target)),
        )
        product.subject_competitors_refresh(sid)
        job = get_job(f"competitors:{sid}")
        assert job["status"] == "failed" and "BudgetExceeded" in job["error"]
    else:
        with pytest.raises(usage.BudgetExceeded), session_scope() as s:
            weekly_review(s, s.get(Subject, sid), gw, draft=False)
    with session_scope() as s:
        assert gw.chat.call_count == 3 and cached(s) == set(attempts[:2])


def test_another_worker_finishing_a_prefetched_answer_prevents_a_duplicate_call():
    sid, attempts = seed()
    requests = []
    gw = Mock()

    def finish_next(_purpose, messages, **kwargs):
        if not requests:
            with session_scope() as other:
                pending = other.get(SampleAttempt, attempts[1], with_for_update=True)
                pending.judgment = {
                    **pending.judgment,
                    "entities": [],
                    "entities_version": C.ENTITIES_VERSION,
                }
        requests.append(messages[0]["content"])
        return ChatResult(
            purpose="extraction", provider="fixture", model="mock", content='{"entities":[]}'
        )

    gw.chat.side_effect = finish_next
    with session_scope() as s:
        assert C.refresh(s, s.get(Subject, sid), gw, max_new=2, checkpoint=True) == 2
    with session_scope() as s:
        assert cached(s) == set(attempts[:3])
        assert "Synthetic respondent 0" in requests[0]
        assert "Synthetic respondent 2" in requests[1]
