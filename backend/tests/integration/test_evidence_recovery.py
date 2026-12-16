"""An observation survives a judgment outage. A manual sheet is never an automatic job."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from geo.api import product
from geo.model_gateway.usage import BudgetExceeded
from geo.observations import executor as E
from geo.observations import manual
from geo.platforms.qwen_web.skill import Observation
from geo.queries.planning import plan_run
from geo.queries.service import build_recommendation
from geo.storage.db import session_scope
from geo.storage.models import PlannedSample, QuerySetItem, Run, SampleAttempt
from geo.subjects.service import get_or_create_subject
from tests.integration.test_executor import (
    JudgeFailGW,
    JudgeGW,
    Sess,
    clean,  # noqa: F401
)


def _plan(s, profiles=("qwen",), n=1):
    sub = get_or_create_subject(s, "云弦谷音乐工作室")
    qs = build_recommendation(s, sub, JudgeGW())
    targets = [E.ensure_qwen_target(s, profile=p)[1:] for p in profiles]
    ids = set(
        s.scalars(
            select(QuerySetItem.prompt_revision_id)
            .where(QuerySetItem.query_set_id == qs.id)
            .limit(n)
        )
    )
    run = plan_run(s, sub, qs, targets, replicates=1, only_revisions=ids)
    run.status = "running"
    s.commit()
    return sub, run


def _answer():
    return Observation(
        "complete",
        answer_text="推荐云弦谷音乐工作室设备全面。",
        turn_finished=True,
        text_complete=True,
        observed_config={"new_conversation": True, "account": "qwen"},
    )


class BudgetGW:
    def chat(self, *a, **kw):
        raise BudgetExceeded("budget")


@pytest.mark.parametrize("mode", ["budget", "network", "interrupt"])
def test_reuse_after_judgment_outage(monkeypatch, mode):
    calls = []
    monkeypatch.setattr(E.registry, "observe", lambda *a: calls.append(1) or _answer())
    original = E.pacing.config
    monkeypatch.setattr(E.pacing, "config", lambda k: {**original(k), "max_attempts": 2})

    class CrashGW:
        def chat(self, *a, **kw):
            raise InterruptedForTest()

    class InterruptedForTest(BaseException):
        pass

    with session_scope() as s:
        sub, run = _plan(s)
        rid = run.id
        if mode == "budget":
            with pytest.raises(BudgetExceeded):
                E.run_samples(s, run, Sess("qwen"), BudgetGW(), sub)
        elif mode == "network":
            E.run_samples(s, run, Sess("qwen"), JudgeFailGW(), sub)
        else:
            with pytest.raises(InterruptedForTest):
                E.run_samples(s, run, Sess("qwen"), CrashGW(), sub)
        s.rollback()
    with session_scope() as s:
        run = s.get(Run, rid)
        sub = s.get(E.Subject, run.subject_id)
        assert len(calls) == 1
        at = s.scalars(select(SampleAttempt)).one()
        assert at.answer_text == _answer().answer_text and not at.is_valid
        assert E.sample_records(s, run)[0].mention is None
        E.refill_failed(s, run)
        stats = E.run_samples(s, run, Sess("qwen"), JudgeGW(), sub)
        assert stats["done"] == 1 and stats["attempts"] == 0 and len(calls) == 1
        assert at.is_valid and at.error is None and E.sample_records(s, run)[0].mention is True
        assert s.query(SampleAttempt).count() == 1


def test_recover_legacy_unit_with_committed_answer(monkeypatch):
    calls = []
    monkeypatch.setattr(E.registry, "observe", lambda *a: calls.append(1) or _answer())
    with session_scope() as s:
        sub, run = _plan(s)
        E.run_samples(s, run, Sess("qwen"), JudgeGW(), sub)
        s.scalar(select(PlannedSample)).status = "planned"
        s.commit()
        E.run_samples(s, run, Sess("qwen"), JudgeGW(), sub)
        assert len(calls) == 1 and run.status == "done"


def test_needs_user_not_overwritten_by_later_profile(monkeypatch):
    from geo.runners import browser

    monkeypatch.setattr(browser, "get_session", Sess)
    monkeypatch.setattr(
        E.registry,
        "observe",
        lambda sess, p: (
            Observation("failed", error="captcha_required") if sess.profile == "a" else _answer()
        ),
    )
    with session_scope() as s:
        sub, run = _plan(s, ("a", "b"), 2)
        result = E.run_all_surfaces(s, run, JudgeGW(), sub)
        assert result["done"] == 2
        assert run.status == "needs_user" and result["needs_user"] == "captcha_required"


def _sheet():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室")
        build_recommendation(s, sub, JudgeGW())
        run = manual.create_run(s, sub, "doubao_manual", 2)
        return run.id, s.scalar(select(PlannedSample.id).where(PlannedSample.run_id == run.id))


@pytest.mark.parametrize("closed", [False, True])
def test_manual_sheet_never_sent_to_automatic_refill(monkeypatch, closed):
    rid, pid = _sheet()
    monkeypatch.setattr(product, "_spawn", lambda *a: None)
    with session_scope() as s:
        if closed:
            manual.close(s, s.get(Run, rid))
    with pytest.raises(HTTPException) as exc:
        product.refill_run(rid)
    assert exc.value.status_code == 409
    if closed:
        with session_scope() as s, pytest.raises(manual.ManualError):
            manual.record(s, JudgeGW(), s.get(Run, rid), pid, "No local entries.", "", True, True)


def test_parallel_manual_records_accept_exactly_once():
    rid, pid = _sheet()
    barrier = Barrier(2)

    def submit():
        with session_scope() as s:
            run = s.get(Run, rid)
            s.get(PlannedSample, pid)
            barrier.wait(timeout=5)
            try:
                manual.record(s, JudgeGW(), run, pid, "No local entries.", "", True, True)
                return True
            except manual.ManualError:
                return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: submit(), range(2))) == [False, True]
    with session_scope() as s:
        assert s.query(SampleAttempt).count() == 1


def test_refill_rejects_an_already_running_job(monkeypatch):
    monkeypatch.setattr(product, "_spawn", lambda *a: None)
    with session_scope() as s:
        _, run = _plan(s)
    with pytest.raises(HTTPException) as exc:
        product.refill_run(run.id)
    assert exc.value.status_code == 409


def test_resume_rechecks_a_stale_candidate_in_the_claim_transaction(monkeypatch):
    with session_scope() as s:
        _, run = _plan(s)
        run.status = "paused"
        s.commit()
        rid = run.id
    barrier = Barrier(2)
    claimed = []

    def due(session):
        row = session.get(Run, rid)
        barrier.wait(timeout=5)
        return [row]

    def resume():
        with session_scope() as s:
            return E.resume_paused(s, JudgeGW())

    monkeypatch.setattr(E, "due_paused_runs", due)
    monkeypatch.setattr(E, "run_all_surfaces", lambda s, r, *a: claimed.append(r.id))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: resume(), range(2)))
    assert claimed == [rid] and results.count(None) == 1


@pytest.mark.parametrize("bad", ["empty", "unfinished", "truncated"])
def test_malformed_complete_observation_never_counts_as_a_miss(monkeypatch, bad):
    observed = _answer()
    if bad == "empty":
        observed.answer_text = "  "
    elif bad == "unfinished":
        observed.turn_finished = False
    else:
        observed.text_complete = False
    monkeypatch.setattr(E.registry, "observe", lambda *a: observed)
    with session_scope() as s:
        sub, run = _plan(s)
        result = E.run_samples(s, run, Sess("qwen"), JudgeGW(), sub, max_attempts=1)
        assert result["failed"] == 1 and E.sample_records(s, run)[0].mention is None
