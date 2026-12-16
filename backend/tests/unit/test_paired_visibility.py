from dataclasses import replace

from benchmarks.visibility import EXPECTED, current_panel, legacy_panel, samples
from geo.learning.pairing import contrast
from geo.metrics.core import non_brand_mention_rate, non_brand_recommendation_rate


def test_matched_experiment_and_legacy_ablation():
    assert current_panel() == EXPECTED
    assert legacy_panel()["cross"] == "improved"
    assert legacy_panel(True)["cross"] == "unknown"
    assert legacy_panel(True)["imbalanced"] == "improved"


def test_control_separation_and_multi_surface_summary():
    b, r = samples()
    data = contrast(b, r, {"normal", "drop"}, {"balanced"}, {"alpha", "beta"})
    assert data["paired"]["paired_known"] == 0
    assert data["by_surface"]["alpha"]["treated"]["paired_known"] == 2
    assert data["by_surface"]["alpha"]["difference_in_changes"] == -1
    assert data["by_surface"]["beta"]["difference_in_changes"] is None


def test_no_independence_assumption_across_variants_and_no_conditional_leak():
    row = samples()[0][0]
    rows = [replace(row, query_id=str(i), recommended=False, conditional=True) for i in range(5)]
    rows.append(replace(rows[0], protocol_match="deviated"))
    rows.append(replace(rows[0], data_origin="fixture"))
    assert non_brand_mention_rate(rows).interval is None
    m = non_brand_recommendation_rate(rows)
    assert m.conditional_n == m.known_n == 5 and m.unknown_n == 1
