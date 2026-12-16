"""Recompute only the mention needed for an exact cross-version pair."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from geo.learning.pairing import matched_panel
from geo.metrics.core import SampleRecord
from geo.model_gateway.usage import BudgetExceeded
from geo.observations import executor


def row(**changes):
    return replace(
        SampleRecord(
            "a",
            "f",
            "q",
            "sample_api",
            "fixed",
            "recommendation",
            True,
            prompt_revision_id="rev",
            mention=True,
            judge_version="judge-v1",
            answer_text="https://nivo.example",
            judgment={"note": "keep", "entities": ["sample"]},
        ),
        **changes,
    )


def project(a, b):
    from geo.learning.pairing import align_mentions

    left, right, stats = align_mentions([a], [b], {"rev"}, ["Nivo"])
    return left[0], right[0], stats


def test_no_rejudge_provider_or_mutation():
    a = row()
    b = row(planned_id="b", answer_text="Nivo has weekend hours.", judge_version="judge-v2")
    left, right, stats = project(a, b)
    assert stats["rejudged"] == stats["mention_changed"] == 1
    assert stats["judge_version"] == "judge-v2" and stats["model_calls"] == 0
    assert left.mention is False and right.mention is True
    assert matched_panel([left], [right], {"rev"}, "sample_api")["improved"] == 1
    assert a.mention is True and a.judge_version == "judge-v1"
    assert a.judgment == {"note": "keep", "entities": ["sample"]}


@pytest.mark.parametrize(
    "change",
    [
        {"protocol_match": "unknown"},
        {"refused": True},
        {"text_complete": False},
        {"mention": None},
        {"answer_text": " "},
        {"surface_key": "other"},
        {"config_id": "different"},
        {"judge_version": "unrecognized"},
        {"judgment": {"refused": True}},
        {"data_origin": "mock"},
    ],
)
def test_noncomparable_rows_never_become_known(change):
    left, right, stats = project(row(**change), row(planned_id="b", judge_version="judge-v2"))
    assert stats["rejudged"] == 0
    assert matched_panel([left], [right], {"rev"}, "sample_api")["paired_known"] == 0


def test_judgment_budget_keeps_original_for_resume(monkeypatch):
    session = Mock()
    ps = SimpleNamespace(status="running")
    attempt = SimpleNamespace(answer_text="Nivo", is_valid=False)
    monkeypatch.setattr(executor, "_judge", Mock(side_effect=BudgetExceeded("budget")))
    with pytest.raises(BudgetExceeded):
        executor._finish_judgment(session, ps, attempt, object(), "q", object())
    assert ps.status == "planned" and attempt.answer_text == "Nivo"
    assert attempt.error == "judge_failed:BudgetExceeded"
    monkeypatch.setattr(executor, "_judge", Mock(return_value={"mention": True}))
    assert executor._finish_judgment(session, ps, attempt, object(), "q", object())
    assert ps.status == "done" and attempt.is_valid and attempt.error is None
