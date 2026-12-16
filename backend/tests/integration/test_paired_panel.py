"""Same revision, surface, configuration, connection and replicate, or unknown."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import event, select, text

from geo.learning.memory import learned_L, memory_summary
from geo.observations.executor import sample_records
from geo.observations.retest import compare, start_retest_run
from geo.planning.attribution import family_stats
from geo.storage.db import engine, session_scope
from geo.storage.models import PlannedSample, Retest
from geo.subjects.service import get_or_create_subject

from .test_api_track import _retest_for
from .test_closed_loop import _attempt, _world
from .test_learning_memory import _act, _mk_record


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(text("TRUNCATE subject, surface CASCADE"))


def test_read_queries_are_bounded_and_preserve_family_totals():
    with session_scope() as s:
        sub, run, _ = _world(s)
        s.commit()
        calls = []

        def count(*args):
            calls.append(1)

        event.listen(engine(), "before_cursor_execute", count)
        try:
            records = sample_records(s, run)
            first = len(calls)
            stats = family_stats(s, sub, [run])
            second = len(calls) - first
        finally:
            event.remove(engine(), "before_cursor_execute", count)
        assert len(records) == sum(f.known_n for f in stats.values()) == 30
        assert first <= 2 and second <= 4, (first, second)


def test_memory_is_subject_scoped_and_contaminated_legacy_rows_do_not_learn():
    with session_scope() as s:
        a = get_or_create_subject(s, "A")
        b = get_or_create_subject(s, "B")
        _mk_record(s, a, _act(s, a), room=12, imp=12)
        s.flush()
        assert memory_summary(s, b.id)["total_records"] == 0
        assert _act(s, b).factors["L_estimated"] is True
        assert learned_L(s, "local_consumer", "other", "content_gap", None)["source"] == "prior"
        rt = s.scalar(select(Retest).where(Retest.subject_id == a.id))
        rt.comparison = {"baseline_contaminated": True}
        s.flush()
        assert memory_summary(s, a.id)["total_records"] == 0
        assert _act(s, a, target="after").factors["L_estimated"] is True


def prepare(s):
    sub, base, cfg = _world(s)
    rt = _retest_for(s, sub, base)
    keys = [
        it["prompt_revision_id"] for it in base.snapshot["items"] if it["recommendation_eligible"]
    ]
    rt.prompt_revision_ids = keys[:2]
    rt.control_revision_ids = keys[2:4]
    run = start_retest_run(s, rt)
    samples = {}
    for ps in s.scalars(select(PlannedSample).where(PlannedSample.run_id == run.id)):
        ps.status = "done"
        at = _attempt(ps, cfg, True)
        s.add(at)
        samples[str(ps.prompt_revision_id)] = at
    run.status = "done"
    rt.due_at = datetime.now(UTC)
    s.flush()
    return rt, base, run, [samples[k] for k in keys[:4]]


@pytest.mark.parametrize(
    "reason", ["deviated", "truncated", "refusal", "model", "judge", "no_judgment"]
)
def test_excluded_on_either_side_uses_same_denominator_and_persists_exclusion(reason):
    with session_scope() as s:
        rt, _, _, attempts = prepare(s)
        at = attempts[0]
        if reason == "deviated":
            at.protocol_match = "deviated"
        elif reason == "truncated":
            at.text_complete = False
        elif reason == "refusal":
            at.response_kind = "refusal"
        elif reason == "model":
            at.observed_config = {"model": "different"}
        elif reason == "judge":
            at.judgment = {"judge_version": "new", "mention": True}
        else:
            at.judgment = {}
        out = compare(s, rt)
        assert out["baseline"]["known_n"] == out["retest"]["known_n"] == 1
        assert out["paired"]["paired_known"] == out["paired"]["improved"] == 1
        assert out["paired"]["unknown_pairs"] == 1
        s.commit()
        s.expire_all()
        assert rt.comparison["paired"] == out["paired"]
        assert rt.comparison["by_surface"]["qwen_web"]["control"]["paired_known"] == 2


def test_post_publication_reference_and_unscheduled_window_are_diagnostic_only():
    with session_scope() as s:
        rt, base, _, _ = prepare(s)
        base.purpose = "retest_base"
        result = compare(s, rt)
        assert result["learning_eligible"] is False
        assert "post_publication_reference" in result["learning_exclusions"]
        assert result["paired"]["improved"] == 2
        assert memory_summary(s, rt.subject_id)["total_records"] == 0


@pytest.mark.parametrize("overlap", [False, True])
def test_only_an_uncontaminated_d7_window_can_feed_both_planners(overlap):
    from datetime import timedelta

    from geo.planning.service import channel_memory
    from geo.storage.models import ContentItem, Publication, SampleAttempt

    with session_scope() as s:
        rt, base, _, _ = prepare(s)
        pubtime = datetime.now(UTC) - timedelta(days=7)
        item = ContentItem(subject_id=rt.subject_id, action_id=rt.action_id, status="published")
        s.add(item)
        s.flush()
        pub = Publication(
            item_id=item.id,
            target_key="douyin",
            slug="offline",
            verification="passed",
            remote_state="published",
            updated_at=pubtime,
            verified_at=pubtime + timedelta(days=2),
            remote_url="https://example.org/test",
        )
        s.add(pub)
        s.flush()
        rt.publication_id = pub.id
        base.created_at = pubtime - timedelta(days=1)
        for at in s.scalars(
            select(SampleAttempt).join(PlannedSample).where(PlannedSample.run_id == base.id)
        ):
            at.started_at = base.created_at
            at.ended_at = pubtime + timedelta(minutes=1) if overlap else base.created_at
        result = compare(s, rt)
        assert result["learning_eligible"] is (not overlap)
        assert memory_summary(s, rt.subject_id)["total_records"] == int(not overlap)
        assert result["by_surface"]["qwen_web"]["difference_in_changes"] == 0
        per, control = channel_memory(s, "local_consumer", rt.subject_id)
        if overlap:
            assert "baseline_after_publication" in result["learning_exclusions"]
            assert not per and control == (0, 0)
        else:
            assert per == {"douyin": (2, 2)} and control == (2, 2)
