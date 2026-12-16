"""平台拒答识别。拒答说明“问题设计不当/触发平台安全策略”，不是“品牌没被提到”：
指标里记为 unknown（原因 platform_refused），并反馈给出题算法换题。只认短回答里的明确拒答句式。"""

from __future__ import annotations

import re

REFUSAL = re.compile(
    r"(无法回答|换一?个话题|我们聊点别的|暂时无法(回答|提供)|无法(为你|为您)?提供(相关|这方面|该)?(信息|帮助)|"
    r"我不能回答|不便回答|涉及敏感|超出了我的回答范围)|"
    r"^(?:(?:i['’]m\s+)?sorry[,!.]?\s*(?:but\s+)?)?"
    r"i\s+(?:can(?:not|['’]t)|am unable to)\s+(?:answer (?:this|that|your) question|"
    r"(?:help|assist) with (?:this|that|your) request)[.!]?\s*$",
    re.IGNORECASE,
)
MAX_REFUSAL_LEN = 160  # 长回答里偶尔出现“无法提供具体电话”之类不算拒答


def is_refusal(text: str | None) -> bool:
    t = (text or "").strip()
    return bool(t) and len(t) <= MAX_REFUSAL_LEN and bool(REFUSAL.search(t))
