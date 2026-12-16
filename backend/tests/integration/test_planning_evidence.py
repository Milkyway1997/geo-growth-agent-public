"""One live-publication policy for weekly capacity, experiments and learning."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from sqlalchemy import event, select

from geo.observations.retest import common_panel, pick_control
from geo.planning.loop import _can_advance, schedule_retests
from geo.planning.service import _capacity, _published_recently
from geo.publish.guard import check_publish_allowed, live_publication_filters
from geo.storage.db import engine, session_scope
from geo.storage.models import (
    ChannelAccount,
    ContentVersion,
    PromptRevision,
    Publication,
)
from geo.subjects.service import get_or_create_subject

from .test_closed_loop import _ready_content, _world, clean  # noqa: F401
from .test_learning_memory import _act


def setup(s):
    sub, run, _ = _world(s)
    account = ChannelAccount(
        subject_id=sub.id,
        channel_key="douyin",
        handle="example",
        role="secondary",
        declaration_status="not_required",
    )
    s.add(account)
    family = run.snapshot["items"][0]["family_id"]
    action = _act(s, sub, kind="publish_content", cluster="topic:" + family, target="douyin")
    it = _ready_content(s, action)
    pub = Publication(
        item_id=it.id,
        slug="pub",
        target_key="douyin",
        verification="passed",
        remote_state="published",
        remote_url="https://www.douyin.com/note/12345678",
        updated_at=datetime.now(UTC),
    )
    s.add(pub)
    s.flush()
    return sub, run, account, action, it, pub


@pytest.mark.parametrize(
    "declaration",
    [
        {"guard_violations": "migrated"},
        {"guard_violations": None},
        {"guard_violations": {}},
        {"guard_violations": ["min_gap"], "cadence_only": "true"},
        {"guard_violations": ["hard"]},
        {"guard_violations": ["main_account"], "cadence_only": True},
        {"guard_violations": ["min_gap:x", "main_account"], "cadence_only": True},
        {"guard_violations": [None], "cadence_only": True},
        {"guard_violations": ["min_gap_unknown"], "cadence_only": True},
        {"guard_violations": ["soft"], "cadence_only": True},
        {"guard_violations": [[]], "cadence_only": True},
        {"guard_violations": [["min_gap:x"]], "cadence_only": True},
    ],
)
def test_unknown_or_invalid_guards_do_not_contaminate_planning(declaration):
    with session_scope() as s:
        sub, _, _, _, _, pub = setup(s)
        pub.declaration = declaration
        s.flush()
        assert not s.scalar(select(Publication).where(*live_publication_filters()))
        assert not _published_recently(s, sub, 30)
        assert _capacity(s, sub)["douyin"]["capacity"] == 2
        assert schedule_retests(s, pub) == []


def test_revoked_receipt_stops_automatic_retest():
    with session_scope() as s:
        *_, pub = setup(s)
        d7, _ = schedule_retests(s, pub)
        assert _can_advance(s, d7)
        pub.verification = "failed"
        s.flush()
        assert not _can_advance(s, d7)


@pytest.mark.parametrize("what", ["action", "account", "version"])
def test_mismatched_publish_relationships_block_before_side_effect(what):
    with session_scope() as s:
        _, _, account, action, it, _ = setup(s)
        ver = s.scalar(select(ContentVersion).where(ContentVersion.item_id == it.id))
        other = get_or_create_subject(s, "Other")
        if what == "action":
            action.subject_id = other.id
            assert not _published_recently(s, other, 30)
        elif what == "account":
            account.subject_id = other.id
        else:
            ver.version += 1
        assert any(
            reason.startswith("evidence_mismatch")
            for reason in check_publish_allowed(s, it, ver, account, check_cadence=False)
        )


def test_lookup_cost_depends_on_panels_not_revision_or_channel_count():
    with session_scope() as s:
        sub, run, _, action, _, _ = setup(s)
        for key in ("xiaohongshu", "baijiahao", "tiktok", "instagram", "weibo", "x"):
            s.add(
                ChannelAccount(
                    subject_id=sub.id,
                    channel_key=key,
                    handle="example",
                    role="secondary",
                    declaration_status="not_required",
                )
            )
        pid = UUID(run.snapshot["items"][0]["prompt_revision_id"])
        action.evidence = [{"query": s.get(PromptRevision, pid).prompt}]
        s.commit()
        calls = []

        def count(*args):
            calls.append(1)

        event.listen(engine(), "before_cursor_execute", count)
        try:
            panel = common_panel(s, action, run)
            assert panel == [pid] and pick_control(s, run, panel)
            assert len(_capacity(s, sub)) == 7
        finally:
            event.remove(engine(), "before_cursor_execute", count)
        assert len(calls) <= 4, len(calls)


@pytest.mark.parametrize(
    ("used", "manual_limit", "expected"), [(0, None, 3), (1, None, 2), (1, 1, 1), (3, None, 0)]
)
def test_schedule_respects_remaining_subject_cap_across_channels(used, manual_limit, expected):
    from geo.planning.service import generate_plan

    with session_scope() as s:
        sub, _, _, _, it, pub = setup(s)
        if used == 0:
            pub.verification = "pending"
        for i, channel in enumerate(("weibo", "baijiahao", "sohu")):
            s.add(
                ChannelAccount(
                    subject_id=sub.id,
                    channel_key=channel,
                    handle=f"fixture-{i}",
                    role="secondary",
                    weekly_cap=6,
                    declaration_status="not_required",
                )
            )
            if i + 1 < used:
                s.add(
                    Publication(
                        item_id=it.id,
                        slug="example",
                        target_key=channel,
                        remote_state="published",
                        remote_url=f"https://example.invalid/{i}",
                        verification="passed",
                    )
                )
        s.flush()
        plan = generate_plan(s, sub, max_items=manual_limit)
        assert not plan.basis["account_missing"]
        assert len(plan.items) == expected
        assert plan.basis["subject_remaining"] == 3 - used


def test_monthly_report_never_dilutes_mentions_with_unknowns(monkeypatch):
    from geo.reports_monthly import build_monthly_report

    with session_scope() as s:
        sub, *_ = setup(s)
        monkeypatch.setattr(
            "geo.evaluation.competitors.share",
            lambda *a: {
                "competitors": [
                    {"name": "Fixture", "recommended": 1, "surfaces": [], "verified": False}
                ],
                "surfaces": {"qwen_web": {"own_mention": 1, "own_known": 1, "extracted": 2}},
            },
        )
        body = build_monthly_report(s, sub)
        assert "1/1（另 1 条未知）" in body


def test_legacy_cross_subject_questions_are_quarantined_from_samples():
    from geo.api.product import run_samples_detail
    from geo.observations.executor import sample_records
    from geo.storage.models import Query

    with session_scope() as s:
        _sub, run, _ = _world(s)
        other = get_or_create_subject(s, "Synthetic legacy")
        before = sample_records(s, run)
        assert len(before) == 30
        q = s.get(Query, UUID(before[0].query_id))
        q.subject_id = other.id
        s.commit()
        rows = sample_records(s, run)
        assert len(rows) == 29 and not any(r.query_id == str(q.id) for r in rows)
        assert len(run_samples_detail(run.id)) == 29
