from geo.seo.audit import PageInfo, analyze, parse_page

HTML = """<html lang="zh"><head><title>首页</title><meta name="description" content="摘要">
<link rel="canonical" href="https://x.com/"><script type="application/ld+json">{"@type":"LocalBusiness"}</script></head>
<body><h1>云弦谷</h1><a href="/s/">服务</a><a href="https://other.com/">外链</a>%s</body></html>"""


def test_parse_page_fields():
    p = parse_page("https://x.com/", "https://x.com/", 200, HTML % ("中" * 200), [])
    assert (
        p.title == "首页"
        and p.h1 == ["云弦谷"]
        and p.canonical == "https://x.com/"
        and p.lang == "zh"
    )
    assert (
        p.jsonld_types == ["LocalBusiness"]
        and p.internal_links == ["https://x.com/s/"]
        and p.word_count_zh >= 200
    )


def P(url, **kw):
    d = {
        "url": url,
        "final_url": url,
        "status": 200,
        "title": "t",
        "meta_description": "d",
        "h1": ["h"],
        "canonical": url,
        "lang": "zh",
        "jsonld_types": ["X"],
        "word_count_zh": 500,
    }
    d.update(kw)
    return PageInfo(**d)


def codes(fs):
    return {f.code for f in fs}


def test_findings_with_expected_outcome_not_all_200_indexable():
    root = "https://x.com/"
    a = P(root, internal_links=["https://x.com/old", "https://x.com/hidden"])
    old = P("https://x.com/old", status=301, redirects=["https://x.com/old [301]"], title=None)
    hidden = P("https://x.com/hidden", robots_meta="noindex")
    pages = {root: a, old.url: old, hidden.url: hidden}
    f = analyze(
        pages,
        [root],
        "User-agent: *\nAllow: /",
        root,
        expected={old.url: {"status": 301}, hidden.url: {"indexable": False}},
    )
    assert "unexpected_status" not in codes(f) and "unexpected_noindex" not in codes(
        f
    )  # 符合设计意图
    f2 = analyze(pages, [root], "User-agent: *\nAllow: /", root)
    assert {"unexpected_status", "unexpected_noindex"} <= codes(f2)  # 默认期望 200+可索引


def test_basic_issues_detected_with_evidence():
    root = "https://x.com/"
    a = P(
        root,
        title=None,
        meta_description=None,
        h1=[],
        canonical=None,
        jsonld_types=[],
        word_count_zh=20,
        internal_links=["https://x.com/b"],
    )
    b = P("https://x.com/b", title="重复", status=404)
    c = P("https://x.com/c", title="重复")
    f = analyze({root: a, b.url: b, c.url: c}, [], None, root)
    cs = codes(f)
    assert {
        "missing_title",
        "missing_description",
        "missing_h1",
        "thin_content",
        "unexpected_status",
        "no_sitemap",
        "no_robots_txt",
        "orphan_page",
        "no_structured_data",
    } <= cs
    assert next(x for x in f if x.code == "unexpected_status").evidence["status"] == 404
    assert all(x.url and x.observed for x in f)


def test_robots_blocks_all_high():
    f = analyze(
        {"https://x.com/": P("https://x.com/")},
        ["https://x.com/"],
        "User-agent: *\nDisallow: /",
        "https://x.com/",
    )
    assert any(x.code == "robots_blocks_all" and x.severity == "high" for x in f)


def test_jsonld_graph_recognized():
    html = '<html lang="zh"><head><title>t</title><script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"WebSite"},{"@type":["LocalBusiness","MusicStore"]}]}</script></head><body></body></html>'
    p = parse_page("https://x.com/", "https://x.com/", 200, html, [])
    assert p.jsonld_types == ["WebSite", "LocalBusiness", "MusicStore"]


def test_apex_to_www_redirect_not_duplicate_or_missing_from_sitemap():
    www = "https://www.x.com/"
    a = P("https://x.com", final_url=www, internal_links=[www])
    b = P(www, final_url=www)
    f = analyze({a.url: a, b.url: b}, [www], "User-agent: *\nAllow: /", www)
    assert not {"duplicate_title", "pages_not_in_sitemap"} & codes(f)


def test_sitemap_xml_soft_404_reported_with_declared_sitemap():
    root = "https://x.com/"
    f = analyze(
        {root: P(root)},
        [root],
        "Sitemap: https://x.com/sitemap-index.xml",
        root,
        sitemap_diag={
            "default_status": "html_soft_404",
            "declared": ["https://x.com/sitemap-index.xml"],
        },
    )
    s = next(x for x in f if x.code == "sitemap_xml_soft_404")
    assert s.severity == "medium" and s.evidence["declared"]


def test_sitewide_soft_404_reported():
    root = "https://x.com/"
    f = analyze(
        {root: P(root)},
        [root],
        "Sitemap: https://x.com/s.xml",
        root,
        sitemap_diag={"unknown_path_status": 200},
    )
    s = next(x for x in f if x.code == "sitewide_soft_404")
    assert s.severity == "high" and s.evidence["probe_status"] == 200
    assert "sitewide_soft_404" not in {
        x.code
        for x in analyze(
            {root: P(root)}, [root], "Sitemap: x", root, sitemap_diag={"unknown_path_status": 404}
        )
    }


def test_orphan_not_reported_when_crawl_truncated():
    root = "https://x.com/"
    a, b = P(root), P("https://x.com/b")
    assert "orphan_page" in codes(analyze({root: a, b.url: b}, [root], "x", root))
    assert "orphan_page" not in codes(
        analyze({root: a, b.url: b}, [root], "x", root, sitemap_diag={"truncated": True})
    )
