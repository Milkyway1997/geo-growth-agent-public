"""Offline scheduling, ownership and interruption regressions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from geo.api.app import app
from geo.observations import retest
from geo.planning.loop import advance_retest, process_due_retests
from geo.scheduler.service import tick
from geo.storage.db import engine, session_scope
from geo.storage.models import EffectRecord, Run, Schedule, ScheduleFire
from geo.subjects.service import get_or_create_subject

from .test_api_track import _retest_for
from .test_closed_loop import _world


@pytest.fixture(autouse=True)
def reset():
    with engine().begin() as c:
        c.execute(text("TRUNCATE subject, surface CASCADE"))


@pytest.mark.parametrize("setting", [None, "", "true", "unexpected", "0", "1"])
def test_paid_baseline_strict_opt_in(monkeypatch, setting):
    monkeypatch.setattr(retest, "active_api_surface", lambda: "openai_api")
    if setting is None:
        monkeypatch.delenv("GEO_RETEST_API_BASELINE", raising=False)
    else:
        monkeypatch.setenv("GEO_RETEST_API_BASELINE", setting)
    assert retest.api_track_ready() is (setting == "1")


@pytest.mark.parametrize("surfaces", [[], ["qwen_web", "qwen_web"]])
def test_ambiguous_targets_rejected_before_scheduling_or_sampling(surfaces):
    with session_scope() as s:
        sid = get_or_create_subject(s, "Test").id
    c = TestClient(app)
    for path in ("schedules", "runs"):
        response = c.post(
            f"/api/subjects/{sid}/{path}",
            json={"surfaces": surfaces, "kind": "monitor", "interval_minutes": 1440},
        )
        assert response.status_code == 422
    with session_scope() as s:
        assert not s.scalar(select(Schedule.id))
        assert not s.scalar(select(Run.id))


def test_exhausted_or_recent_failures_do_not_starve_eligible_retry():
    now = datetime.now(UTC)
    with session_scope() as s:
        sid = get_or_create_subject(s, "Schedule").id
        sc = Schedule(
            subject_id=sid, kind="audit", next_at=now + timedelta(days=1), interval_minutes=5
        )
        s.add(sc)
        s.flush()
        for n in range(12):
            fire = ScheduleFire(
                schedule_id=sc.id,
                status="failed",
                scheduled_at=now - timedelta(minutes=25 - n),
                created_at=now - timedelta(minutes=25 - n),
                result=(
                    {"attempts": 2, "retry_exhausted": True}
                    if n < 5
                    else {
                        "attempts": 1,
                        "failed_at": now.timestamp() if n < 11 else now.timestamp() - 100,
                    }
                ),
            )
            s.add(fire)
        s.commit()
        seen = []
        assert tick(s, lambda _, f: seen.append(f.id), now) == 1
        assert seen == [fire.id]


def test_two_tick_workers_cannot_replay_a_locked_retry():
    now = datetime.now(UTC)
    with session_scope() as s:
        sid = get_or_create_subject(s, "Schedule").id
        sc = Schedule(
            subject_id=sid, kind="audit", next_at=now + timedelta(days=1), interval_minutes=5
        )
        s.add(sc)
        s.flush()
        fire = ScheduleFire(
            schedule_id=sc.id, status="failed", scheduled_at=now, result={"attempts": 1}
        )
        s.add(fire)
        s.commit()
        seen = []

        def run():
            with session_scope() as other:
                return tick(other, lambda _, f: seen.append(f.id), now, retry_after_s=0)

        with ThreadPoolExecutor(max_workers=1) as pool:
            s.scalar(select(ScheduleFire).with_for_update())
            child = pool.submit(run)
            try:
                assert child.result(timeout=3) == 0
            finally:
                s.rollback()
        assert run() == 1
        assert run() == 0
        assert seen == [fire.id]


def test_paused_retest_waits_and_does_not_block_other_ready_work():
    with session_scope() as s:
        sub, base, _ = _world(s)
        first = _retest_for(s, sub, base, "first")
        second = _retest_for(s, sub, base, "second")
        first.due_at = datetime.now(UTC) - timedelta(minutes=5)
        second.due_at = datetime.now(UTC) - timedelta(minutes=1)
        run = retest.start_retest_run(s, first)
        run.status = "paused"
        s.commit()

        def fake_sample(s, run, gw, sub):
            run.status = "done"

        assert advance_retest(s, first, gw=None, sample=fake_sample) == "running"
        assert s.scalar(select(EffectRecord.id)) is None
        process_due_retests(s, gw=object(), sample=fake_sample)
        assert first.status == "running"
        assert second.status == "done"


def test_planned_run_after_interruption_resumes_once():
    with session_scope() as s:
        sub, base, _ = _world(s)
        rt = _retest_for(s, sub, base, "resuming")
        run = retest.start_retest_run(s, rt)
        s.commit()
        calls = []

        def sample(s, run, gw, sub):
            calls.append(run.id)
            run.status = "done"

        assert advance_retest(s, rt, gw=None, sample=sample) == "done"
        assert calls == [run.id]


@pytest.mark.parametrize("flag", ["'false'", "'0'", "'true'", "1", "false", "null"])
def test_write_switches_require_yaml_boolean_true(tmp_path, monkeypatch, flag):
    from geo.publish import agent, targets

    path = tmp_path / "test.yaml"
    path.write_text(f"""targets:
  sample:
    name: synthetic
    environment: production
    kind: browser_agent
    base_url: https://example.invalid
    production_write_enabled: {flag}
    submit_enabled: {flag}
