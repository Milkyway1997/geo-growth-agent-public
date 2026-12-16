from sqlalchemy import event, select

from geo.queries import service
from geo.storage.db import engine, session_scope
from geo.storage.models import PromptRevision, Query, QuerySetItem, SampleAttempt
from geo.subjects.service import get_or_create_subject

from .test_closed_loop import _world
from .test_recommendation import GW, clean  # noqa: F401


def snapshot(s, qs):
    return {
        pid: fid
        for pid, fid in s.execute(
            select(PromptRevision.id, Query.family_id)
            .join(QuerySetItem, QuerySetItem.prompt_revision_id == PromptRevision.id)
            .join(Query, Query.id == PromptRevision.query_id)
            .where(QuerySetItem.query_set_id == qs.id)
        )
    }


def test_refresh_cannot_rewrite_historical_query_families(monkeypatch):
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", None, "北京")
        first = service.build_recommendation(s, sub, GW("a"))
        before = snapshot(s, first)
        assert len(set(before.values())) > 4
        monkeypatch.setattr(
            "geo.queries.families.group_questions", lambda gw, qs: [list(range(len(qs)))]
        )
        second = service.build_recommendation(s, sub, GW("b"))
        assert second.version == 2 and snapshot(s, first) == before


def test_prompt_identity_cannot_silently_swap_region_or_intent(monkeypatch):
    from geo.queries.ranking import Candidate

    with session_scope() as s:
        sub = get_or_create_subject(s, "Fixture")

        def build(region, intent):
            def offer(*args, **kwargs):
                return [
                    Candidate("room", "Which recording studio is nearby?", intent, region=region)
                ]

            monkeypatch.setattr(service, "customer_candidates", offer)
            qs = service.build_recommendation(s, sub, GW("x"), rebuild_fixed=True)
            (pid,) = snapshot(s, qs)
            return pid

        first = build("Lyon", "区域发现")
        other = build("Paris", "区域发现")
        intent = build("Lyon", "知识/信源")
        assert len({first, other, intent}) == 3
        assert first == build("Lyon", "区域发现")


def test_fixture_refusals_cannot_retire_a_real_fixed_prompt():
    with session_scope() as s:
        sub, run, _ = _world(s)
        run.data_origin = "fixture"
        s.scalars(select(SampleAttempt)).first().response_kind = "refusal"
        s.flush()
        assert service.refused_prompts(s, sub.id) == []


def test_generation_read_queries_are_batched():
    counts = []
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", None, "北京")
        for tag in ("a", "b", "c"):
            reads = []

            def observe(*args, reads=reads):
                if args[2].lstrip().startswith("SELECT"):
                    reads.append(args[2])

            event.listen(engine(), "before_cursor_execute", observe)
            try:
                service.build_recommendation(s, sub, GW(tag))
            finally:
                event.remove(engine(), "before_cursor_execute", observe)
            counts.append(len(reads))
    print("panel reads", counts)
    assert max(counts) < 25


def test_fully_rejected_rebuild_keeps_latest_usable_version(monkeypatch):
    import pytest

    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", None, "北京")
        first = service.build_recommendation(s, sub, GW("a"))
        before = snapshot(s, first)
        assert len(before) == 30
        monkeypatch.setattr(service, "customer_candidates", lambda *args, **kwargs: [])
        with pytest.raises(RuntimeError, match="无可用问题"):
            service.build_recommendation(s, sub, GW("b"), rebuild_fixed=True)
        assert service.latest_query_set(s, sub.id).id == first.id
        assert snapshot(s, first) == before
