"""Fail closed on unknown or malformed verification, including package rewriting."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from geo.content import quality
from geo.content.generate import draft_content, semantic_check
from geo.publish.package import build_package
from geo.storage.db import session_scope
from geo.storage.models import ContentItem, ContentVersion
from geo.subjects.service import get_or_create_subject
from tests.content_helpers import GATE_OK

from .test_closed_loop import clean  # noqa: F401
from .test_draft_factors import ReviewGW, _action, _media

GOOD = {name: 4 for name in ("professional", "useful", "structure", "style", "images", "ad_tone")}


@pytest.mark.parametrize(
    "scores",
    [
        {"style": 5},
        {**GOOD, "bonus": 5},
        {**GOOD, "images": 6},
        {**GOOD, "useful": "5"},
        {**GOOD, "style": True},
        {**GOOD, "ad_tone": float("nan")},
        [5, 5, 5, 5, 5, 5],
    ],
)
def test_editor_rubric_requires_every_dimension_in_range(scores):
    gw = SimpleNamespace(
        chat=lambda *a, **kw: SimpleNamespace(content=json.dumps({"scores": scores}))
    )
    review = quality.editor_review(gw, "Nivo", "X", "Guide", "Title", "Body")
    assert review["ok"] is None
    assert not quality.quality_gate(review, True)["passed"]


@pytest.mark.parametrize(
    "answer",
    [
        "{}",
        '{"unsupported":null}',
        '{"unsupported":"false"}',
        '{"unsupported":[{}]}',
        '{"unsupported":[false]}',
        '{"unsupported":[]} extra {',
    ],
)
def test_invalid_verification_is_distinct_from_no_issues(answer):
    gw = SimpleNamespace(chat=lambda *a, **kw: SimpleNamespace(content=answer))
    result = semantic_check(gw, "Nivo", "Nivo has a grand piano.", [])
    assert result and result[0]["sentence"] is None


def test_draft_with_missing_verification_stays_blocked_even_after_cta():
    class Invalid(ReviewGW):
        def chat(self, purpose, messages, **kw):
            if "事实核对员" in messages[-1]["content"]:
                return SimpleNamespace(content="{}")
            return super().chat(purpose, messages, **kw)

    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室")
        _media(s, sub)
        item = draft_content(s, Invalid(GOOD), _action(s, sub, "bad-semantic"), sub)
        ver = s.scalar(select(ContentVersion).where(ContentVersion.item_id == item.id))
        assert item.status == "needs_revision"
        assert ver.check_report["semantic_ok"] is False
        assert "semantic_unavailable" in ver.check_report["quality_gate"]["reasons"]
        assert quality.publish_block("ready", ver.check_report)


def test_package_unknown_claim_check_never_returns_ok():
    class Gateway:
        def chat(self, purpose, messages, **kw):
            if purpose == "writing":
                return SimpleNamespace(
                    content=json.dumps(
                        {
                            "title": "Prepare a vocal demo",
                            "body": "Save a clean copy of your backing track before recording a vocal demo.",
                            "tags": [],
                        }
                    )
                )
            return SimpleNamespace(content="not a verdict")

    with session_scope() as s:
        sub = get_or_create_subject(s, "Nivo")
        item = ContentItem(subject_id=sub.id, status="ready", current_version=1)
        s.add(item)
        s.flush()
        ver = ContentVersion(
            item_id=item.id,
            version=1,
            title="Demo",
            body_html="<p>Prepare a vocal demo.</p>",
            check_report=GATE_OK,
        )
        s.add(ver)
        s.flush()
        pkg = build_package(s, Gateway(), ver, "x")
        assert not pkg["ok"]
        assert "semantic_unavailable" in {i["type"] for i in pkg["issues"]}, pkg


@pytest.mark.parametrize("passed", ["true", "false", 1, {}, None])
def test_stored_result_requires_explicit_boolean(passed):
    assert quality.publish_block("ready", {"quality_gate": {"passed": passed}})


def test_caption_cannot_pass_when_only_the_headline_is_unsupported():
    class Gateway:
        def chat(self, purpose, messages, **kw):
            headline = "Nivo has an orchestra"
            if purpose == "writing":
                obj = {
                    "title": headline,
                    "body": "Save a clean copy of your backing track before recording a vocal demo.",
                    "tags": [],
                }
            else:
                obj = {"unsupported": [{"sentence": headline, "about": "subject"}]}
            return SimpleNamespace(content=json.dumps(obj))

    with session_scope() as s:
        sub = get_or_create_subject(s, "Nivo")
        item = ContentItem(subject_id=sub.id, status="ready", current_version=1)
        s.add(item)
        s.flush()
        ver = ContentVersion(
            item_id=item.id,
            version=1,
            title="Demo",
            body_html="<p>Prepare a vocal demo.</p>",
            check_report=GATE_OK,
        )
        s.add(ver)
        s.flush()
        pkg = build_package(s, Gateway(), ver, "x")
        assert not pkg["ok"] and "unsupported_claim" in {i["type"] for i in pkg["issues"]}, pkg
