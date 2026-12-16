"""Synthetic response fixtures only. Scope, limits and parser contracts."""

import socket

import httpx
import pytest

from geo.knowledge.site_reader import read_site
from geo.seo.audit import crawl, parse_page, sitemap_urls


def html(body):
    return httpx.Response(200, headers={"Content-Type": "text/html"}, text=body)


def test_redirect_requires_same_site_before_read():
    visited = []

    def serve(request):
        visited.append(request.url.host)
        if request.url.host == "fixture.test":
            return httpx.Response(301, headers={"Location": "https://other.test/"})
        return html("<p>Other site</p>")

    with httpx.Client(transport=httpx.MockTransport(serve), follow_redirects=True) as c:
        assert read_site("https://fixture.test/", client=c) == []
        assert not c.is_closed
    assert visited == ["fixture.test"]


def test_relative_paths_resolve_against_canonical_page():
    def serve(r):
        if r.url.path == "/":
            return httpx.Response(301, headers={"Location": "https://www.fixture.test/base/"})
        return html('<a href="details">More</a>') if r.url.path == "/base/" else html("ok")

    with httpx.Client(transport=httpx.MockTransport(serve), follow_redirects=True) as c:
        pages = read_site("https://fixture.test/", client=c, max_pages=2)
        assert [p.url for p in pages] == [
            "https://www.fixture.test/base/",
            "https://www.fixture.test/base/details",
        ]


def test_missing_pages_cannot_turn_one_read_into_unlimited_followups():
    visited = []

    def serve(r):
        visited.append(r.url.path)
        if r.url.path == "/":
            return html("".join(f'<a href="/p{i}">Details</a>' for i in range(80)))
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(serve)) as c:
        assert len(read_site("https://fixture.test/", max_pages=3, client=c)) == 1
    assert len(visited) <= 9


def test_sitemap_children_share_root_and_request_budget():
    visited = []

    def serve(r):
        visited.append(r.url)
        if r.url.path == "/robots.txt":
            return httpx.Response(200, text="Sitemap: https://fixture.test/s.xml")
        if r.url.path == "/s.xml":
            links = ["https://other.test/a.xml"] + [
                f"https://fixture.test/a{i}.xml" for i in range(80)
            ]
            index = (
                "<sitemapindex>"
                + "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in links)
                + "</sitemapindex>"
            )
            return httpx.Response(200, text=index)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(serve)) as c:
        _, _, diag = sitemap_urls(c, "https://fixture.test")
    assert all(u.host == "fixture.test" for u in visited)
    assert len(visited) <= 15
    assert diag["truncated"]


def test_malformed_structured_data_is_not_a_page_crash():
    data = '<script type="application/ld+json">{"@graph":null}</script>'
    page = parse_page("u", "u", 200, data, [])
    assert "INVALID_JSON" in page.jsonld_types


def test_robots_and_html_requests_release_responses():
    def serve(r):
        return html("<h1>offline</h1>") if r.url.path == "/" else httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(serve)) as c:
        pages, _, _, _ = crawl("https://fixture.test", client=c)
        assert len(pages) == 1
        assert not c.is_closed


def test_response_limit_and_automatic_redirect_settings():
    from geo.knowledge.public_http import fetch_page

    root = "https://fixture.test/"

    def serve(r):
        if r.url.path == "/":
            return httpx.Response(302, headers={"location": "/page"})
        return html("12345")

    with httpx.Client(transport=httpx.MockTransport(serve), follow_redirects=True) as c:
        with pytest.raises(httpx.HTTPError):
            fetch_page(c, root, root, max_bytes=4)
        result = fetch_page(c, root, root, max_bytes=5)
        assert result.text == "12345" and str(result.url) == root + "page"
        assert len(result.history) == 1


def test_transport_connects_to_validated_address_with_original_server_name(monkeypatch):
    from geo.knowledge.public_http import fetch_page, site_client

    seen = []

    def dispatch(self, request):
        seen.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        return html("ok")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", dispatch)
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **kw: [(None, None, None, None, ("1.1.1.1", 443))]
    )
    root = "https://fixture.test/"
    with site_client(None, "fixture") as c:
        r = fetch_page(c, root, root, max_bytes=100)
        assert str(r.url) == root
        assert seen == [("1.1.1.1", "fixture.test", "fixture.test")]
        monkeypatch.setattr(
            socket, "getaddrinfo", lambda *a, **kw: [(None, None, None, None, ("192.0.2.5", 443))]
        )
        with pytest.raises(httpx.HTTPError):
            fetch_page(c, root, root, max_bytes=100)
        assert len(seen) == 1
    assert c.is_closed


@pytest.mark.parametrize(
    "robots",
    [
        "User-agent: PreviewBot\nDisallow: /",
        "User-agent: *\nDisallow: /\nAllow: /docs/",
        "User-agent: PreviewBot\nAllow: /\nUser-Agent: *\nDisallow: /",
    ],
)
def test_one_group_or_exception_is_not_a_sitewide_ban(robots):
    from geo.seo.audit import analyze

    assert "robots_blocks_all" not in {
        f.code for f in analyze({}, [], robots, "https://fixture.test")
    }


@pytest.mark.parametrize("status", [403, 429, 500])
def test_unknown_sitemap_or_robots_is_not_absent(status):
    from geo.seo.audit import analyze

    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status))) as c:
        sm, robots, diag = sitemap_urls(c, "https://fixture.test/")
    codes = {f.code for f in analyze({}, sm, robots, "https://fixture.test/", sitemap_diag=diag)}
    assert not codes.intersection({"no_robots_txt", "no_sitemap"})
    assert "discovery_incomplete" in codes


def test_incomplete_sitemap_does_not_prove_missing_pages():
    from geo.seo.audit import analyze

    url = "https://fixture.test/"
    page = parse_page(url, url, 200, "ok", [])
    codes = {
        f.code
        for f in analyze({url: page}, [url + "other"], "", url, sitemap_diag={"truncated": True})
    }
    assert "pages_not_in_sitemap" not in codes