""")
    monkeypatch.setenv("GEO_TARGETS", str(path))
    target = targets.load_target("sample", path)
    assert not agent._submit_enabled(target)
    with pytest.raises(targets.WriteRefused):
        targets.assert_writable(target)


def test_search_zero_budget_is_a_hard_stop(monkeypatch):
    from geo.model_gateway import usage
    from geo.retrieval import search

    monkeypatch.setattr(usage, "limits", lambda: {"daily_search_calls": 0})
    monkeypatch.setattr(search, "searches_today", lambda s: 0)
    with pytest.raises(usage.BudgetExceeded, match="搜索次数已达上限 0"):
        search._check_budget(None)


def test_manual_only_panel_never_falls_back_to_automated_profile(monkeypatch):
    from geo.platforms.registry import SurfaceNotReady

    with session_scope() as s:
        sub, base, _ = _world(s)
        rt = _retest_for(s, sub, base, "manual")
        monkeypatch.setattr(retest, "run_surface_keys", lambda *_: ["chatgpt_manual"])
        with pytest.raises(SurfaceNotReady, match="baseline_requires_manual"):
            retest.start_retest_run(s, rt)
        assert rt.run_id is None


@pytest.mark.parametrize("purpose", ["retest", "retest_base"])
def test_paused_retest_respects_disabled_switches(monkeypatch, purpose):
    from geo.observations import executor

    with session_scope() as s:
        _, run, _ = _world(s)
        run.purpose = purpose
        run.status = "paused"
        monkeypatch.setattr(executor.pacing, "gate", lambda *_: {"ok": True})
        monkeypatch.delenv("GEO_AUTO_RETEST")
        monkeypatch.delenv("GEO_RETEST_API_BASELINE")
        assert not executor.due_paused_runs(s)
        monkeypatch.setenv("GEO_AUTO_RETEST", "1")
        if purpose == "retest_base":
            assert not executor.due_paused_runs(s)
            monkeypatch.setenv("GEO_RETEST_API_BASELINE", "1")
        assert executor.due_paused_runs(s) == [run]


def test_queued_baselines_require_ongoing_scheduler_permission():
    with session_scope() as s:
        _, run, _ = _world(s)
        run.purpose, run.status = "retest_base", "planned"
        calls = []
        assert (
            process_due_retests(
                s, object(), sample=lambda *args: calls.append(args), collect_baselines=False
            )
            == 0
        )
        assert not calls and run.status == "planned"


def test_retest_waits_for_completed_baseline_and_no_automatic_partial_retry():
    with session_scope() as s:
        sub, base, _ = _world(s)
        rt = _retest_for(s, sub, base, "partial")
        for status in ("partial", "paused", "needs_user"):
            base.status = status
            assert advance_retest(s, rt, None) == "running"
            assert rt.run_id is None
        base.status = "done"

        def unavailable(*_):
            raise RuntimeError("simulated interruption")

        with pytest.raises(RuntimeError):
            advance_retest(s, rt, None, unavailable)
        assert s.get(Run, rt.run_id).status == "partial"
        assert advance_retest(s, rt, None, unavailable) == "running"
        assert not s.scalar(select(EffectRecord.id))
