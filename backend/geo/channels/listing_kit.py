"""条目资料包（listing-kit-v1）：把“认领/新建/核对 某地图·目录·百科条目”的行动变成可直接照填的资料。

条目来源按平台统计，结合实际样本核对。
这些条目由真人去平台认领/纠错；各平台写法一致（名称、地址、电话、营业时间）是地图/目录被正确收录与互相印证的前提。

两部分：
1. 标准写法（确定性，只取资料原文，出现次数最多的写法为准；资料里没有就是“未知”，不猜）：
   名称、地址（+位置说明）、电话（带用途标签）、邮箱、官网、营业时间。
2. 文案（模型写，系统核对）：类目词、服务清单、一句话简介、条目简介、客户搜索词。
   禁止价格、联系方式（单独字段）、绝对化用语、资料里没有的数字；简介做一次定性陈述核对，不支持的句子删除。
已登记的条目逐个与标准写法比对，不一致的列为“需纠错”。资料包不写入任何平台（由真人填写）。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from geo.channels.registry import business_type, load
from geo.content.generate import FORMAT_TOKENS, NUM, _facts_block, semantic_check, unresolved_claims
from geo.content.media import asset_out, assets
from geo.content.quality import CONTACT, PRICE, SENSITIVE
from geo.model_gateway.gateway import ModelGateway
from geo.model_gateway.structured import read_result
from geo.publish.package import ABS
from geo.storage.models import ChannelListing, KnowledgeItem, Subject
from geo.subjects.service import active_knowledge

KIT_VERSION = "listing-kit-v1"

_ADDR_FULL = re.compile(
    r"((?:北京|上海|天津|重庆)市?|[一-龥]{2,6}(?:省|自治区)[一-龥]{2,6}市|[一-龥]{2,6}市)?"
    r"[一-龥]{1,6}(?:区|县)[一-龥\d]{1,20}?(?:路|街|道|巷|胡同|大街)[一-龥\d\-]{0,10}?\d+号"
    r"(?:院|楼|[一-龥\d]{0,12}?(?:楼|层|室|座|单元|号楼))?"
)
# “位于/公司位于/地址为”会被“[一-龥]{2,6}市”吃进去：去掉
_ADDR_LEAD = re.compile(
    r"^.*(位于|坐落于|地处|地址[为是]?[:：]?)(?=[一-龥]{2,})"
)  # 贪婪：取最后一个引导词
_PHONE = re.compile(
    r"(?<!\d)(1[3-9]\d[\- ]?\d{4}[\- ]?\d{4}|0\d{2,3}[\- ]?\d{7,8}|400[\- ]?\d{3}[\- ]?\d{4})(?!\d)"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_RANGE = re.compile(r"(\d{1,2}[:：]\d{2})\s*(?:–|—|-|~|至|到)\s*(?:次日\s*)?(\d{1,2}[:：]\d{2})")
_HOUR_FLAGS = [
    (re.compile(r"7\s*[×xX*]\s*24"), "7×24 小时响应"),
    (re.compile(r"24\s*小时(预约|营业|服务)"), None),  # 文字取原文
    (re.compile(r"节假日(正常)?(营业|服务)|全年无休"), None),
]
_PHONE_SKIP = re.compile(r"招聘|人事|HR|财务|投诉|监督|举报", re.IGNORECASE)  # 不是客户联系用的号码
_PHONE_FIRST = re.compile(r"业务|咨询|预约|联系|客服|销售")  # 条目主电话优先用这些
_PHONE_LABEL_CLEAN = re.compile(r"(电话|热线|号码|/微信|与微信|和微信|及微信|联系方式|联系)$")

# 按渠道类别的填写要点（只写通用、确定的做法；平台具体入口以平台页面为准）
CATEGORY_TIPS = {
    "map": "地图条目：名称、地址、电话、营业时间、类目与官网写法一致；上传门头/环境实拍（不要二维码图）；位置说明写清楼层门牌。",
    "review": "点评条目：同地图；补环境/设备实拍与服务项目；不要刷评、不要诱导好评。",
    "delivery": "外卖/到店条目：同地图；营业时间与门店实际一致。",
    "directory": "目录/黄页：名称、地址、电话与官网一致；简介用下面的条目简介；类目选最贴近的一个；不要堆关键词。",
    "encyclopedia": "百科词条：只写中立、可核验的事实（成立、地址、业务范围），附官网等可靠来源；不要广告语。没有第三方可靠来源时可能审核不通过，属正常。",
    "corp_info": "企业信息平台（天眼查/企查查等）：工商信息自动生成，只能认领后补充简介、联系方式、官网与产品服务；以营业执照为准。",
    "ecommerce": "电商店铺：店铺名称与简介统一；商品/服务描述只写资料里有的。",
}

COPY_PROMPT = """你在为「{name}」（{region}，{btype}）准备在地图、目录、百科类平台上填写的条目资料。只能使用下面的资料，资料里没有的不写。

