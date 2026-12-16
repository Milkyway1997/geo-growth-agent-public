"""事实抽取：模型输出不可解析时必须显式失败，不能与“页面没有事实”同形。"""

import pytest

from geo.knowledge.extract import ExtractParseError, extract_facts
from geo.knowledge.site_reader import Page
from geo.model_gateway.gateway import ChatResult


class BadGW:
    def chat(self, *a, **k):
        return ChatResult(purpose="extraction", provider="t", model="m", content="not json")


class NotListGW:
    def chat(self, *a, **k):
        return ChatResult(
            purpose="extraction", provider="t", model="m", content='{"facts": "oops"}'
        )


PAGE = Page(url="https://x.com/a", title="t", text="正文内容" * 40)


def test_non_json_output_raises_parse_error():
    with pytest.raises(ExtractParseError):
        extract_facts(BadGW(), PAGE)


def test_facts_not_list_raises_parse_error():
    with pytest.raises(ExtractParseError):
        extract_facts(NotListGW(), PAGE)
