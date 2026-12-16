"""用模型从页面原文抽取业务事实。防编造：每条事实必须带来源原文引用，且引用必须真的出现在页面文本里，
对不上的丢弃；资料里没有的字段不出现（即“未知”），不补全。"""

from __future__ import annotations

import re

from pydantic import BaseModel, ValidationError

from geo.knowledge.site_reader import Page
from geo.model_gateway.gateway import ModelGateway
from geo.model_gateway.structured import read_result

CATEGORIES = [
    "service",
    "product",
    "region",
    "contact",
    "hours",
    "price",
    "case",
    "qualification",
    "audience",
    "brand",
    "other",
]

PROMPT = """你是资料整理员。下面是一个网页的原文。请只依据原文抽取关于该机构/对象的业务事实。
规则：
1. 只写原文明确出现的内容，不推断、不补全、不使用你已有的知识。原文没有的就不要写。
2. 每条事实必须附 quote：从原文逐字复制的一小段（10~120 字），能直接支持这条事实。
3. category 从 {cats} 中选。联系方式、价格、资质、案例只在原文有明确写法时才抽取。
4. 输出 JSON：{{"facts":[{{"category":"...","title":"...","content":"...","quote":"..."}}]}}，没有可抽取内容时 facts 为空数组。
网页地址：{url}
网页原文：
{text}"""


class ExtractParseError(Exception):
    """模型输出不是可解析的事实 JSON：与“页面确实没有事实”区分，调用方按失败处理。"""


class Fact(BaseModel):
    category: str
    title: str
    content: str
    quote: str


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def extract_facts(gw: ModelGateway, page: Page, max_chars: int = 9000) -> tuple[list[Fact], int]:
    """返回 (通过校验的事实, 被丢弃条数)。"""
    text = page.text[:max_chars]
    res = gw.chat(
        "extraction",
        [
            {
                "role": "user",
                "content": PROMPT.format(cats="/".join(CATEGORIES), url=page.url, text=text),
            }
        ],
        response_format={"type": "json_object"},
        temperature=0,
    )
    try:
        raw = read_result(res).get("facts")
        if not isinstance(raw, list):
            raise TypeError("facts 不是数组")
    except (ValueError, TypeError) as e:
        raise ExtractParseError(f"模型输出不可解析：{type(e).__name__}") from e
    src, kept, dropped = _norm(text), [], 0
    for item in raw:
        try:
            f = Fact.model_validate(item)
        except ValidationError:
            dropped += 1
            continue
        if f.category not in CATEGORIES:
            f.category = "other"
        if (
            not f.title.strip()
            or not f.content.strip()
            or len(_norm(f.quote)) < 6
            or _norm(f.quote) not in src
        ):
            dropped += 1  # 引用不在原文中：视为编造
            continue
        kept.append(f)
    return kept, dropped
