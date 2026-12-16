from geo.observations.reparse import reparse_citations
from geo.storage.db import session_scope
from geo.storage.models import SampleAttempt

from .test_closed_loop import _world, clean  # noqa: F401  （复用清库 fixture）


def test_reparse_fixes_old_parser_misses_and_is_idempotent():
    drawer = (
        "参考来源（3）\n1爱扒谱: 预算估算\naibapu.cn aibapu.cn\n"
        "2PhonicMind: Pricing | Software Finder\nsoftwarefinder.com softwarefinder.com\n"
        "3Audio Jam - AI for musicians\nAudio Jam audiojam.cn\n"
    )
    with session_scope() as s:
        _sub, _run, _cfg = _world(s)
        at = s.query(SampleAttempt).filter(SampleAttempt.acquisition_status == "complete").first()
        at.acquisition_status = "complete"
        at.citations = [
            {"rank": 1, "title": "爱扒谱", "domain": "aibapu.cn", "kind": "displayed_citation"}
        ]
        at.citations_complete = False
        at.evidence_refs = [{"kind": "sources_drawer", "text": drawer, "hrefs": []}]
        aid = at.id
    with session_scope() as s:
        dry = reparse_citations(s, apply=False)
        s.rollback()
    assert dry["became_complete"] == 1
    with session_scope() as s:
        assert s.get(SampleAttempt, aid).citations_complete is False  # 预览不写库
        rep = reparse_citations(s, apply=True)
    assert rep["n_changed"] == 1
    with session_scope() as s:
        at = s.get(SampleAttempt, aid)
        assert at.citations_complete is True and len(at.citations) == 3
        assert at.evidence_refs[-1]["kind"] == "citation_reparse"
        assert reparse_citations(s, apply=True)["n_changed"] == 0  # 幂等
