"""The same question on two different products must not create a pooled outcome."""

import pytest
from sqlalchemy import event, select

from geo.api import product
from geo.channels.service import exposure
from geo.observations.executor import ensure_target, sample_records
from geo.observations.sources import source_gap
from geo.planning.attribution import attribution_report, family_stats
from geo.planning.sources import measured
from geo.queries.planning import plan_run
from geo.storage.db import engine, session_scope
from geo.storage.models import PlannedSample, QuerySet, Run, SampleAttempt
from geo.subjects.service import get_or_create_subject
from tests.integration.test_closed_loop import (
    _attempt,
    _world,
    clean,  # noqa: F401
)


def _both(s):
    sub, base, _ = _world(s)
    base.purpose = "retest"
    q = s.get(QuerySet, base.query_set_id)
    targets = [ensure_target(s, k)[1:] for k in ["qwen_web", "doubao_manual"]]
    ids = {
        ps.prompt_revision_id
        for ps in s.scalars(select(PlannedSample).filter_by(run_id=base.id, panel="fixed").limit(5))
    }
    ids.add(
        s.scalar(
            select(PlannedSample.prompt_revision_id)
            .filter_by(run_id=base.id, panel="exploration")
            .limit(1)
        )
    )
    run = plan_run(s, sub, q, targets, 1, only_revisions=ids)
    for ps in s.scalars(select(PlannedSample).filter_by(run_id=run.id)):
        first = ps.connection_id == targets[0][0].id
        domain = "douyin.com" if first else "dianping.com"
        ps.status = "done"
        s.add(_attempt(ps, targets[0 if first else 1][1], first, (domain,)))
    run.status = "done"
    s.commit()
    return sub, run


def test_multi_surface_run_produces_independent_rates_and_sources():
    with session_scope() as s:
        sub, run = _both(s)
        results = product.run_metrics(run.id)
        assert results["metrics"] == [] and set(results["by_surface"]) == {
            "qwen_web",
            "doubao_manual",
        }
        for report in (source_gap(s, run.id, sub), exposure(s, run.id, sub)):
            assert report["answers_checked"] == 0
            assert report["by_surface"]["doubao_manual"]["answers_checked"] == 6
            assert report["by_surface"]["qwen_web"]["answers_checked"] == 6
        sources = source_gap(s, run.id, sub, surface="qwen_web")
        assert [row["domain"] for row in sources["top_domains"]] == ["douyin.com"]
        sample = product.run_samples_detail(run.id)
        assert {x["surface"] for x in sample} == {"doubao_manual", "qwen_web"}


def test_trend_channels_use_the_selected_platform_and_fixed_panel():
    with session_scope() as s:
        sub, _ = _both(s)
        report = product.subject_trends(sub.id, surface="qwen_web")
        point = report["points"][0]
        assert point["channel_answers_checked"] == point["n_queries"] == 5
        assert [c["channel"] for c in point["channels"]] == ["douyin"]
        assert point["channels"][0]["answer_share"] == 1.0


def test_attribution_honors_surface_and_ignores_retest_panels():
    with session_scope() as s:
        sub, run = _both(s)
        assert measured(s, sub)["qwen_web"]["n"] == 6
        report = attribution_report(s, sub)
        assert report["answers_known"] == 6 and len(report["surfaces"]) == 2
        assert sum(f.known_n for f in family_stats(s, sub, [run]).values()) == 6
        for surface, hits in [("qwen_web", 6), ("doubao_manual", 0)]:
            fs = family_stats(s, sub, [run], surface=surface)
            assert sum(f.known_n for f in fs.values()) == 6
            assert sum(f.mention_n for f in fs.values()) == hits


@pytest.mark.parametrize(
    "why",
    [
        "not_live",
        "not_owned",
        "refused",
        "deviated",
        "incomplete",
        "protocol_missing",
        "no_capability",
        "bad_citation",
    ],
)
def test_bad_evidence_never_counts_as_checked(why):
    with session_scope() as s:
        sub, run, cfg = _world(s)
        if why == "not_live":
            run.data_origin = "fixture"
        if why == "not_owned":
            sub = get_or_create_subject(s, "Another workspace")
        if why == "no_capability":
            cfg.config = {**cfg.config, "citation_capability": "none"}
        for at in s.scalars(select(SampleAttempt)):
            if why == "refused":
                at.response_kind = "refusal"
            if why == "deviated":
                at.protocol_match = "deviated"
            if why == "protocol_missing":
                at.protocol_match = None
            if why == "incomplete":
                at.text_complete = False
            if why == "bad_citation":
                at.citations = [
                    {
                        "kind": "displayed_citation",
                        "url": "https://news.example.org/p",
                        "domain": "studio.example.org",
                    }
                ]
        s.commit()
        assert source_gap(s, run.id, sub)["answers_checked"] == 0
        assert exposure(s, run.id, sub)["answers_checked"] == 0
        assert not measured(s, sub)
        if why == "no_capability":
            metric = product.run_metrics(run.id)["metrics"][2]
            assert metric["eligible_n"] == 0 and metric["not_applicable_n"] == 30


