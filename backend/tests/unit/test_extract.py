import json

import pytest

from geo.knowledge.extract import ExtractParseError, extract_facts
from geo.knowledge.site_reader import Page
from geo.model_gateway.gateway import ChatResult


class GW:
    def __init__(self, facts):
        self.facts = facts

    def chat(self, purpose, messages, **kw):
        return ChatResult(
            purpose=purpose, provider="t", model="m", content=json.dumps({"facts": self.facts})
        )


PAGE = Page("http://x/", "t", "我们位于北京丰台区样本街8号，提供个人录歌服务，24小时预约制。")


def test_fabricated_quote_dropped_real_kept():
    facts = [
        {
            "category": "region",
            "title": "地址",
            "content": "北京丰台区样本街8号",
            "quote": "我们位于北京丰台区样本街8号",
        },
        {
            "category": "qualification",
            "title": "资质",
            "content": "国家一级资质",
            "quote": "拥有国家一级录音资质认证",
        },
        {"category": "weird", "title": "时间", "content": "24小时预约", "quote": "24小时 预约制"},
    ]
    kept, dropped = extract_facts(GW(facts), PAGE)
    assert [f.title for f in kept] == ["地址", "时间"] and dropped == 1
    assert kept[1].category == "other"  # 未知类别归入 other


def test_bad_json_raises_parse_error_not_empty_facts():
    """历史行为是静默返回 0 条（与“页面没有事实”同形），已改为显式失败。"""

    class Bad:
        def chat(self, *a, **k):
            return ChatResult(purpose="x", provider="t", model="m", content="not json")

    with pytest.raises(ExtractParseError):
        extract_facts(Bad(), PAGE)
