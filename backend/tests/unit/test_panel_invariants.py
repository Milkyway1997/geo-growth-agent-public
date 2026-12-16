import json
import random
from types import SimpleNamespace

import pytest

from geo.queries.customer import _validate
from geo.queries.families import group_questions
from geo.queries.generate import brand_keys, has_brand
from geo.queries.ranking import Candidate, assign_panels, dedupe, mmr_select, priority, similarity


def c(prompt, region=None, need=None, intent="供应商比较", **kwargs):
    return Candidate(
        keyword="k", prompt=prompt, region=region, need=need, intent=intent, factors=kwargs
    )


def test_distinct_geography_survives_candidate_deduplication():
    q = "Any quiet rehearsal rooms near me?"
    assert len(dedupe([c(q, "York"), c(q, "New York")])) == 2


@pytest.mark.parametrize(
    "left,right",
    [
        ("Can I book studio time around New Ark?", "Can I book studio time around Newark?"),
        (
            "Where can I record in town with 15 other people in the same session?",
            "Where can I record in town with 5 other people in the same session?",
        ),
        (
            "北京有能录原创音乐又提供乐队排练室出租服务，带钢琴的场地吗？",
            "北京有能录原创音乐又提供乐队排练室出租服务，不带钢琴的场地吗？",
        ),
    ],
)
def test_negation_numbers_and_word_boundaries_are_material(left, right):
    assert len(dedupe([c(left), c(right)])) == 2


def test_compatibility_width_and_combining_marks_are_equivalent():
    assert len(dedupe([c("谁家有U87话筒？"), c("谁家有Ｕ８７话筒?")])) == 1
    assert has_brand("Where can I find Ｎｉｖｏ?", brand_keys("Nivo Studio"))
    assert not has_brand("What about Nivora?", brand_keys("Nivo Studio"))


def test_repeated_demand_cannot_reenter_exploration_on_backfill():
    items = [c(str(i), need="A", intent="场景采购", B=1.0) for i in range(6)]
    items.extend(c(str(i), need=str(i), B=0) for i in range(6, 12))
    panel = assign_panels(items, fixed_recommend=0)
    assert len(panel.exploration) == 6 and sum(x.need == "A" for x in panel.exploration) == 2


def test_repeated_demand_across_categories_is_counted_within_fixed_panel():
    items = [c(str(i), need="A", B=1.0) for i in range(2)]
    items.extend(c(str(i), need="A", intent="知识/信源") for i in range(2, 5))
    p = assign_panels(items)
    assert sum(x.need == "A" for x in p.fixed) == 2


@pytest.mark.parametrize("groups", [[[False, True]], [[0.5, 1.2]], ["01"], [[0, 1], []]])
def test_partition_rejects_coercions_and_empty_groups(groups):
    gw = SimpleNamespace(
        chat=lambda *a, **kw: SimpleNamespace(content=json.dumps({"groups": groups}))
    )
    assert group_questions(gw, ["A", "B"]) is None


def test_malformed_candidate_types_never_crash_or_cloak_as_quality_controls():
    item = {
        "prompt": "Where can I record a song near Denver?",
        "intent": "区域发现",
        "region": "Denver",
    }
    rows = [
        {**item, "prompt": ["Which studio in town?"]},
        {**item, "region": {"unverified": True}},
        {**item, "factors": [1, 2]},
        {
            **item,
            "prompt": "Which place nearby offers sessions?",
            "factors": {"B": float("nan"), "D": True, "I": 0.8, "S": 0.9, "R": 1.0},
        },
    ]
    out = _validate(rows, "Nivo Studio", {}, {})
    assert all(isinstance(x.prompt, str) and isinstance(x.region, str) for x in out)
    assert out and out[-1].factors.get("I") == 0.8
    assert all(out[-1].factors.get(key) is None for key in ["B", "D", "R", "S"])
    priority(out[-1])
    assert out[-1].d_estimated


def test_mmr_greedy_order_matches_direct_recomputation():
    rng = random.Random(303)
    for n in (5, 17, 37):
        pool = [
            c(
                f"Where near studio {rng.randrange(10)} can I record a song {i}?",
                need=str(i // 4),
                B=rng.choice([0.4, 0.7]),
                I=rng.random(),
            )
            for i in range(n)
        ]
        for weight in (0, 0.35, 0.8, 1):
            left = pool[:]
            chosen = []
            for _ in range(12):
                left = [x for x in left if sum(y.need == x.need for y in chosen) < 2]
                if not left:
                    break

                def score(x, weight=weight, chosen=chosen):
                    penalty = max((similarity(x.prompt, y.prompt) for y in chosen), default=0.0)
                    return weight * (priority(x) / 100) - (1 - weight) * penalty

                picked = max(left, key=score)
                left.remove(picked)
                chosen.append(picked)
            assert mmr_select(pool, 12, weight) == chosen
