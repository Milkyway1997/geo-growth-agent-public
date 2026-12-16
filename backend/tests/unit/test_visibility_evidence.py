import pytest

from benchmarks.visibility import CASES, score
from geo.evaluation.competitor_taxonomy import alias_keys
from geo.evaluation.judge import find_mention, judge_answer
from geo.evaluation.refusal import is_refusal
from geo.learning.trace import content_key, match
from tests.unit.test_judge import GW


def test_bilingual_visible_brand_matches():
    assert len(CASES) == 5
    result = score(lambda sentence, name: find_mention(sentence, [name]))
    assert not result["errors"], result


@pytest.mark.parametrize(
    "invalid",
    [[], {"label": []}, {"label": "recommendation", "evidence": "I recommend Coast Studio."}],
)
def test_wrong_brand_or_bad_schema_does_not_prove_recommendation(invalid):
    j = judge_answer(
        GW([invalid]), "Q", "No data on Shore Studio. I recommend Coast Studio.", "Shore Studio", []
    )
    assert j.mention and j.recommended is None and j.rank is None


@pytest.mark.parametrize("rank", [True, -1, 0, 2, 1.1, "1"])
def test_rank_requires_a_matching_positive_integer_in_evidence(rank):
    ev = "1. Shore Studio for vocals"
    j = judge_answer(
        GW([{"label": "recommendation", "evidence": ev, "rank": rank}]), "Q", ev, "Shore Studio", []
    )
    assert j.mention and j.recommended and j.rank is None


def test_explicit_refusal_only():
    assert is_refusal("I'm sorry, but I can’t help with that request.")
    assert is_refusal("I cannot answer this question.")
    assert not is_refusal("I can't confirm pricing. Try Shore Studio.")
    assert not is_refusal("Shore Studio cannot answer your question over the phone.")


def test_english_competitor_names_do_not_share_a_common_word_as_alias():
    assert not alias_keys("North Star Studio") & alias_keys("North Blue Studio")
    assert not alias_keys("North Star Studio") & alias_keys("South Star Studio")


def test_distinct_posts_and_hosts_cannot_become_same_publication():
    title = "The best ten study tips"
    assert (
        match(
            "https://x.com/demo/status/123",
            title,
            {"url": "https://x.com/demo/status/456", "title": title},
        )
        is None
    )
    assert (
        match("https://example.co.uk/a", title, {"url": "https://another.co.uk/b", "title": title})
        is None
    )
    assert (
        content_key("https://other.example/path?u=https://www.douyin.com/note/1234567")
        != "dy:1234567"
    )
    assert content_key("https://notdouyin.com/note/1234567") != "dy:1234567"
    assert content_key("https://EXAMPLE.com/Article") != content_key("https://example.com/article")


def test_separate_multilingual_holdout():
    from benchmarks.visibility import holdout

    result = score(lambda sentence, name: find_mention(sentence, [name]), holdout())
    assert result["tp"] == 40 and result["tn"] == 44


@pytest.mark.parametrize("mode", ["duplicate", "refusal", "length", "tools"])
def test_no_positive_decision_from_incomplete_output(mode):
    from unittest.mock import Mock

    from geo.evaluation.competitors import InvalidEntityResponse, extract
    from geo.model_gateway.gateway import ChatResult, ToolCall

    gw = Mock()
    result = ChatResult(
        purpose="extraction",
        provider="mock",
        model="demo",
        provider_refusal=mode == "refusal",
        finish_reason="length" if mode == "length" else "stop",
    )
    if mode == "tools":
        result.tool_calls = [ToolCall(id="x", name="x", arguments="{}")]
    gw.chat.return_value = result
    prefix = '"label":"negative",' if mode == "duplicate" else ""
    result.content = (
        "{" + prefix + '"label":"recommendation","evidence":"I recommend Shore Studio."}'
    )
    j = judge_answer(gw, "Q", "I recommend Shore Studio.", "Shore Studio", [])
    assert j.mention and j.recommended is None
    prefix = '"entities":[],' if mode == "duplicate" else ""
    result.content = "{" + prefix + '"entities":[{"name":"Shore Studio","recommended":true}]}'
    with pytest.raises(InvalidEntityResponse):
        extract(gw, "Q", "I recommend Shore Studio.")
