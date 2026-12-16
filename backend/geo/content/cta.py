"""渠道合规的到店/联系指引（CTA）。

负责人 2026-12-15：
- 不能只讲内容不给联系路径；要写清怎么找到/联系到本机构。
- 抖音严禁站外导流/联系方式：只写站内「评论区留言/私信」+ 门店地址，不写电话/微信/二维码/美团/高德等第三方平台名。
- 百家号/搜狐/微博等可写「在高德地图或美团搜索本机构」；仍不写电话/微信/二维码/外链。
- 所有平台都不写“本文含人工智能生成内容/由AI生成/事实依据为本机构提供”等 AI 自述；AI 声明只走平台控件。
"""

from __future__ import annotations

DEFAULT_CTA = "想了解档期或预约，欢迎在本账号留言或私信咨询。"


def _address(s, sub) -> str:
    from geo.subjects.service import active_knowledge

    cands = []
    for f in active_knowledge(s, sub.id):
        if f.category != "region":
            continue
        txt = (f.content or "").strip().strip("。")
        if not any(k in txt for k in ("号", "路", "街", "区", "市")):
            continue
        txt = txt.removeprefix("位于")
        if 6 <= len(txt) <= 80:
            cands.append(txt)
    if not cands:
        return ""
    return min(cands, key=len).rstrip("。") + "。"


def cta_for(s, sub, channel_key: str) -> str:
    from geo.publish.package import formats

    spec = formats().get(channel_key) or {}
    tpl = spec.get("cta") or DEFAULT_CTA
    search_name = (sub.profile or {}).get("cta_brand") or sub.name
    text = tpl.format(name=sub.name, search_name=search_name)
    if spec.get("cta_address", True):
        addr = _address(s, sub)
        if addr and "地址" not in text:
            text = text.rstrip("。") + f"；地址：{addr}"
    return text.strip()


def ensure_cta(body: str, cta: str) -> str:
    """把 CTA 补进正文：模型已写同义指引则不重复整段；缺地址则只补地址。"""
    body = (body or "").rstrip()
    if not cta:
        return body
    if cta in body:
        return body
    addr_part = ""
    if "地址：" in cta:
        addr_part = "地址：" + cta.split("地址：", 1)[1]
    cta_no_addr = cta
    if "；地址：" in cta:
        cta_no_addr = cta.split("；地址：", 1)[0].rstrip("。") + "。"
    if "高德地图" in cta or "美团" in cta:
        present = any(k in body for k in ("高德地图", "美团"))
    else:
        present = "私信" in body or "评论区" in body
    if present:
        if addr_part and "地址" not in body:
            return f"{body}\n\n{addr_part}"
        return body
    if "地址" in body and cta_no_addr != cta:
        return f"{body}\n\n{cta_no_addr}"
    return f"{body}\n\n{cta}"
