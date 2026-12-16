import pytest

from geo.metrics.core import (
    SampleRecord,
    non_brand_mention_rate,
    non_brand_recommendation_rate,
    sampling_coverage,
    wilson,
)


@pytest.mark.parametrize(
    "x,n,lo,hi", [(2, 20, 0.0279, 0.3010), (5, 20, 0.1119, 0.4687), (3, 8, 0.1368, 0.6943)]
)
def test_wilson_reference_values(x, n, lo, hi):
    a, b = wilson(x, n)
    assert round(a, 4) == lo and round(b, 4) == hi


def test_wilson_n0_is_na():
    assert wilson(0, 0) is None


def R(i, **kw):
    d = {
        "planned_id": f"p{i}",
        "family_id": f"f{i}",
        "query_id": f"q{i}",
        "surface_key": "qwen",
        "panel": "fixed",
        "intent_group": "recommendation",
        "recommendation_eligible": True,
        "mention": False,
        "recommended": False,
    }
    d.update(kw)
    return SampleRecord(**d)


def test_spec_example_10_planned_8_complete_3_mention():
    recs = [R(i, mention=i < 3) for i in range(8)]
    recs += [
        R(8, acquisition_status="failed", error="timeout", mention=None),
        R(9, acquisition_status="failed", error="timeout", mention=None),
    ]
    m = non_brand_mention_rate(recs)
    assert (m.eligible_n, m.known_n, m.unknown_n, m.positive_n) == (10, 8, 2, 3)
    assert m.rate == 0.375 and m.metric_coverage == 0.8 and m.rate != 0.3
    assert round(m.interval[0], 4) == 0.1368 and round(m.interval[1], 4) == 0.6943
    assert m.interval_method == "wilson" and m.unknown_reasons == {"failed:timeout": 2}
    assert sampling_coverage(recs, 10) == 0.8


def test_truncated_with_brand_visible_not_counted_positive():
    recs = [R(0, mention=True, text_complete=False), R(1, mention=False)]
    m = non_brand_mention_rate(recs)
    assert m.known_n == 1 and m.positive_n == 0 and m.unknown_reasons == {"text_truncated": 1}


def test_eligibility_fixed_before_answer_and_brand_excluded():
    recs = [
        R(0, intent_group="brand", recommendation_eligible=False, mention=True),
        R(1, intent_group="knowledge", recommendation_eligible=False, mention=False),
        R(2, recommended=False),
    ]
    assert non_brand_mention_rate(recs).eligible_n == 2  # 品牌核验题不进非品牌提及率
    r = non_brand_recommendation_rate(recs)
    assert r.eligible_n == 1 and r.not_applicable_n == 2  # 知识题不是未推荐的 0


def test_zero_denominator_is_na_not_zero():
    m = non_brand_mention_rate([R(0, acquisition_status="failed", mention=None)])
    assert m.rate is None and m.known_n == 0 and m.unknown_n == 1


def test_replicates_not_treated_as_independent():
    recs = [R(i // 2, planned_id=f"p{i}", mention=(i % 2 == 0)) for i in range(40)]  # 20 题×2 次
    m = non_brand_mention_rate(recs)
    assert (
        m.known_n == 40 and m.n_queries == 20 and m.interval_method == "cluster_bootstrap_by_family"
    )
    assert any("Wilson" in n for n in m.notes)


def test_deviated_protocol_and_fixture_excluded():
    recs = [
        R(0, protocol_match="deviated", mention=True),
        R(1, data_origin="fixture", mention=True),
        R(2, mention=True),
    ]
    m = non_brand_mention_rate(recs)
    assert m.eligible_n == 2 and m.known_n == 1 and m.unknown_reasons == {"protocol_deviated": 1}


def test_conditional_counted_separately_and_uncertain_is_unknown():
    recs = [
        R(0, recommended=False, conditional=True),  # 条件推荐：单列，不计 positive
        R(1, recommended=None),  # uncertain：未判读 → unknown
        R(2, recommended=True),
    ]
    m = non_brand_recommendation_rate(recs, scope="all")
    assert (
        m.eligible_n,
        m.known_n,
        m.unknown_n,
        m.positive_n,
        m.conditional_n,
    ) == (3, 2, 1, 1, 1)
    assert any("条件推荐" in n for n in m.notes)
