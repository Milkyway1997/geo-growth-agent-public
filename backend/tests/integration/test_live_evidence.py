"""Synthetic monthly reports, matched citations and search results for two subjects."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event

from geo.api.product import list_content
from geo.learning.trace import content_key, trace, verified_publications
from geo.planning.sources import presence, source_breadth
from geo.reports_monthly import build_monthly_report
from geo.retrieval import search
from geo.storage.db import engine, session_scope
from geo.storage.models import (
    Action,
    Connection,
    ContentItem,
    ContentVersion,
    EffectRecord,
    PlannedSample,
    PromptRevision,
    Publication,
    Query,
    QueryFamily,
    QuerySet,
    Retest,
    RetrievalCheck,
    Run,
    SampleAttempt,
    StandardConfig,
    Surface,
)
from geo.subjects.service import get_or_create_subject

from .test_closed_loop import clean  # noqa: F401


def insert(s, row):
    s.add(row)
    s.flush()
    return row


def receipt(s, sub, key="douyin", **kwargs):
    a = insert(
        s,
        Action(
            subject_id=sub.id,
            fingerprint=uuid4().hex,
            kind="publish_content",
            target=key,
            cluster="fixture",
            title=f"Action-{key}",
            observation="",
            judgment="",
            done_criteria="",
            status="done",
        ),
    )
    item = insert(
        s, ContentItem(subject_id=sub.id, action_id=a.id, current_version=2, status="published")
    )
    for number, title in [(1, "Released version"), (2, "Private draft")]:
        insert(
            s,
            ContentVersion(
                item_id=item.id, version=number, title=title, body_html="<p>fixture</p>"
            ),
        )
    params = {
        "item_id": item.id,
        "target_key": key,
        "slug": uuid4().hex,
        "remote_url": f"https://example.invalid/{key}",
        "remote_state": "published",
        "verification": "passed",
        "published_version": 1,
        "updated_at": datetime.now(UTC) - timedelta(days=8),
    }
    return insert(s, Publication(**{**params, **kwargs})), a


def test_guard_blocks_test_pending_and_hard_violations_but_preserves_cadence():
    with session_scope() as s:
        sub = get_or_create_subject(s, "Synthetic")
        for key, options in [
            ("douyin", {"declaration": {"guard_violations": ["hard"]}}),
            ("weibo", {"verification": "failed"}),
            ("xiaohongshu", {"remote_state": "pending"}),
            ("test_cms", {}),
        ]:
            pub, _ = receipt(s, sub, key, **options)
            assert trace(s, pub).get("skipped") == "not_a_live_publication"
        good, _ = receipt(
            s,
            sub,
            "baijiahao",
            declaration={"guard_violations": ["min_gap:fixture"], "cadence_only": True},
        )
        assert search.own_index(s, sub)["pubs"] == {content_key(good.remote_url): str(good.id)}
        assert set(presence(s, sub)) == {"baijiahao"}
        assert {r["channel"] for r in source_breadth(s, sub)["channels"]} == {"baijiahao"}
        body = build_monthly_report(s, sub)
        assert "本期发布 1 篇，回读核对通过 1 篇" in body
        assert "https://example.invalid/douyin" not in body
        assert "https://example.invalid/test_cms" not in body


def retrieval(s, sid, pub, ts, url, batch, status="done", rank=1):
    hit = {"rank": rank, "url": url, "kind": "publication", "publication_id": str(pub.id)}
    return insert(
        s,
        RetrievalCheck(
            subject_id=sid,
            provider=search.PROVIDER,
            query="synthetic",
            status=status,
            batch=batch,
            created_at=ts,
            own=[hit, hit],
            results=[{"rank": rank, "url": url}],
        ),
    )


def test_search_revalidates_url_owner_time_and_unknown_batches():
    with session_scope() as s:
        sub = get_or_create_subject(s, "Retrieval")
        other = get_or_create_subject(s, "Other")
        pub, _ = receipt(s, sub, remote_url="https://www.douyin.com/note/123457")
        t = pub.updated_at
        retrieval(s, sub.id, pub, t - timedelta(seconds=1), pub.remote_url, "a")
        retrieval(
            s, sub.id, pub, t + timedelta(minutes=1), "https://www.douyin.com/note/123456", "a"
        )
        retrieval(
            s,
            sub.id,
            pub,
            t + timedelta(minutes=2),
            "https://www.douyin.com/note/123457?ref=x",
            "a",
            rank=7,
        )
        retrieval(s, sub.id, pub, t + timedelta(minutes=3), pub.remote_url, "a", status="failed")
        retrieval(s, other.id, pub, t + timedelta(minutes=1), pub.remote_url, "a")
        result = search.publication_presence(s, sub.id, pub)
        assert (
            result["families_checked"],
            result["families_in_candidates"],
            result["best_rank"],
        ) == (2, 1, 7)
        assert search.publication_presence(s, other.id, pub) is None
        assert not search.publication_presences(s, other.id, verified_publications(s, sub.id))
        out = search.summary(s, sub, "a")
        assert out["publications"][str(pub.id)] == {"families": 1, "best_rank": 7}
        assert out["families"]["positive_n"] == 1
        assert all(not row["own"] for row in out["by_family"] if row["status"] == "failed")
        retrieval(s, sub.id, pub, t + timedelta(days=1), pub.remote_url, "b", status="failed")
        assert search.publication_presence(s, sub.id, pub) is None
        pub.verification = "failed"
        s.flush()
        assert search.summary(s, sub, "a")["publications"] == {}


def test_manually_backfilled_post_does_not_reuse_pre_registration_search_checks():
    with session_scope() as s:
        sub = get_or_create_subject(s, "Registration")
        at = datetime.now(UTC) - timedelta(days=1)
        pub, _ = receipt(s, sub, declaration={"registered_at": at.isoformat()})
        retrieval(s, sub.id, pub, at - timedelta(seconds=1), pub.remote_url, "a")
        assert search.publication_presence(s, sub.id, pub) is None


def test_checks_before_delayed_verification_are_not_negative_or_positive_evidence():
    with session_scope() as s:
        sub = get_or_create_subject(s, "Delayed verification")
        at = datetime.now(UTC) - timedelta(days=1)
        earlier = at - timedelta(days=1)
        pub, _ = receipt(
            s,
            sub,
            verified_at=at,
            declaration={"registered_at": earlier.isoformat()},
        )
        retrieval(s, sub.id, pub, at - timedelta(seconds=1), pub.remote_url, "a")
        assert search.publication_presence(s, sub.id, pub) is None
        retrieval(s, sub.id, pub, at, pub.remote_url, "a")
        result = search.publication_presence(s, sub.id, pub)
        assert result["families_checked"] == result["families_in_candidates"] == 1


def test_unusable_result_links_are_rejected_before_classification():
    for candidate in ("https://[", "data:text/plain,fixture", "urn:example", "bare.invalid/link"):
        with pytest.raises(search.SearchError, match="URL"):
            search._normalize([{"url": candidate}])


def live_run(s, sub):
    qs = insert(s, QuerySet(subject_id=sub.id, version=1))
    return insert(
        s,
        Run(
            subject_id=sub.id,
            query_set_id=qs.id,
            purpose="operations",
            status="done",
            data_origin="live",
        ),
    )


def test_batch_trace_skips_unsupported_and_duplicate_answers_and_honors_cutoffs():
    with session_scope() as s:
        sub = get_or_create_subject(s, "Tracing")
        early, _ = receipt(s, sub)
        end = datetime.now(UTC) - timedelta(days=2)
        late, _ = receipt(s, sub, "weibo", updated_at=end - timedelta(days=1))
        run = live_run(s, sub)
        family = insert(s, QueryFamily(subject_id=sub.id, label="fixture"))
        q = insert(
            s,
            Query(
                subject_id=sub.id,
                family_id=family.id,
                keyword="q",
                intent="供应商发现",
                recommendation_eligible=True,
            ),
        )
        rev = insert(s, PromptRevision(query_id=q.id, revision=1, prompt="fixture"))
        sf = insert(s, Surface(key="fixture", name="Synthetic", track="consumer"))
        con = insert(s, Connection(surface_id=sf.id, account_label="fixture"))
        unsupported = insert(
            s, StandardConfig(surface_id=sf.id, revision=1, config={"citation_capability": "none"})
        )
        cfg = insert(s, StandardConfig(surface_id=sf.id, revision=2))

        def attempt(index, ts, config, url, **extra):
            ps = insert(
                s,
                PlannedSample(
                    run_id=run.id,
                    surface_id=sf.id,
                    connection_id=con.id,
                    standard_config_id=config.id,
                    prompt_revision_id=rev.id,
                    replicate_index=index,
                    panel="fixed",
                    status="done",
                ),
            )
            cite = {"kind": "displayed_citation", "url": url}
            return insert(
                s,
                SampleAttempt(
                    planned_sample_id=ps.id,
                    attempt_no=1,
                    is_valid=True,
                    acquisition_status="complete",
                    text_complete=True,
                    turn_finished=True,
                    protocol_match="matched",
                    started_at=ts,
                    citations_complete=True,
                    citations=[cite, cite],
                    **extra,
                ),
            )

        attempt(1, end - timedelta(hours=4), unsupported, early.remote_url)
        attempt(2, end - timedelta(days=2), cfg, early.remote_url)
        attempt(3, end - timedelta(days=2), cfg, late.remote_url)
        duplicate = attempt(4, end - timedelta(hours=3), cfg, late.remote_url)
        insert(
            s,
            SampleAttempt(
                planned_sample_id=duplicate.planned_sample_id,
                attempt_no=2,
                is_valid=True,
                acquisition_status="complete",
                text_complete=True,
                turn_finished=True,
                protocol_match="matched",
                started_at=duplicate.started_at,
                citations_complete=True,
                citations=duplicate.citations,
            ),
        )
        malformed = attempt(5, end - timedelta(hours=1), cfg, early.remote_url)
        malformed.citations = [
            {"kind": "displayed_citation", "domain": "other.invalid", "url": early.remote_url}
        ]
        attempt(6, end, cfg, late.remote_url)
        attempt(7, end - timedelta(hours=1), cfg, late.remote_url, response_kind="refusal")
        s.flush()
        first = trace(s, early)
        assert (first["answers_cited"], first["checked_complete"], first["checked_incomplete"]) == (
            1,
            4,
            1,
        )
        assert trace(s, late)["answers_cited"] == 2
        md = build_monthly_report(s, sub, now=end)
        assert md.count("是：1 条回答") == 2 and "是：2 条回答" not in md

        weak = attempt(8, end, cfg, "https://example.invalid/related")
        weak.citations = [{**weak.citations[0], "title": "Released version — related content"}]
        strong = attempt(9, end, cfg, early.remote_url)
        strong.citations = weak.citations + strong.citations
        s.flush()
        mixed = trace(s, early)
        assert mixed["answers_cited"] == 2 and mixed["title_candidates"] == 1
        assert mixed["first_seen_at"] == (end - timedelta(days=2)).isoformat()


def test_monthly_uses_published_version_and_only_eligible_scoped_retests():
    with session_scope() as s:
        sub = get_or_create_subject(s, "Month")
        other = get_or_create_subject(s, "Different")
        pub, a = receipt(s, sub)
        _, foreign = receipt(s, other, "foreign-secret")
        receipt(
            s,
            sub,
            "weibo",
            published_version=None,
            declaration={"published_title": "Receipt title"},
        )
        before = live_run(s, sub)
        after = insert(
            s,
            Run(
                subject_id=sub.id,
                query_set_id=before.query_set_id,
                purpose="retest",
                status="done",
                data_origin="live",
            ),
        )
        for n, (act, surface, eligible) in enumerate(
            [
                (a, "fixture_api", True),
                (a, "fixture_web", True),
                (a, "bad-surface", False),
                (foreign, "foreign", True),
            ]
        ):
            rt = insert(
                s,
                Retest(
                    subject_id=sub.id,
                    action_id=act.id,
                    publication_id=pub.id,
                    kind="d7",
                    baseline_run_id=before.id,
                    run_id=after.id,
                    status="done",
                    comparison={"surfaces": [surface], "learning_eligible": eligible},
                ),
            )
            insert(
                s,
                EffectRecord(
                    subject_id=sub.id,
                    retest_id=rt.id,
                    business_type="fixture",
                    action_kind=act.kind,
                    cluster="fixture",
                    channel=pub.target_key,
                    paired_known=5,
                    room_to_improve=3,
                    improved=n,
                    control_room=3,
                ),
            )
        report = build_monthly_report(s, sub)
        assert "Released version" in report and "Receipt title" in report
        assert "Private draft" not in report and "foreign-secret" not in report
        assert "fixture_api" in report and "fixture_web" in report and "bad-surface" not in report
        assert report.count("Action-douyin") == 2


def test_list_queries_do_not_grow_per_live_publication():
    with session_scope() as s:
        sub = get_or_create_subject(s, "Batch")
        sid = sub.id
        for n in range(12):
            receipt(s, sub, f"batch-{n}")
    statements = []

    def track(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement.split()[0])

    event.listen(engine(), "before_cursor_execute", track)
    try:
        items = list_content(sid)["items"]
    finally:
        event.remove(engine(), "before_cursor_execute", track)
    assert len(items) == 12 and len(statements) <= 8


def test_monthly_query_cost_is_constant_across_release_counts():
    with session_scope() as s:
        sub = get_or_create_subject(s, "Monthly batches")

        def query_count():
            statements = []

            def track(conn, cursor, statement, *args):
                if statement.lstrip().upper().startswith("SELECT"):
                    statements.append(statement)

            event.listen(engine(), "before_cursor_execute", track)
            try:
                body = build_monthly_report(s, sub)
            finally:
                event.remove(engine(), "before_cursor_execute", track)
            return body, len(statements)

        receipt(s, sub)
        _, baseline = query_count()
        for i in range(11):
            receipt(s, sub, f"batch-{i}")
        body, full = query_count()
        assert body.count("Released version") == 12
        assert full <= baseline
