"""The difference between empty evidence and no usable model response."""

from types import SimpleNamespace

import pytest

from geo.knowledge.extract import ExtractParseError, extract_facts
from geo.knowledge.site_reader import Page


def _extract(content):
    gw = SimpleNamespace(chat=lambda *a, **kw: SimpleNamespace(content=content))
    return extract_facts(gw, Page("https://example.org/", "Guide", "Sample text."))


@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "{}",
        "null",
        "[{}]",
        '{"facts":[],"facts":[]}',
        '{"facts":[], "score":1e999}',
        '{"facts":[], "score":NaN}',
        '```json\n{"facts":[]}',
        'prefix {"facts":[]}',
        '{"facts":[]} trailing',
    ],
)
def test_failed_extraction_does_not_look_like_zero_facts(content):
    with pytest.raises(ExtractParseError):
        _extract(content)


@pytest.mark.parametrize("content", ['{"facts":[]}', '```JSON\n{"facts":[]}\n```'])
def test_explicit_empty_facts(content):
    assert _extract(content) == ([], 0)