def test_canonical_host_handles_path_port_case_and_label_boundary():
    with session_scope() as s:
        sub, run, _ = _world(
            s, domains_fn=lambda i: ("News.Studio.Example.org.:443", "notstudio.example.org")
        )
        sub.website = "https://www.Studio.Example.org:443/home?ref=a"
        s.flush()
        g = source_gap(s, run.id, sub)
        assert g["own_domain_cited_answers"] == 30
        assert {d["domain"]: d["own"] for d in g["top_domains"]} == {
            "news.studio.example.org": True,
            "notstudio.example.org": False,
        }
        assert sum(f.own_cited for f in family_stats(s, sub, [run]).values()) == 30


def test_duplicate_valid_attempts_do_not_inflate_numerators_or_denominators():
    with session_scope() as s:
        sub, run, cfg = _world(s)
        ps = s.scalar(select(PlannedSample))
        s.add(_attempt(ps, cfg, True, ("dianping.com",), n=2))
        s.flush()
        ex = exposure(s, run.id, sub)
        assert ex["answers_checked"] == 30 and ex["valid_attempts"] == 31
        assert ex["unknown_reasons"]["duplicate_valid"] == 1
        assert source_gap(s, run.id, sub)["answers_checked"] == 30


def test_detail_and_list_reads_bounded_by_query_count():
    with session_scope() as s:
        sub, run, _ = _world(s)
        for _ in range(12):
            s.add(
                Run(
                    subject_id=sub.id,
                    query_set_id=run.query_set_id,
                    purpose="monitor",
                    replicates=1,
                )
            )
        s.commit()
        hits = []

        def count(*args):
            hits.append(1)

        event.listen(engine(), "before_cursor_execute", count)
        try:
            assert len(product.run_samples_detail(run.id)) == 30
            detail = len(hits)
            assert len(product.list_runs(sub.id)) == 13
            listing = len(hits) - detail
            assert len(sample_records(s, run)) == 30
        finally:
            event.remove(engine(), "before_cursor_execute", count)
        assert detail <= 3 and listing <= 3, (detail, listing)


def test_site_coverage_differs_from_any_citation_and_exposes_missingness():
    with session_scope() as s:
        sub, run, _ = _world(
            s, domains_fn=lambda i: ("www.studio.example",) if i < 3 else ("other.example",)
        )
        ats = s.scalars(select(SampleAttempt)).all()
        for at in [x for x in ats if x.citations[0]["domain"] == "other.example"][:10]:
            at.citations_complete = False
        s.commit()
        metrics = {m["name"]: m for m in product.run_metrics(run.id)["metrics"]}
        any_link = metrics["answer_citation_coverage"]
        assert any_link["rate"] == 1 and any_link["known_n"] == 20
        own = metrics["own_site_citation_rate"]
        assert own["known_n"] == 20 and own["positive_n"] == 3
        assert own["missingness_bounds"] == pytest.approx((3 / 30, 13 / 30))
        sub.website = None
        s.commit()
        own = product.run_metrics(run.id)["metrics"][-1]
        assert own["rate"] is None and own["not_applicable_n"] == 30


def test_a_hit_on_one_platform_cannot_hide_a_gap_on_another():
    from geo.actions.service import actions_from_run, actions_from_sources
    from geo.storage.models import Action

    with session_scope() as s:
        sub, run = _both(s)
        actions_from_run(s, run, sub)
        actions_from_sources(s, run, sub)
        acts = s.scalars(select(Action).where(Action.kind == "publish_content")).all()
        assert acts and all(
            "doubao_manual" in a.observation and "qwen_web" not in a.observation for a in acts
        )
        sources = s.scalars(select(Action).where(Action.cluster == "source_presence")).all()
        assert {a.target for a in sources} == {"douyin.com", "dianping.com"}
        assert all("6 条" in a.observation for a in sources)