资料：
{facts}

输出 JSON：
- category_keywords：3–5 个平台类目/行业词（如“录音棚”“电力工程”），按贴切程度排序。
- services：4–10 项主营服务/产品的简短名称（每项 ≤12 字，资料里有的）。
- short_intro：一句话简介，15–40 字，客观第三人称。
- intro：条目简介，120–250 字，客观第三人称：是什么机构、在哪、提供哪些服务、有什么可核验的特点（设备、资质、流程）。
- search_terms：客户会搜的 5–8 个词（地区+服务，如“丰台录音棚”）。
规则：不写任何价格/费用数字、电话、微信、邮箱、网址；不用“最/第一/唯一/顶级/保证”等绝对化用语；不写资料里没有的数字、年份、案例和承诺；不用感叹号；
不写与政府、国企/电网公司、军警的合作/签约/指定关系，不用国庆、奥运等重大国家活动做背书（资料里有也不写）。
只输出紧凑 JSON：{{"category_keywords":[],"services":[],"short_intro":"","intro":"","search_terms":[]}}"""

REVISE_PROMPT = """下面的条目简介有问题，请只修正这些问题、其余尽量保持，输出同样结构的 JSON。
问题：
{issues}
原 JSON：
{draft}"""


def _facts(s: Session, sub: Subject) -> list[KnowledgeItem]:
    return active_knowledge(s, sub.id)


def _top(counter: Counter) -> list[tuple[str, int]]:
    return counter.most_common()


def standard_nap(sub: Subject, facts: list[KnowledgeItem]) -> dict:
    """标准写法（只取资料原文，按出现次数取最常见写法）。"""
    addr, landmark, phones, labels, wechat, emails, ranges, flags = (
        Counter(),
        Counter(),
        Counter(),
        {},
        set(),
        Counter(),
        Counter(),
        Counter(),
    )
    for f in facts:
        text = f"{f.content}"
        if f.category in ("region", "contact", "brand"):
            for m in _ADDR_FULL.finditer(text):
                a = _ADDR_LEAD.sub("", m.group(0))
                addr[a] += 1
                tail = text[m.end() :].lstrip("，,、 ")
                tail = re.split(r"[。；;]", tail)[0].strip()
                if 2 <= len(tail) <= 40 and not _PHONE.search(tail):
                    landmark[tail] += 1
        if f.category == "contact":
            if _PHONE_SKIP.search(f.title or ""):
                continue
            for m in _PHONE.finditer(text):
                digits = re.sub(r"\D", "", m.group(0))
                phones[digits] += 1
                lab = _PHONE_LABEL_CLEAN.sub("", (f.title or "").strip()) or "电话"
                labels.setdefault(digits, Counter())[lab] += 1
                if "微信" in text:
                    wechat.add(digits)
            for m in _EMAIL.finditer(text):
                emails[m.group(0).lower()] += 1
        if f.category == "hours":
            for m in _RANGE.finditer(text):
                ranges[f"{m.group(1).replace('：', ':')}–{m.group(2).replace('：', ':')}"] += 1
            for rx, label in _HOUR_FLAGS:
                if mm := rx.search(text):
                    flags[label or mm.group(0)] += 1

    def fmt_phone(d: str) -> str:
        if len(d) == 11 and d.startswith("1"):
            return f"{d[:3]}-{d[3:7]}-{d[7:]}"
        return d

    # 地址：取最常见；有更长的同前缀写法（多了楼层）时取更完整的
    best_addr = None
    if addr:
        best_addr = _top(addr)[0][0]
        for a, _n in _top(addr):
            if a.startswith(best_addr) and len(a) > len(best_addr):
                best_addr = a
    hours_std = _top(ranges)[0][0] if ranges else None
    every_day = any(
        "每日" in f.content or "每天" in f.content for f in facts if f.category == "hours"
    )
    return {
        "name": sub.name,
        "address": best_addr,
        "address_variants": [a for a, _ in _top(addr)][1:4],
        "landmark": _top(landmark)[0][0] if landmark else None,
        "phones": sorted(
            (
                {
                    "number": fmt_phone(d),
                    "label": labels[d].most_common(1)[0][0],
                    "wechat_same": d in wechat,
                    "seen": n,
                }
                for d, n in _top(phones)
            ),
            key=lambda p: (not _PHONE_FIRST.search(p["label"]), -p["seen"]),
        ),
        "email": _top(emails)[0][0] if emails else None,
        "website": sub.website,
        "hours": {
            "standard": (f"每日 {hours_std}" if every_day else hours_std) if hours_std else None,
            "notes": [k for k, _ in _top(flags)][:3],
        },
        "unknown": [
            k
            for k, v in (
                ("address", best_addr),
                ("phone", phones),
                ("hours", hours_std or flags),
            )
            if not v
        ],
    }


def _copy_issues(d: dict, facts: list[KnowledgeItem]) -> list[str]:
    corpus = "".join(f"{f.title}{f.content}{f.source_quote or ''}" for f in facts)
    out = []
    for key in ("short_intro", "intro"):
        t = str(d.get(key) or "")
        if m := PRICE.search(t):
            out.append(f"{key} 含价格：{m.group(0)}")
        if m := CONTACT.search(t) or _EMAIL.search(t) or re.search(r"https?://|www\.", t):
            out.append(f"{key} 含联系方式/网址：{m.group(0)}")
        if m := ABS.search(t):
            out.append(f"{key} 含绝对化用语：{m.group(0)}")
        if "！" in t or "!" in t:
            out.append(f"{key} 有感叹号")
        for n in set(NUM.findall(FORMAT_TOKENS.sub(" ", t))):
            n = n.strip(",.")
            if n and not re.search(rf"(?<![\d.,]){re.escape(n)}(?![\d])", corpus):
                out.append(f"{key} 含资料里没有的数字：{n}")
    for key in ("short_intro", "intro", "category_keywords", "services", "search_terms"):
        v = d.get(key)
        t = "、".join(map(str, v)) if isinstance(v, list) else str(v or "")
        if m := SENSITIVE.search(t):
            out.append(
                f"{key} 含与政府/国企/国家活动相关的背书或关系表述：{m.group(0)}（资料里有也不写）"
            )
    intro = str(d.get("intro") or "")
    if intro and not 80 <= len(intro) <= 300:
        out.append(f"intro 长度 {len(intro)}（应 120–250 字）")
    return out


def _ask(gw: ModelGateway, content: str) -> dict:
    r = gw.chat(
        "writing",
        [{"role": "user", "content": content}],
        response_format={"type": "json_object"},
        temperature=0.3,
    )
    try:
        d = read_result(r)
    except ValueError:
        return {}
    if any(not isinstance(d.get(key, ""), str) for key in ("intro", "short_intro")):
        return {}
    for key in ("category_keywords", "services", "search_terms"):
        if not isinstance(d.get(key, []), list) or not all(
            isinstance(x, str) for x in d.get(key, [])
        ):
            return {}
    return d


def _drop_sentences(text: str, bad: list[str]) -> str:
    for b in bad:
        text = text.replace(b, "")
    return re.sub(r"[，,]{2,}|^[，,。]+", "", text).strip()


def write_copy(gw: ModelGateway, sub: Subject, facts: list[KnowledgeItem], btype: str) -> dict:
    d = _ask(
        gw,
        COPY_PROMPT.format(
            name=sub.name, region=sub.region or "未知", btype=btype, facts=_facts_block(facts)
        ),
    )
    issues = _copy_issues(d, facts)
    revised = False
    if issues and d:
        d2 = _ask(
            gw,
            REVISE_PROMPT.format(
                issues="\n".join(f"- {i}" for i in issues), draft=json.dumps(d, ensure_ascii=False)
            ),
        )
        if d2 and len(_copy_issues(d2, facts)) < len(issues):
            d, revised = {**d, **d2}, True
    removed: list[str] = []
    bad = []
    if d.get("intro"):
        bad = semantic_check(gw, sub.name, f"<p>{d['intro']}</p>", facts)
        removed = [b["sentence"] for b in bad if b.get("sentence")]
        if removed:
            d["intro"] = _drop_sentences(d["intro"], removed)
    for k in ("category_keywords", "services", "search_terms"):
        d[k] = [
            str(x).strip()
            for x in (d.get(k) or [])
            if str(x).strip() and not SENSITIVE.search(str(x)) and not PRICE.search(str(x))
        ][:10]
    for k in ("short_intro", "intro"):  # 修订后仍有的敏感/价格/联系方式句子：整句删掉（确定性兜底）
        sents = re.split(r"(?<=[。；！？])", str(d.get(k) or ""))
        kept = [
            x for x in sents if not (SENSITIVE.search(x) or PRICE.search(x) or CONTACT.search(x))
        ]
        if len(kept) != len(sents):
            removed += [x.strip() for x in sents if x not in kept and x.strip()]
            d[k] = "".join(kept).strip()
    final = _copy_issues(d, facts)
    if not d.get("intro"):
        final.append("条目简介缺失或输出格式异常")
    if bad and unresolved_claims(d["intro"], bad):
        final.append("事实核对未完成或仍有无依据表述")
    return {
        "category_keywords": d.get("category_keywords", []),
        "services": d.get("services", []),
        "short_intro": str(d.get("short_intro") or ""),
        "intro": str(d.get("intro") or ""),
        "search_terms": d.get("search_terms", []),
        "check": {
            "ok": not final and bool(d.get("intro")),
            "issues": final,
            "revised": revised,
            "removed_unsupported": removed,
        },
    }


def _listing_diff(nap: dict, lst: ChannelListing) -> dict:
    """已登记条目与标准写法逐项比对：consistent | mismatch | unknown（条目或标准缺该项）。"""

    def norm(x: str | None) -> str:
        return re.sub(r"[\s，,。()（）\-–—~～至到：:]", "", x or "")

    out = {}
    nm = norm(lst.name)
    from geo.queries.customer import short_name

    full, short = norm(nap["name"]), norm(short_name(nap["name"]))
    # 地图上常用“简称+业态”（云弦谷录音棚）：含品牌简称算一致；换了品牌名才算需纠错
    out["name"] = (
        "unknown"
        if not nm
        else "consistent"
        if full[:6] in nm or nm in full or (len(short) >= 2 and short in nm)
        else "mismatch"
    )
    la, sa = norm(lst.address), norm(nap.get("address"))
    out["address"] = (
        "unknown" if not la or not sa else "consistent" if sa in la or la in sa else "mismatch"
    )
    lp = re.sub(r"\D", "", lst.phone or "")
    std = {re.sub(r"\D", "", p["number"]) for p in nap.get("phones") or []}
    out["phone"] = (
        "unknown"
        if not lp or not std
        else "consistent"
        if any(lp.endswith(p[-8:]) for p in std)
        else "mismatch"
    )
    hs = (nap.get("hours") or {}).get("standard")
    lh = norm(lst.hours)
    out["hours"] = (
        "unknown"
        if not lh or not hs
        else "consistent"
        if norm(hs.replace("每日", "")) in lh
        else "mismatch"
    )
    return out


def _images(s: Session, sub: Subject) -> list[dict]:
    order = {"cover": 0, "space": 1, "equipment": 2, "process": 3, "logo": 4}
    rows = [a for a in assets(s, sub.id) if (a.use or "other") != "contact"]
    rows.sort(key=lambda a: order.get(a.use or "other", 5))
    return [asset_out(a) for a in rows[:6]]


def _targets(s: Session, sub: Subject) -> list[dict]:
    """要填的条目：来源画像里“认领类”的缺口 + 已登记的条目渠道。"""
    from geo.planning.sources import profile

    cfg = load()["channels"]
    prof = profile(s, sub)
    out: dict[str, dict] = {}
    for g in prof["gaps"]:
        if g["action_kind"] != "listing":
            continue
        cat = cfg[g["channel"]]["category"]
        out[g["channel"]] = {
            "channel": g["channel"],
            "name": g["name"],
            "category": cat,
            "status": g["status"],
            "used_by": g["used_by"],
            "gap": g["gap"],
            "tips": CATEGORY_TIPS.get(cat, CATEGORY_TIPS["directory"]),
        }
    return list(out.values())


def kit(s: Session, sub: Subject) -> dict:
    """当前资料包：标准写法与比对每次现算（资料/登记变了立即反映）；文案取上次生成的结果。"""
    facts = _facts(s, sub)
    nap = standard_nap(sub, facts)
    cfg = load()["channels"]
    registered = []
    for lst in s.scalars(select(ChannelListing).where(ChannelListing.subject_id == sub.id)):
        if lst.status != "present":
            continue
        diff = _listing_diff(nap, lst)
        registered.append(
            {
                "channel": lst.channel_key,
                "name": (cfg.get(lst.channel_key) or {}).get("name", lst.channel_key),
                "url": lst.url,
                "diff": diff,
                "needs_fix": [k for k, v in diff.items() if v == "mismatch"],
            }
        )
    copy = (sub.profile or {}).get("listing_kit")
    return {
        "version": KIT_VERSION,
        "nap": nap,
        "copy": copy,
        "copy_stale": bool(copy) and copy.get("facts_n") != len(facts),
        "images": _images(s, sub),
        "targets": _targets(s, sub),
        "registered": registered,
        "note": "标准写法只取资料原文（多种写法时取出现最多的）；资料里没有的项显示“未知”，不要在平台上自行补写。"
        "条目由真人在平台上认领/纠错，系统不代填。",
    }


def generate_copy(s: Session, sub: Subject, gw: ModelGateway | None = None) -> dict:
    facts = _facts(s, sub)
    btype, _ = business_type(sub)
    c = write_copy(gw or ModelGateway(), sub, facts, btype)
    c.update(
        {
            "version": KIT_VERSION,
            "generated_at": datetime.now(UTC).isoformat(),
            "facts_n": len(facts),
        }
    )
    sub.profile = {**(sub.profile or {}), "listing_kit": c}
    flag_modified(sub, "profile")
    s.flush()
    return c
