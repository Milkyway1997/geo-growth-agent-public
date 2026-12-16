"""Synthetic panel ownership, budget recovery and automatic scheduling boundaries."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from geo.model_gateway.usage import BudgetExceeded, MissingUsage
from geo.observations import executor, retest
from geo.planning import loop
from geo.queries.planning import plan_run
from geo.storage.db import session_scope
from geo.storage.models import (
    ChannelAccount,
    ContentVersion,
    Publication,
    QuerySet,
    Run,
)

from .test_api_track import _retest_for
from .test_closed_loop import _ready_content, clean  # noqa: F401
from .test_prepub_baseline import _sampler, _setup


def queued(s, monkeypatch):
    sub, cfg, action = _setup(s, monkeypatch)
    item = _ready_content(s, action)
    assert loop.ensure_prepub_for_item(s, item)
    run = s.scalar(select(Run).where(Run.purpose == "retest_base"))
    return sub, cfg, action, item, run


def test_sweep_does_not_duplicate_uncommitted_agent_request(monkeypatch):
    with session_scope() as s:
        _, _, action = _setup(s, monkeypatch)
        item = _ready_content(s, action)
        executor.ensure_target(s, "deepseek_api")
        s.commit()
        assert loop.ensure_prepub_for_item(s, item)

        def sweep():
            with session_scope() as other:
                return loop.ensure_prepub_baselines(other)

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                assert pool.submit(sweep).result(timeout=4) == 0
            finally:
                s.commit()
        assert not loop.ensure_prepub_for_item(s, item)
        assert len(s.scalars(select(Run).where(Run.purpose == "retest_base")).all()) == 1


@pytest.mark.parametrize(
    "change",
    [
        "submit_intent",
        "published",
        "superseded",
        "account",
        "age",
        "version",
        "expired",
        "gate",
        "owner",
    ],
)
def test_expired_or_replaced_prepub_is_cancelled_without_billing(monkeypatch, change):
    with session_scope() as s:
        _, _, action, item, run = queued(s, monkeypatch)
        old = s.scalar(select(ContentVersion).where(ContentVersion.item_id == item.id))
        if change == "published":
            s.add(
                Publication(
                    item_id=item.id,
                    target_key=action.target,
                    slug="fixture",
                    remote_state="published",
                    verification="passed",
                    remote_url="https://example.invalid/post",
                )
            )
        elif change == "submit_intent":
            from geo.storage.models import PublishOperation

            pub = Publication(item_id=item.id, target_key=action.target, slug="synthetic")
            s.add(pub)
            s.flush()
            s.add(
                PublishOperation(
                    publication_id=pub.id,
                    phase="committing",
                    kind="agent",
                    target_version=1,
                    expected_outcome={"mode": "submit"},
                )
            )
        elif change == "superseded":
            action.status = "superseded"
        elif change == "account":
            s.scalar(select(ChannelAccount)).status = "paused"
        elif change == "age":
            old.created_at = datetime.now(UTC) - timedelta(days=15)
        elif change == "version":
            item.current_version += 1
            s.add(
                ContentVersion(
                    item_id=item.id,
                    version=item.current_version,
                    title="New",
                    body_html="<p>fixture</p>",
                    check_report=old.check_report,
                )
            )
        elif change == "expired":
            run.created_at = datetime.now(UTC) - timedelta(days=8)
        elif change == "gate":
            old.check_report = {}
        elif change == "owner":
            from geo.subjects.service import get_or_create_subject

            action.subject_id = get_or_create_subject(s, "Different subject").id
        s.commit()
        calls = []
        assert loop.process_due_retests(s, object(), sample=lambda *a: calls.append(True)) == 0
        assert not calls and run.status == "cancelled"


def test_matching_recent_single_api_baseline_beats_newer_mixed_and_expires(monkeypatch):
    with session_scope() as s:
        sub, cfg, action, _, pre = queued(s, monkeypatch)
        loop.process_due_retests(s, object(), sample=_sampler(set(), cfg))
        pre.created_at = datetime.now(UTC) - timedelta(days=1)
        targets = [executor.ensure_target(s, key)[1:] for key in ("qwen_web", "deepseek_api")]
        mixed = plan_run(s, sub, s.get(QuerySet, pre.query_set_id), targets)
        mixed.status = "done"
        s.flush()
        family = action.cluster.removeprefix("topic:")
        chosen, panel = loop._baseline(s, sub.id, datetime.now(UTC), family, action)
        assert panel and chosen.id == pre.id
        mixed.status = "failed"
        pre.created_at = datetime.now(UTC) - timedelta(days=8)
        s.flush()
        chosen, _ = loop._baseline(s, sub.id, datetime.now(UTC), family, action)
        assert chosen is None or chosen.id != pre.id


def test_scheduler_without_auto_retests_only_claims_queued_prepub(monkeypatch):
    from geo.ops import notify
    from geo.scheduler import runner, service

    with session_scope() as s:
        sub, cfg, action = _setup(s, monkeypatch)
        item = _ready_content(s, action)
        base = s.scalar(select(Run))
        rt = _retest_for(s, sub, base)
        rt.due_at = datetime.now(UTC) - timedelta(days=1)
        d0 = retest.start_baseline_run(s, sub, rt.prompt_revision_ids)
        d0.created_at = datetime.now(UTC) - timedelta(hours=1)
        assert loop.ensure_prepub_for_item(s, item)
        pre = s.scalar(select(Run).where(Run.purpose == "retest_base", Run.id != d0.id))
    calls = []

    def sample(s, run, gw, owner):
        calls.append(run.id)
        _sampler(set(), cfg)(s, run, gw, owner)

    monkeypatch.setenv("GEO_AUTO_RETEST", "0")
    monkeypatch.setattr(service, "tick", lambda *args: None)
    monkeypatch.setattr(notify, "maybe_send", lambda *args: None)
    monkeypatch.setattr(executor, "run_all_surfaces", sample)
    thread = runner.SchedulerThread()
    waits = iter([False, True])
    monkeypatch.setattr(thread, "_stop", SimpleNamespace(wait=lambda _: next(waits)))
    thread._loop()
    assert calls == [pre.id]
    with session_scope() as s:
        assert s.get(Run, d0.id).status == "planned"
        assert s.get(type(rt), rt.id).run_id is None


def test_agent_wait_requires_both_background_services_and_baseline_opt_in(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture")
    for flag in ("GEO_START_WORKER", "GEO_START_SCHEDULER", "GEO_RETEST_API_BASELINE"):
        monkeypatch.setenv(flag, "1")
    assert loop.prepub_worker_enabled()
    for flag in ("GEO_START_WORKER", "GEO_START_SCHEDULER", "GEO_RETEST_API_BASELINE"):
        monkeypatch.setenv(flag, "0")
        assert not loop.prepub_worker_enabled()
        monkeypatch.setenv(flag, "1")


@pytest.mark.parametrize("uncertain", [True, False])
def test_retest_daily_exhaustion_and_unknown_ledger_are_distinct(monkeypatch, uncertain):
    with session_scope() as s:
        sub, _, _ = _setup(s, monkeypatch)
        rt = _retest_for(s, sub, s.scalar(select(Run)))
        rt.due_at = datetime.now(UTC) - timedelta(minutes=5)
        s.commit()
        calls = []

        def stop(s, run, *args):
            calls.append(run.id)
            run.status = "partial"
            s.commit()
            if uncertain:
                raise MissingUsage("private-message")
            raise BudgetExceeded("今日 token 已达全局上限 10/10")

        loop.process_due_retests(s, object(), sample=stop)
        run = s.get(Run, rt.run_id)
        assert run.status == ("needs_user" if uncertain else "planned")
        assert ("retry_after" in rt.comparison) is not uncertain
        assert "private-message" not in str(rt.comparison)
        loop.process_due_retests(s, object(), sample=stop)
        assert calls == [run.id]


def test_no_untrusted_diagnostic_in_retry_record_or_log(monkeypatch, caplog):
    from geo.platforms.registry import SurfaceNotReady

    with session_scope() as s:
        sub, _, _, _, _ = queued(s, monkeypatch)
        rt = _retest_for(s, sub, s.scalar(select(Run).where(Run.purpose != "retest_base")))
        rt.due_at = datetime.now(UTC) - timedelta(minutes=1)
        s.commit()

        def fail(*args):
            raise ValueError("private-message")

        def unavailable(*args):
            raise SurfaceNotReady("api_baseline_unavailable:private-message")

        monkeypatch.setattr(retest, "start_retest_run", unavailable)
        loop.process_due_retests(s, object(), sample=fail)
        assert rt.comparison.get("waiting") and "private-message" not in str(rt.comparison)
        assert caplog.records and "private-message" not in caplog.text
        assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.parametrize("obsolete", ["all_failed", "revision", "endpoint"])
def test_unsuitable_prepub_does_not_occupy_both_attempts(monkeypatch, obsolete):
    from geo.storage.models import PlannedSample

    with session_scope() as s:
        _, cfg, _, item, pre = queued(s, monkeypatch)
        if obsolete == "endpoint":
            monkeypatch.setattr(retest, "active_api_surface", lambda: "other_api")
            assert not loop.prepub_claim_valid(s, pre)
            return
        if obsolete == "all_failed":
            for unit in s.scalars(select(PlannedSample).filter_by(run_id=pre.id)):
                unit.status = "failed"
            pre.status = "done"
        else:
            loop.process_due_retests(s, object(), sample=_sampler(set(), cfg))
            old = s.scalar(select(ContentVersion).filter_by(item_id=item.id))
            item.current_version += 1
            s.add(
                ContentVersion(
                    item_id=item.id,
                    version=item.current_version,
                    title="V2",
                    body_html="<p>draft</p>",
                    check_report=old.check_report,
                )
            )
        s.commit()
        assert loop.ensure_prepub_for_item(s, item)
        [fresh] = loop.pending_baselines(s)
        assert fresh.id != pre.id and loop.prepub_claim_valid(s, fresh)
        fresh.status = "failed"
        s.flush()
        assert not loop.ensure_prepub_for_item(s, item)


@pytest.mark.parametrize("changed", ["run", "action"])
def test_retest_claim_does_not_trust_old_run_or_owner_in_session(monkeypatch, changed):
    from geo.storage.models import Action
    from geo.subjects.service import get_or_create_subject

    with session_scope() as s:
        sub, _, _ = _setup(s, monkeypatch)
        rt = _retest_for(s, sub, s.scalar(select(Run)))
        planned = retest.start_retest_run(s, rt)
        s.commit()
        with session_scope() as other:
            if changed == "run":
                other.get(Run, planned.id).status = "running"
            else:
                other.get(Action, rt.action_id).subject_id = get_or_create_subject(
                    other, "Other"
                ).id

        def never_charge(*args):
            pytest.fail("stale run or foreign action was claimed")

        assert loop.advance_retest(s, rt, object(), sample=never_charge) == "running"


def test_another_worker_finishing_comparison_during_sampling_is_respected(monkeypatch):
    with session_scope() as s:
        sub, _, _ = _setup(s, monkeypatch)
        rt = _retest_for(s, sub, s.scalar(select(Run)))

        def finish(session, run, *args):
            run.status = "done"
            session.commit()
            # Another worker saw the durable completion and finished comparison first.
            with session_scope() as other:
                winner = other.get(type(rt), rt.id)
                winner.status = "done"
                winner.comparison = {"marker": "already compared"}

        monkeypatch.setattr(retest, "compare", lambda *a: pytest.fail("double comparison"))
        assert loop.advance_retest(s, rt, object(), sample=finish) == "done"
        assert rt.comparison == {"marker": "already compared"}


def test_disabled_prepub_never_authorizes_a_manual_or_resumed_claim(monkeypatch):
    with session_scope() as s:
        _, _, _, _, pre = queued(s, monkeypatch)
        monkeypatch.setenv("GEO_RETEST_API_BASELINE", "0")
        assert not loop.prepub_claim_valid(s, pre)
        assert (
            loop.process_due_retests(
                s, object(), prepub_only=True, sample=lambda *a: pytest.fail("charged")
            )
            == 0
        )
        assert pre.status == "planned"
        monkeypatch.setenv("GEO_RETEST_API_BASELINE", "1")
        assert loop.prepub_claim_valid(s, pre)


def test_daily_recovery_resumes_original_retest_only_once(monkeypatch):
    with session_scope() as s:
        sub, cfg, _ = _setup(s, monkeypatch)
        rt = _retest_for(s, sub, s.scalar(select(Run)))
        rt.due_at = datetime.now(UTC) - timedelta(days=1)
        s.commit()
        calls = []

        def resume(session, run, gateway, owner):
            calls.append(run.id)
            if len(calls) == 1:
                raise BudgetExceeded("今日估算费用已达上限")
            _sampler(set(), cfg)(session, run, gateway, owner)

        loop.process_due_retests(s, object(), sample=resume)
        run = s.get(Run, rt.run_id)
        assert (
            run.status == "planned" and rt.comparison["retry_after"] == run.snapshot["retry_after"]
        )
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        rt.comparison = {**rt.comparison, "retry_after": past}
        run.snapshot = {**run.snapshot, "retry_after": past}
        s.commit()
        loop.process_due_retests(s, object(), sample=resume)
        assert run.status == rt.status == "done"
        loop.process_due_retests(s, object(), sample=resume)
        assert calls == [run.id, run.id] and "waiting" not in rt.comparison
