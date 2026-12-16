"""SEO 审计：页面设计意图（site_expectations）声明后，合法 noindex 不再误报为问题。"""

import pytest
from sqlalchemy import text

import geo.seo.service as SEO
from geo.seo.audit import PageInfo, analyze
from geo.storage.db import engine, session_scope
from geo.storage.models import Subject
from geo.subjects.service import get_or_create_subject


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(text("TRUNCATE site_audit, action, subject CASCADE"))


def _page(url, robots=None):
    return PageInfo(
        url=url,
        final_url=url,
        status=200,
        robots_meta=robots,
        title="标题",
        text_len=600,
        word_count_zh=320,
    )


def test_expected_indexable_false_suppresses_noindex_finding():
    u = "https://x.com/privacy"
    pages = {u: _page(u, robots="noindex")}
    out = analyze(pages, [], None, "https://x.com", expected={u: {"indexable": False}})
    assert not any(f.code == "unexpected_noindex" for f in out)
    out2 = analyze({u: _page(u, robots="noindex")}, [], None, "https://x.com")
    assert any(f.code == "unexpected_noindex" for f in out2)


def test_run_audit_uses_subject_site_expectations(monkeypatch):
    def fake_crawl(root, max_pages=25):
        u = "https://x.com/privacy"
        return {u: _page(u, robots="noindex")}, [], None, {}

    monkeypatch.setattr(SEO, "crawl", fake_crawl)
    with session_scope() as s:
        sub = get_or_create_subject(s, "对象", "https://x.com")
        sub.profile = {"site_expectations": {"https://x.com/privacy": {"indexable": False}}}
        s.commit()
        rec, _actions = SEO.run_audit(s, s.get(Subject, sub.id))
        assert not any(f["code"] == "unexpected_noindex" for f in rec.findings)
