"""Replays and downstream consumers must agree on the current evidence."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from geo.learning.memory import learned_L, memory_summary
from geo.observations.executor import refill_failed
from geo.observations.retest import compare
from geo.planning.service import channel_memory
from geo.storage.db import engine, session_scope
from geo.storage.models import (
    ContentItem,
    EffectRecord,
    PlannedSample,
    Publication,
    Retest,
    SampleAttempt,
)

from .test_paired_panel import prepare


@pytest.fixture(autouse=True)
def reset():
    with engine().begin() as c:
        c.execute(text("TRUNCATE subject, surface CASCADE"))


def panel(s):
    rt, base, run, attempts = prepare(s)
    when = datetime.now(UTC) - timedelta(days=7)
    item = ContentItem(subject_id=rt.subject_id, action_id=rt.action_id, status="published")
    s.add(item)
    s.flush()
    pub = Publication(
        item_id=item.id,
        target_key="douyin",
        slug="demo",
        verification="passed",
        remote_state="published",
        updated_at=when,
        verified_at=when,
        remote_url="https://example.org/test",
    )
    s.add(pub)
    s.flush()
    rt.publication_id = pub.id
    base.created_at = when - timedelta(days=1)
    for at in s.scalars(
        select(SampleAttempt).join(PlannedSample).where(PlannedSample.run_id == base.id)
    ):
        at.started_at = at.ended_at = base.created_at
    assert compare(s, rt)["learning_eligible"]
    return rt, base, run, attempts, pub


def test_recompute_replaces_counts_in_place():
    with session_scope() as s:
        rt, _, _, attempts, _ = panel(s)
        rid = s.scalar(select(EffectRecord.id))
        attempts[0].text_complete = False
        assert compare(s, rt)["paired"]["improved"] == 1
        s.commit()
        assert memory_summary(s, rt.subject_id)["groups"][0]["improved"] == 1
        assert list(s.scalars(select(EffectRecord.id))) == [rid]


@pytest.mark.parametrize("side", [1, 2])
def test_refill_does_not_silently_reactivate_an_old_comparison(side):
    with session_scope() as s:
        parts = panel(s)
        rt, run = parts[0], parts[side]
        sample = s.scalar(select(PlannedSample).where(PlannedSample.run_id == run.id))
        sample.status = "failed"
        s.flush()
        assert refill_failed(s, run) == 1
        run.status = "done"
        s.flush()
        assert memory_summary(s, rt.subject_id)["total_records"] == 0
        assert "run_refilled" in rt.comparison["learning_exclusions"]


@pytest.mark.parametrize("case", ["multi", "missing", "hard"])
def test_inactive_evidence_cannot_teach(case):
    with session_scope() as s:
        rt, _, _, _, pub = panel(s)
        if case == "hard":
            pub.declaration = {"guard_violations": ["account"]}
        else:
            rt.comparison = {**rt.comparison, "surfaces": [] if case == "missing" else ["a", "b"]}
        s.flush()
        assert memory_summary(s, rt.subject_id)["total_records"] == 0
        if case == "hard":
            assert not compare(s, rt)["learning_eligible"]


def second(s, rt, surface, channel):
    p = s.get(Publication, rt.publication_id)
    pub = Publication(
        item_id=p.item_id,
        target_key=channel,
        slug="other",
        remote_state="published",
        verification="passed",
        remote_url="https://example.org/other",
    )
    if channel != p.target_key:
        s.add(pub)
        s.flush()
    else:
        pub = p
    rt2 = Retest(
        subject_id=rt.subject_id,
        action_id=rt.action_id,
        kind="d7",
        status="done",
        baseline_run_id=rt.baseline_run_id,
        run_id=rt.run_id,
        publication_id=pub.id,
        comparison={**rt.comparison, "surfaces": [surface]},
    )
    s.add(rt2)
    s.flush()
    s.add(
        EffectRecord(
            retest_id=rt2.id,
            subject_id=rt.subject_id,
            business_type="local_consumer",
            action_kind="publish_content",
            cluster="topic:x",
            channel=channel,
            room_to_improve=5,
            paired_known=5,
            improved=0,
            control_room=4,
            control_improved=0,
        )
    )
    s.flush()


def test_group_and_fallback_respect_surface():
    with session_scope() as s:
        rt, *_ = panel(s)
        sid = rt.subject_id
        second(s, rt, "qwen_api", "douyin")
        groups = memory_summary(s, sid)["groups"]
        assert len(groups) == 2
        assert {(g["surface"], g["improved"]) for g in groups} == {("qwen_web", 2), ("qwen_api", 0)}
        args = (s, "local_consumer", "publish_content", "topic:x", "douyin")
        assert learned_L(*args, subject_id=sid)["L_estimated"]
        assert learned_L(*args, subject_id=sid, surface="qwen_web")["L_estimated"]
        assert learned_L(*args, subject_id=sid, surface="qwen_api")["room_to_improve"] == 5
        assert channel_memory(s, "local_consumer", sid, surface="qwen_web") == (
            {"douyin": (2, 2)},
            (2, 2),
        )


def test_keep_channels_matched_to_their_own_controls():
    with session_scope() as s:
        rt, *_ = panel(s)
        second(s, rt, "qwen_web", "weibo")
        per, control = channel_memory(s, "local_consumer", rt.subject_id)
        assert per == {"douyin": (2, 2), "weibo": (5, 0)}
        assert control == (0, 0)
        from geo.planning.service import _channel_effects

        assert _channel_effects(s, "local_consumer", rt.subject_id, "qwen_web") == {
            "douyin": (2, 2, 2, 2),
            "weibo": (5, 0, 4, 0),
        }
