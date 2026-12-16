from geo.metrics.core import SampleRecord, citation_coverage_rate, non_brand_mention_rate


def test_mention_and_citation_filter_the_requested_panel():
    rows = [
        SampleRecord(
            str(i),
            str(i),
            str(i),
            "studio",
            p,
            "recommendation",
            True,
            mention=i == 1,
            has_citation=i == 1,
            citations_complete=True,
        )
        for i, p in enumerate(["fixed", "exploration"])
    ]
    for metric in [citation_coverage_rate, non_brand_mention_rate]:
        assert metric(rows, "fixed").rate == 0 and metric(rows, "exploration").rate == 1
        assert metric(rows, "all").rate == 0.5
