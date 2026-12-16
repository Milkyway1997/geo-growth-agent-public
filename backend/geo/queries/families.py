"""问题族归并：同一底层客户需求的不同问法归为一族（6.3、8.4）。
由模型对整批问题分组，程序校验分组必须是完整划分（每题恰好一次）；失败则保持原状，不猜测。"""

from __future__ import annotations

import json

from geo.model_gateway.gateway import ModelGateway

PROMPT = (
    "下面是一批用户会向 AI 提的问题（带编号）。把表达同一个底层客户需求、答案基本可互相替代的问题归为一组；"
    "只是话题相近但需求不同的不要合并（例如“会员卡退卡规则”与“套餐里的修改次数”是不同需求）。"
    '只输出 JSON：{"groups": [[编号,...], ...]}，每个编号必须恰好出现一次，不要解释。\n'
)


def group_questions(gw: ModelGateway, prompts: list[str]) -> list[list[int]] | None:
    """返回编号分组；输出不是完整划分时返回 None。"""
    body = "\n".join(f"{i}. {p}" for i, p in enumerate(prompts))
    try:
        r = gw.chat(
            "extraction",
            [{"role": "user", "content": PROMPT + body}],
            max_tokens=2000,
            temperature=0,
        )
        txt = r.content or ""
        data = json.loads(txt[txt.index("{") : txt.rindex("}") + 1])
        groups = data["groups"]
        if not isinstance(groups, list) or any(
            not isinstance(group, list) or not group or any(type(i) is not int for i in group)
            for group in groups
        ):
            return None
    except Exception:  # noqa: BLE001
        return None
    flat = sorted(i for g in groups for i in g)
    return groups if flat == list(range(len(prompts))) else None
