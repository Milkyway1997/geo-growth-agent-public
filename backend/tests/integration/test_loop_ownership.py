"""Only linked evidence owned by the selected subject may be read or learned."""

import pytest
from sqlalchemy import event, select

from geo.api.product import loop_status
from geo.learning.memory import memory_summary
from geo.observations.retest import compare, start_retest_run
from geo.queries.planning import plan_run
from geo.storage.db import engine, session_scope
from geo.storage.models import ContentItem, EffectRecord, Publication, QuerySet, Retest
from geo.subjects.service import get_or_create_subject
from tests.integration.test_learning_memory import _act
from tests.integration.test_paired_panel import (
    clean,  # noqa: F401
    prepare,
)


def test_loop_shows_exclusion_and_per_surface_changes_without_n_plus_one():
    with session_scope() as s:
        rt, _, _, _ = prepare(s)
        sid = rt.subject_id
        result = compare(s, rt)
        for _ in range(20):
            s.add(Retest(subject_id=sid, action_id=rt.action_id, kind="scheduled"))
        s.commit()
    hits = []

    def count(*a):
        hits.append(1)

    event.listen(engine(), "before_cursor_execute", count)
    try:
        rows = loop_status(sid)["retests"]
    finally:
        event.remove(engine(), "before_cursor_execute", count)
    assert len(rows) == 21 and len(hits) <= 3, len(hits)
    row = next(r for r in rows if r["retest_id"] == str(rt.id))
    assert (
        row["learning_eligible"] is False
        and row["learning_exclusions"] == result["learning_exclusions"]
    )
    assert row["by_surface"] == result["by_surface"]


@pytest.mark.parametrize("link", ["action", "publication", "effect", "baseline", "after"])
def test_legacy_cross_links_are_never_displayed_or_eligible(link):
    with session_scope() as s:
        rt, base, after, _ = prepare(s)
        sid = rt.subject_id
        other = get_or_create_subject(s, "Different workspace")
        action = _act(s, other)
        item = ContentItem(subject_id=other.id, action_id=action.id, status="published")
        s.add(item)
        s.flush()
        pub = Publication(
            item_id=item.id,
            target_key="x",
            slug="other",
            remote_url="https://example.org/other",
            verification="passed",
            remote_state="published",
        )
        s.add(pub)
        s.flush()
        compare(s, rt)
        # Simulate imported stale eligibility metadata before link correction.
        rt.comparison = {"learning_eligible": True, "surfaces": ["x"], "by_surface": {"x": {}}}
        effect = s.scalar(select(EffectRecord).filter_by(retest_id=rt.id))
        if link == "action":
            rt.action_id = action.id
        elif link == "publication":
            rt.publication_id = pub.id
        elif link == "baseline":
            base.subject_id = other.id
        elif link == "after":
            after.subject_id = other.id
        else:
            effect.subject_id = other.id
        s.commit()
        rows = loop_status(sid)["retests"]
        assert len(rows) == 1
        row = rows[0]
        assert row["paired"] is None and not row["learning_eligible"]
        assert "subject_mismatch" in row["learning_exclusions"]
        assert row["by_surface"] == {}
        if link == "publication":
            assert row["url"] is None
        if link == "action":
            assert row["action"] is None
        if link == "baseline":
            assert row["baseline_status"] is None
        assert memory_summary(s, sid)["total_records"] == 0


def test_plan_and_retest_cannot_relabel_another_subjects_panel():
    with session_scope() as s:
        rt, base, _, _ = prepare(s)
        other = get_or_create_subject(s, "Different workspace")
        qs = s.get(QuerySet, base.query_set_id)
        with pytest.raises(ValueError, match="subject"):
            plan_run(s, other, qs, [], only_revisions=set())
        rt.subject_id = other.id
        with pytest.raises(ValueError, match="subject"):
            start_retest_run(s, rt)
