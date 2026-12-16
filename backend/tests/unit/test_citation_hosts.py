"""Source collection must preserve an unknown list and reject invalid receipts."""

import pytest

from geo.observations.citations import hostname, is_own, normalize_citations
from geo.observations.manual import ManualError, parse_urls


@pytest.mark.parametrize(
    "link",
    [
        "bad receipt",
        "https://[broken",
        "https://user@example.org/p",
        "https://bad..example.org/p",
        "https://example.org:invalid/",
        "file://example.org/x",
    ],
)
def test_corrupt_link_must_not_be_silently_lost(link):
    with pytest.raises(ManualError):
        parse_urls(["https://source.example.org/review", link])


def test_url_and_domain_normalized_without_network():
    assert hostname("https://WWW.Example.org.:443/path") == "example.org"
    assert is_own("news.示例.测试", "https://示例.测试:443/path")
    assert not is_own("notexample.org", "https://www.example.org")
    assert not is_own("example.org.other.test", "example.org")
    assert parse_urls("  ") == []
    assert len(parse_urls("https://link.example.org/a https://link.example.org/a")) == 1
    links, complete = normalize_citations(
        [
            {"kind": "displayed_citation", "url": "https://www.Example.org:443/page"},
            {"kind": "search_candidate", "domain": "ignored.org"},
        ]
    )
    assert complete and len(links) == 1 and links[0]["domain"] == "example.org"
