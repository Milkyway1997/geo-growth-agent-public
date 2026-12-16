"""Cross-subject references must never become visible text or outbound work."""

import pytest
from sqlalchemy import select

from geo.api import product
from geo.observations import executor, manual
from geo.observations.service import start_run
from geo.queries.service import build_recommendation, latest_family_ids
from geo.storage.db import session_scope
from geo.storage.models import (
    PlannedSample,
    PromptRevision,
    Query,
    QuerySetItem,
    SampleAttempt,
)
from geo.subjects.service import get_or_create_subject
from tests.integration.test_executor import JudgeGW, Sess, clean  # noqa: F401


def three_subjects(s):
    subjects, revisions = [], []
    for label in ("A", "B", "C"):
        sub = get_or_create_subject(s, f"测试录音棚 {label}", None, "北京")
        qs = build_recommendation(s, sub, JudgeGW())
        rev = s.scalar(
            select(PromptRevision)
            .join(QuerySetItem, QuerySetItem.prompt_revision_id == PromptRevision.id)
            .where(QuerySetItem.query_set_id == qs.id)
        )
        rev.prompt = f"合成隔离标记 {label}，录制独唱时如何挑选服务？"
        subjects.append(sub)
        revisions.append(rev)
    s.commit()
    return subjects, revisions


def test_manual_queue_blocks_foreign_revision_on_read_and_write(monkeypatch):
    with session_scope() as s:
        (a, b, c), (_, rb, rc) = three_subjects(s)
        run = manual.create_run(s, a, "doubao_manual", 3)
        units = s.scalars(select(PlannedSample).filter_by(run_id=run.id)).all()
        assert len(units) == 3
        units[0].prompt_revision_id, units[1].prompt_revision_id = rb.id, rc.id
        s.commit()
        assert {row["planned_id"] for row in manual.items(s, run)} == {str(units[2].id)}
        monkeypatch.setattr(executor, "_judge", lambda *_: pytest.fail("foreign judgment"))
        for unit in units[:2]:
            with pytest.raises(manual.ManualError, match="题单"):
                manual.record(s, None, run, unit.id, "合成回答原文用于边界测试", "", True, True)
        assert not s.scalar(select(SampleAttempt.id))
        assert len(manual.items(s, manual.create_run(s, b, "doubao_manual", 1))) == 1
        assert len(manual.items(s, manual.create_run(s, c, "doubao_manual", 1))) == 1


@pytest.mark.parametrize("bad_link", ["subject", "revision", "family", "snapshot"])
def test_mismatched_work_stops_before_sending(monkeypatch, bad_link):
    with session_scope() as s:
        (a, b, c), (_, rb, rc) = three_subjects(s)
        run = start_run(s, a, 1, 1)
        unit = s.scalar(select(PlannedSample).filter_by(run_id=run.id))
        if bad_link == "revision":
            unit.prompt_revision_id = rc.id
        elif bad_link == "family":
            q = s.get(Query, s.get(PromptRevision, unit.prompt_revision_id).query_id)
            q.family_id = s.get(Query, rb.query_id).family_id
        elif bad_link == "snapshot":
            run.query_set_id = start_run(s, c, 1, 1).query_set_id
        s.commit()
        monkeypatch.setattr(executor.registry, "observe", lambda *_: pytest.fail("foreign request"))
        stats = executor.run_samples(
            s, run, Sess("qwen"), JudgeGW(), b if bad_link == "subject" else a
        )
        assert stats["needs_user"] == "subject_mismatch"
        assert stats["attempts"] == 0 and unit.status == "planned"
        assert run.status == "needs_user" and not s.scalar(select(SampleAttempt.id))


def test_foreign_rows_do_not_enter_question_list_or_learning_panel():
    with session_scope() as s:
        (a, b, c), (ra, rb, rc) = three_subjects(s)
        link = s.scalar(select(QuerySetItem).filter_by(prompt_revision_id=ra.id))
        link.prompt_revision_id = rb.id
        family = s.get(Query, rb.query_id).family_id
        s.commit()
        assert str(rb.id) not in {
            x["prompt_revision_id"] for x in product.subject_queries(a.id)["items"]
        }
        assert str(family) not in latest_family_ids(s, a.id)
        for owner, rev in ((b, rb), (c, rc)):
            assert str(rev.id) in {
                x["prompt_revision_id"] for x in product.subject_queries(owner.id)["items"]
            }
