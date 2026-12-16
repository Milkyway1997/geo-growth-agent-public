"""A stopped retrieval batch remains observable, without calling a real search provider."""

import httpx
import pytest
from sqlalchemy import select, text

from geo.model_gateway import usage
from geo.retrieval import search
from geo.storage.db import engine, session_scope
from geo.storage.models import (
    PromptRevision,
    Query,
    QueryFamily,
    QuerySet,
    QuerySetItem,
    RetrievalCheck,
    Subject,
)


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    def clean():
        with engine().begin() as c:
            c.execute(text("TRUNCATE model_usage, subject CASCADE"))

    clean()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture")
    monkeypatch.setattr(usage, "limits", lambda: {"daily_tokens": 100, "daily_search_calls": 1})
    yield
    clean()


def panel(s):
    def save(row):
        s.add(row)
        s.flush()
        return row

    sub = save(Subject(name="Synthetic", website="https://example.invalid"))
    qs = save(QuerySet(subject_id=sub.id, version=1))
    for idx in range(3):
        family = save(QueryFamily(subject_id=sub.id, label=f"Family {idx}"))
        q = save(
            Query(
                subject_id=sub.id,
                family_id=family.id,
                keyword=str(idx),
                intent="test",
                recommendation_eligible=True,
            )
        )
        rev = save(PromptRevision(query_id=q.id, revision=1, prompt=f"Query {idx}"))
        save(
            QuerySetItem(query_set_id=qs.id, prompt_revision_id=rev.id, panel="fixed", position=idx)
        )
    return sub


