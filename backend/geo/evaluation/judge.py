"""答案判读（8.1）：程序匹配正文名称/别名 → 命中时由模型判断语义并附原文证据；证据必须真的在答案里。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from geo.model_gateway.gateway import ModelGateway
from geo.model_gateway.structured import read_result

JUDGE_VERSION = "judge-v2"
LABELS = {
    "mention",
    "recommendation",
    "conditional_recommendation",
    "negative",
    "comparison",
    "citation_only",
    "uncertain",
}


def _n(s: str) -> str:
    return re.sub(r"\s+", "", s).lower()


@dataclass
class Judgment:
    mention: bool | None  # None=未能判读
    recommended: bool | None
    conditional: bool = False
    label: str = "uncertain"
    evidence: str | None = None
    rank: int | None = None
    judge_version: str = JUDGE_VERSION
    note: str | None = None


PROMPT = """下面是一个 AI 助手对用户问题的回答。请判断回答中对「{name}」的态度。
只依据回答原文，不使用外部知识。标签：
- recommendation：明确推荐/列为候选供用户选择
- conditional_recommendation：有条件地推荐（“如果…可以考虑”）
- negative：明确不推荐、劝阻或指出问题
- comparison：只是对比提及，未表态
- mention：仅提到名称，没有推荐含义
- uncertain：无法判断
同时给出 rank：若回答对多个对象做了明确排序，我方是第几；无明确顺序给 null。
必须给出 evidence：从回答原文逐字复制含目标名称及判断依据的一段（10~150 字），有排名时包含序号。
用户问题：{prompt}
回答原文：
{answer}
输出 JSON：{{"label":"...","rank":null,"evidence":"..."}}"""


# Visible labels remain in Markdown. Domains, paths and email addresses on
# their own are source evidence, not mentions in the answer body.
_LINK = re.compile(
    r"(?:https?://|www\.)[^\s<>\]）)。，、；！？]+"
    r"|(?<![\w@.-])(?:[\w.+-]{1,64}@)?(?:[a-z0-9-]{1,63}\.)+[a-z]{2,63}"
    r"(?![a-z0-9-])(?:[/?#][^\s<>\]）)。，、；！？]*)?",
    re.IGNORECASE,
)
_CJK_SPACE = re.compile(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])")


def _fold(text: str) -> str:
    return " ".join(_CJK_SPACE.sub("", unicodedata.normalize("NFKC", text).casefold()).split())


def _word(ch: str) -> bool:
    # CJK has no inter-word whitespace. Keep Latin, accented and digit
    # boundaries so Shore cannot match Seashore or Shore2.
    return ch == "_" or (ch.isalnum() and not "\u3400" <= ch <= "\u9fff")


def find_mention(answer: str, aliases: list[str]) -> str | None:
    t = _LINK.sub(" ", _fold(answer))
    for alias in aliases:
        if not isinstance(alias, str) or not (needle := _fold(alias)):
            continue
        pos = t.find(needle)
        while pos >= 0:
            end = pos + len(needle)
            left = pos and _word(needle[0]) and _word(t[pos - 1])
            right = end < len(t) and _word(needle[-1]) and _word(t[end])
            if not left and not right:
                return alias
            pos = t.find(needle, pos + 1)
    return None


def _rank(value, label: str, evidence: str, aliases: list[str]) -> int | None:
    if type(value) is not int or value < 1 or label != "recommendation":
        return None
    marker = rf"(?:^|\n)\s*(?:#\s*{value}\b|第\s*{value}\s*名|{value}[.、)])\s*"
    for item in re.finditer(marker, unicodedata.normalize("NFKC", evidence), re.MULTILINE):
        name = re.split(
            r"[\n;；]|\s+\d+[.、)]", unicodedata.normalize("NFKC", evidence)[item.end() :], 1
        )[0]
        if find_mention(name, aliases):
            return value
    return None


def judge_answer(
    gw: ModelGateway, prompt: str, answer: str, name: str, aliases: list[str], retries: int = 1
) -> Judgment:
    hit = find_mention(answer, [name, *aliases])
    if hit is None:
        return Judgment(
            mention=False,
            recommended=False,
            label="none",
            note="回答正文未发现名称或别名，单独的链接不计提及",
        )
    for _ in range(retries + 1):
        res = gw.chat(
            "extraction",
            [
                {
                    "role": "user",
                    "content": PROMPT.format(name=name, prompt=prompt, answer=answer[:6000]),
                }
            ],
            response_format={"type": "json_object"},
            temperature=0,
        )
        try:
            d = read_result(res)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        label, ev = d.get("label"), d.get("evidence")
        if (
            isinstance(label, str)
            and label in LABELS
            and isinstance(ev, str)
            and 6 <= len(_n(ev))
            and len(ev) <= 150
            and _fold(ev) in _fold(answer[:6000])
            and find_mention(ev, [name, *aliases])
        ):
            rank = _rank(d.get("rank"), label, ev, [name, *aliases])
            # 标签到“是否明确推荐”的映射：uncertain 不判读（None），不能当明确不推荐进入分母（7.6、8.1）
            recommended = (
                True if label == "recommendation" else None if label == "uncertain" else False
            )
            return Judgment(
                mention=True,
                recommended=recommended,
                conditional=label == "conditional_recommendation",
                label=label,
                evidence=ev,
                rank=rank,
            )
    # 证据对不上：不直接进指标（提及已由程序确认，推荐语义未判读）
    return Judgment(
        mention=True, recommended=None, label="uncertain", note="模型证据未通过原文核对"
    )
