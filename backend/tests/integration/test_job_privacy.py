"""Synthetic job and schedule failures never return provider or database text."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text

from geo.api import product
from geo.api.app import app
from geo.jobs import product_jobs
from geo.model_gateway.gateway import ModelError
from geo.model_gateway.usage import BudgetExceeded
from geo.scheduler import runner
from geo.scheduler.service import tick
from geo.storage.db import engine, session_scope
from geo.storage.models import (
    Action,
    ContentItem,
    ContentVersion,
    ProductJob,
    Publication,
    Schedule,
    ScheduleFire,
)
from geo.subjects.service import get_or_create_subject

PRIVATE = "fixture-private-detail"
UNTRUSTED = f"Cookie: {PRIVATE}\nhttps://synthetic.invalid/path?token={PRIVATE}"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("GEO_START_WORKER", "0")
    with engine().begin() as conn:
        conn.execute(text("TRUNCATE product_job, subject CASCADE"))
    yield
    with engine().begin() as conn:
        conn.execute(text("TRUNCATE product_job, subject CASCADE"))


def action(s, sid):
    a = Action(
        subject_id=sid,
        fingerprint=uuid4().hex,
        kind="publish_content",
        target="sample",
        cluster="fixture",
        title="fixture",
        observation="",
        judgment="",
        done_criteria="",
    )
    s.add(a)
    s.flush()
    return a


def test_content_jobs_resolve_owners_before_limit_and_exclude_malformed_keys():
    with session_scope() as s:
        sid = get_or_create_subject(s, "primary").id
        other = get_or_create_subject(s, "secondary").id
        pending = action(s, sid)
        foreign = action(s, other)
        item = ContentItem(subject_id=sid)
        other_item = ContentItem(subject_id=other)
        s.add_all([item, other_item])
        s.flush()
        expected = {f"draft:{pending.id}", f"publish:{item.id}:test_a", f"publish:{item.id}:test_b"}
        older = datetime.now(UTC) - timedelta(days=1)
        s.add_all(
            [
                ProductJob(key=k, status="failed", error=UNTRUSTED, updated_at=older)
                for k in expected
            ]
        )
        for key in [
            f"draft:{foreign.id}",
            f"publish:{other_item.id}:test_a",
            f"publish:{item.id}:",
            f"draft:{pending.id}:suffix",
            f"draft:{uuid4()}",
            f"run:{sid}",
            "publish:bad:test",
        ]:
            s.add(ProductJob(key=key, result={"note": PRIVATE}))
        s.add_all([ProductJob(key=f"draft:{uuid4()}") for _ in range(501)])
    with TestClient(app) as client:
        response = client.get(f"/api/subjects/{sid}/content")
        assert response.status_code == 200
        assert set(response.json()["jobs"]) == expected
        assert PRIVATE not in response.text
        assert PRIVATE not in client.get(f"/api/jobs/draft:{pending.id}").text
        assert client.get(f"/api/subjects/{other}/content").json()["jobs"].keys() == {
            f"draft:{foreign.id}",
            f"publish:{other_item.id}:test_a",
        }


def test_content_batches_versions_actions_and_publications_without_linking_another_subject():
    with session_scope() as s:
        sid = get_or_create_subject(s, "primary").id
        foreign = action(s, get_or_create_subject(s, "secondary").id)
        items = [
            ContentItem(subject_id=sid, action_id=action(s, sid).id, current_version=1)
            for _ in range(8)
        ]
        mislinked = ContentItem(subject_id=sid, action_id=foreign.id)
        s.add_all([*items, mislinked])
        s.flush()
        for it in items:
            s.add(
                ContentVersion(
                    item_id=it.id, version=1, title="Current", body_html="", meta_description=""
                )
            )
            s.add(Publication(item_id=it.id, target_key="test_a", slug="a"))
            s.add(Publication(item_id=it.id, target_key="test_b", slug="b"))
    selects = []

    def track(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement.split()[0])

    event.listen(engine(), "before_cursor_execute", track)
    try:
        data = product.list_content(sid)
    finally:
        event.remove(engine(), "before_cursor_execute", track)
    assert len(selects) <= 5
    assert str(foreign.id) not in str(data)
    current = [i for i in data["items"] if i["title"] == "Current"]
    assert len(current) == 8 and all(len(i["publications"]) == 2 for i in current)


def inline(monkeypatch):
    monkeypatch.setattr(
        product,
        "threading",
        SimpleNamespace(Thread=lambda target, **kwargs: SimpleNamespace(start=target)),
    )


@pytest.mark.parametrize(
    "exc,indicator",
    [
        (RuntimeError(UNTRUSTED), "RuntimeError"),
        (ValueError("SELECT first_name FROM " + PRIVATE), "ValueError"),
        (ModelError("auth", UNTRUSTED), "凭据"),
        (BudgetExceeded("今日 token 已达全局上限 " + PRIVATE), "上限"),
        (ValueError("subject_has_no_website"), "官网"),
    ],
)
def test_background_failure_is_safe_before_storage(monkeypatch, exc, indicator):
    inline(monkeypatch)

    def fail():
        raise exc

    product._spawn("draft:fixture", fail)
    with session_scope() as s:
        j = s.get(ProductJob, "draft:fixture")
        assert j.status == "failed" and PRIVATE not in j.error
        assert indicator in j.error
        assert product_jobs.get_job(j.key)["error"] == j.error


def test_failure_with_unsafe_string_conversion_and_save_failure(monkeypatch, caplog):
    inline(monkeypatch)

    class ExternalError(Exception):
        def __str__(self):
            raise ValueError(UNTRUSTED)

    def fail(*args):
        raise ExternalError(UNTRUSTED)

    product._spawn("audit:fixture", fail)
    assert product_jobs.get_job("audit:fixture")["status"] == "failed"
    monkeypatch.setattr(product_jobs, "finish_job", fail)
    product._spawn("audit:persistence", fail)
    assert caplog.records and PRIVATE not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)


def test_schedule_dispatch_log_and_current_and_historical_failures_are_safe(caplog):
    with session_scope() as s:
        sid = get_or_create_subject(s, "schedule").id
        now = datetime.now(UTC)
        sc = Schedule(subject_id=sid, kind="audit", interval_minutes=5, next_at=now)
        s.add(sc)
        s.commit()

        def fail(*args):
            raise RuntimeError(UNTRUSTED)

        assert tick(s, fail, now) == 1
        fire = s.scalar(select(ScheduleFire))
        assert PRIVATE not in str(fire.result)
        assert "RuntimeError" in fire.result["error"]
        assert caplog.records and PRIVATE not in caplog.text
        assert all(r.exc_info is None for r in caplog.records)
        # Simulate old rows without modifying them during API reads.
        fire.result = {
            "error": UNTRUSTED,
            "attempts": 1,
            "drafts": [{"error": UNTRUSTED}],
            "retrieval": {"status": "failed", "reason": UNTRUSTED},
        }
    assert PRIVATE not in str(product.list_schedules(sid))
    with session_scope() as s:
        assert PRIVATE in str(s.scalar(select(ScheduleFire)).result)
        assert tick(s, lambda *args: {"ok": True}, now, retry_after_s=0) == 1
        result = s.scalar(select(ScheduleFire)).result
        assert result["attempts"] == 2 and "error" not in result and PRIVATE not in str(result)


def test_weekly_review_and_auto_draft_keep_partial_failure_reasons_safe(monkeypatch):
    from geo.content import generate
    from geo.retrieval import search

    def fail(*args, **kwargs):
        raise RuntimeError(UNTRUSTED)

    monkeypatch.setattr(search, "weekly", fail)
    monkeypatch.setattr(generate, "draft_content", fail)
    with session_scope() as s:
        sub = get_or_create_subject(s, "review")
        act = action(s, sub.id)
        s.commit()
        result = runner.weekly_review(s, sub, gw=None, draft=False)
        assert result["retrieval"]["status"] == "failed"
        assert PRIVATE not in str(result)
        assert "采样" in result["plan"]["reason"]
        items = runner.auto_draft(s, sub, None, SimpleNamespace(items=[{"action_id": str(act.id)}]))
        assert items[0]["status"] == "error" and PRIVATE not in str(items)


def test_state_and_legacy_raw_failures_are_not_returned_via_job_api():
    with session_scope() as s:
        s.add(ProductJob(key="state:fixture", status="done", result={"note": PRIVATE}))
        s.add(ProductJob(key="ingest:fixture", status="failed", error=UNTRUSTED))
    with TestClient(app) as c:
        assert c.get("/api/jobs/state:fixture").json()["status"] == "none"
        assert PRIVATE not in c.get("/api/jobs").text
        assert PRIVATE not in c.get("/api/jobs/ingest:fixture").text


def test_scheduler_loop_survives_redacted_failure(monkeypatch, caplog):
    from geo.ops import notify
    from geo.scheduler import service

    def fail(*args):
        raise RuntimeError(UNTRUSTED)

    monkeypatch.setattr(service, "tick", fail)
    monkeypatch.setattr(notify, "maybe_send", fail)
    thread = runner.SchedulerThread()
    waits = iter((False, True))
    monkeypatch.setattr(thread, "_stop", SimpleNamespace(wait=lambda _: next(waits)))
    thread._loop()
    assert "scheduler tick failed" in caplog.text and "notify digest failed" in caplog.text
    assert PRIVATE not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_short_fault_codes_do_not_allow_urls_credentials_or_injected_lines():
    from geo.jobs.errors import failure_summary, public_error

    for value in (
        "abc3",
        "pwd",
        "user",
        "pass",
        "key",
        "auth",
        "url",
        "foo\n",
        "x.y",
        "secret",
        "x:y",
        "1234",
    ):
        masked = failure_summary(RuntimeError(value))
        assert masked == public_error(masked)
        assert value not in masked


@pytest.mark.parametrize("status", ["skipped", "partial", "done"])
def test_retrieval_job_preserves_outcome_without_copying_raw_result(monkeypatch, status):
    inline(monkeypatch)
    product._spawn("retrieval:fixture", lambda: {"status": status, "data": UNTRUSTED})
    job = product_jobs.get_job("retrieval:fixture")
    assert job["status"] == status
    assert PRIVATE not in str(job)
    product._spawn("audit:fixture", lambda: {"status": status})
    assert product_jobs.get_job("audit:fixture")["status"] == "done"