def test_one_search_budget_records_all_unknowns_then_replaces_stale_batch():
    from geo.api.product import get_retrieval

    calls = []

    def respond(req):
        calls.append(req.url.path)
        return httpx.Response(200, json={"results": [{"url": "https://example.invalid/offer"}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with session_scope() as s:
            sub = panel(s)
            first = search.check_subject(s, sub, client)
            assert first["status"] == "partial" and first["stopped"] == first["reason"]
            assert first["families"] == {
                "eligible_n": 3,
                "known_n": 1,
                "unknown_n": 2,
                "positive_n": 1,
            }
            assert first["own_rate"] == 1 and first["by_family"][0]["best_own_rank"] == 1
            assert [f["status"] for f in first["by_family"]] == ["done", "failed", "failed"]
            assert all(f["error"] for f in first["by_family"][1:])

        assert get_retrieval(sub.id)["families"] == first["families"]
        with session_scope() as s:
            assert search.summary(s, sub) == first
            second = search.check_subject(s, sub, client)
            assert second["status"] == "partial" and second["batch"] != first["batch"]
            assert second["families"] == {
                "eligible_n": 3,
                "known_n": 0,
                "unknown_n": 3,
                "positive_n": 0,
            }
            assert second["own_rate"] is None and second["top_sites"] == []
            assert all(not f["own"] and f["error"] for f in second["by_family"])

    latest = get_retrieval(sub.id)
    assert latest["batch"] == second["batch"] and latest["families"] == second["families"]
    assert latest["status"] == "partial" and latest["reason"] == second["stopped"]
    with session_scope() as s:
        assert search.summary(s, sub) == second
        assert search.summary(s, sub, first["batch"]) == first
        assert len(calls) == search.searches_today(s) == 1
        assert len(s.scalars(select(RetrievalCheck)).all()) == 6


@pytest.mark.parametrize("kind", ["auth", "balance", "budget", "network"])
def test_only_terminal_errors_stop_the_batch_and_diagnostics_are_static(monkeypatch, kind):
    calls = []

    def respond(query, **kwargs):
        calls.append(query)
        if len(calls) > 1:
            return []
        if kind == "budget":
            raise usage.BudgetExceeded("private-diagnostic")
        raise search.SearchError(kind, "private-diagnostic")

    monkeypatch.setattr(search, "search_api", respond)
    with session_scope() as s:
        sub = panel(s)
        out = search.check_subject(s, sub, limit=2)
        assert out["status"] == "partial" and out["families"]["eligible_n"] == 2
        assert out["reason"] and "private-diagnostic" not in str(out)
        assert all(
            "private-diagnostic" not in (r.error or "") for r in s.scalars(select(RetrievalCheck))
        )
        if kind == "network":
            assert len(calls) == 2 and not out.get("stopped")
            assert out["families"]["known_n"] == 1 and out["own_rate"] == 0
        else:
            assert len(calls) == 1 and out["stopped"] == out["reason"]
            assert out["families"]["known_n"] == 0 and out["own_rate"] is None
        assert search.summary(s, sub) == out


@pytest.mark.parametrize("limit", [0, -1])
def test_nonpositive_limit_cannot_trigger_retrieval(monkeypatch, limit):
    calls = []
    monkeypatch.setattr(search, "search_api", lambda *a, **kw: calls.append(True) or [])
    with session_scope() as s:
        sub = panel(s)
        result = search.check_subject(s, sub, limit=limit)
        assert result["status"] == "skipped" and calls == []
        assert search.summary(s, sub)["status"] == "none"


def test_weekly_stops_shared_entity_search_after_budget_block(monkeypatch):
    from geo.evaluation import entity_check
    from geo.scheduler.runner import weekly_review

    def block(*args, **kwargs):
        raise usage.BudgetExceeded("private-diagnostic")

    calls = []
    monkeypatch.setenv("GEO_RETRIEVAL_WEEKLY", "1")
    monkeypatch.setattr(search, "search_api", block)
    monkeypatch.setattr(entity_check, "verify", lambda *a, **kw: calls.append(True))
    with session_scope() as s:
        sub = panel(s)
        out = weekly_review(s, sub, gw=None, draft=False)
        assert not calls and out["retrieval"]["status"] == "partial"
        assert out["retrieval"]["families"]["unknown_n"] == 3
        assert out["entity_check"]["status"] == "skipped" and "private-diagnostic" not in str(out)


def test_mislinked_families_cannot_be_sent_to_search_and_success_remains_done(monkeypatch):
    calls = []
    monkeypatch.setattr(search, "search_api", lambda query, **kw: calls.append(query) or [])
    with session_scope() as s:
        sub = panel(s)
        foreign = Subject(name="Other")
        s.add(foreign)
        s.flush()
        s.scalar(select(Query).where(Query.keyword == "0")).subject_id = foreign.id
        s.scalar(select(QueryFamily).where(QueryFamily.label == "Family 1")).subject_id = foreign.id
        out = search.check_subject(s, sub)
        assert calls == ["Query 2"] and out["status"] == "done"
        assert out["families"]["known_n"] == 1 and not out.get("stopped")
        assert out["own_rate"] == 0


def test_historical_diagnostics_remain_private_and_foreign_batch_returns_none():
    with session_scope() as s:
        sub = panel(s)
        other = Subject(name="Other")
        s.add(other)
        row = RetrievalCheck(
            subject_id=sub.id,
            provider=search.PROVIDER,
            status="failed",
            query="Synthetic",
            batch="legacy",
            error="auth: private-diagnostic",
        )
        s.add(row)
        s.flush()
        out = search.summary(s, sub)
        assert out["status"] == "partial" and out["reason"] == out["stopped"]
        assert "private-diagnostic" not in str(out) and "private-diagnostic" in row.error
        assert search.summary(s, other, row.batch)["status"] == "none"


def test_entity_failure_cannot_overwrite_committed_partial_search(monkeypatch):
    from geo.evaluation import entity_check
    from geo.scheduler.runner import weekly_review

    partial = {"status": "partial", "reason": "检索服务连接失败", "batch": "saved"}

    def fail(*args, **kwargs):
        raise ValueError("private-diagnostic")

    monkeypatch.setenv("GEO_RETRIEVAL_WEEKLY", "1")
    monkeypatch.setattr(search, "weekly", lambda *args: partial)
    monkeypatch.setattr(entity_check, "verify", fail)
    with session_scope() as s:
        sub = panel(s)
        out = weekly_review(s, sub, gw=None, draft=False)
        assert out["retrieval"] == partial
        assert out["entity_check"]["status"] == "failed" and "private-diagnostic" not in str(out)
