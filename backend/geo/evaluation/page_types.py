"""AI 引用的页面类型：按来源标题（与域名）把被引用页面归成几类，看“平台回答这类问题时靠什么形态的内容”，
决定该做的事：写指南、核对商户/企业条目、争取第三方合集收录、邀请真实体验分享……

- 只用回答里展示的来源（displayed_citation，引用完整的回答），不抓取第三方页面。
- 规则按顺序匹配，第一条命中即归类；标题信息不够的归“其他”。这是粗分类，样本少时只看方向。
"""

from __future__ import annotations

import re
import uuid
from collections import Counter, defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.storage.models import QueryFamily, Run, Subject

PAGE_TYPES_VERSION = "page-types-v1"
RULES: list[tuple[str, re.Pattern]] = [
    (
        "ranking",
        re.compile(
            r"推荐|盘点|排行|榜单|十大|前十|哪家|top\s*\d|合集|大全|测评|评测", re.IGNORECASE
        ),
    ),
    ("price", re.compile(r"价格|收费|多少钱|费用|报价|价目")),
    (
        "guide",
        re.compile(
            r"怎么|如何|注意|攻略|教你|避坑|踩坑|别搞错|指南|秘诀|几点|须知|技巧|必看|新手|第一次|流程|步骤|区别|选择"
        ),
    ),
    (
        "experience",
        re.compile(r"体验|探访|探店|来到了|现场|打卡|记录|vlog|一天|分享", re.IGNORECASE),
    ),
    ("news", re.compile(r"公告|中标|招标|成交|新闻|报道|中新网|日报|晚报|快讯")),
    ("policy", re.compile(r"条例|法律|规定|新规|办理指南|政策|标准规范|管理办法")),
]
PROFILE_DOMAINS = re.compile(
    r"(baike\.baidu\.com|baike\.com|aiqicha\.baidu\.com|qcc\.com|tianyancha\.com|qixin\.com|"
    r"dianping\.com/shop|amap\.com|map\.baidu\.com)"
)
PROFILE_TITLE = re.compile(
    r"(有限公司|工作室|录音棚|中心|公司|门店|店)\s*[-_｜|].{0,8}(百科|爱企查|企查查|天眼查|启信宝|大众点评|地图)"
)
NAME = {
    "ranking": "推荐/盘点合集",
    "guide": "攻略/经验指南",
    "price": "价格解析",
    "experience": "真实体验/探店",
    "profile": "商户/企业/百科条目",
    "news": "新闻/公告",
    "policy": "政策法规",
    "other": "其他",
}
ADVICE = {
    "ranking": "争取被真实的第三方合集/测评收录（媒体、博主自主评测；不付费刷榜、不自建“十大”榜单自荐）",
    "guide": "发实用指南类内容（怎么选、流程、注意事项）：这是我们内容生成的主要形态",
    "price": "不写具体价格；可以写“收费由哪些部分构成、怎么问价不踩坑”这类说明",
    "experience": "邀请真实客户分享体验（不代写、不以返现换内容），或发我方幕后/流程记录（真实素材）",
    "profile": "认领并核对百科、企业信息、点评/地图条目（见「渠道」页条目资料包）",
    "news": "有真实的项目/活动时通过正规渠道投稿；没有就跳过",
    "policy": "政策类来源不需要我们做什么（可在指南里引用公开规定，注明出处）",
    "other": "—",
}


def classify(title: str, domain: str = "", url: str = "") -> str:
    t = title or ""
    d = f"{domain} {url}".lower()
    if PROFILE_TITLE.search(t):
        return "profile"
    for k, rx in RULES:
        if rx.search(t):
            return k
    if PROFILE_DOMAINS.search(d):
        return "profile"
    return "other"


def summary(s: Session, sub: Subject, window: int = 30) -> dict:
    """按平台与问题族汇总被引用页面类型（一条回答里同类型记 1）。"""
    from geo.metrics.core import citation_exclusion
    from geo.observations.executor import sample_records
    from geo.planning.attribution import primary_surface
    from geo.planning.sources import surface_name

    runs = s.scalars(
        select(Run)
        .where(
            Run.subject_id == sub.id,
            Run.data_origin == "live",
            Run.purpose.notin_(("retest", "retest_base")),
        )
        .order_by(Run.created_at.desc())
        .limit(window)
    ).all()
    by_surface: dict[str, Counter] = defaultdict(Counter)
    n_surface: Counter = Counter()
    by_family: dict[str, Counter] = defaultdict(Counter)
    n_family: Counter = Counter()
    examples: dict[str, list[str]] = defaultdict(list)
    # 为什么不能分类（回归场景 P：样本甲 0 条可分类，卡片只显示 0 没有原因）
    excluded: Counter = Counter()
    records = [r for run in runs for r in sample_records(s, run)]
    reference = primary_surface(Counter(r.surface_key for r in records))
    for r in records:
        excluded["records"] += 1
        if r.refused:
            excluded["refused"] += 1
            continue
        if r.protocol_match != "matched":
            excluded["not_comparable"] += 1  # 失败/未完成/读不到账号等
            continue
        if citation_exclusion(r):
            excluded["citations_incomplete"] += 1
            continue
        cites = r.citations
        if not cites:
            excluded["no_citations"] += 1
            continue
        types = set()
        for c in cites:
            k = classify(c.get("title") or "", c.get("domain") or "", c.get("url") or "")
            types.add(k)
            if (
                r.surface_key == reference
                and len(examples[k]) < 3
                and c.get("title")
                and c["title"] not in examples[k]
            ):
                examples[k].append(c["title"][:40])
        by_surface[r.surface_key].update(types)
        n_surface[r.surface_key] += 1
        if r.surface_key != reference:
            continue
        by_family[r.family_id].update(types)
        n_family[r.family_id] += 1
    labels = (
        {
            str(f.id): f.label
            for f in s.scalars(
                select(QueryFamily).where(QueryFamily.id.in_([uuid.UUID(x) for x in n_family]))
            )
        }
        if n_family
        else {}
    )
    total = by_surface.get(reference, Counter())
    n_all = n_surface.get(reference, 0)

    def rows(cnt: Counter, n: int) -> list[dict]:
        return [
            {"type": k, "name": NAME[k], "answers": v, "share": round(v / n, 3)}
            for k, v in cnt.most_common()
            if k != "other"
        ]

    fams = []
    for fid, n in n_family.most_common():
        top = [x for x in rows(by_family[fid], n) if x["share"] >= 0.3][:2]
        fams.append(
            {
                "family_id": fid,
                "label": labels.get(fid, fid[:8]),
                "answers": n,
                "top": top,
                "advice": [ADVICE[x["type"]] for x in top],
            }
        )
    return {
        "version": PAGE_TYPES_VERSION,
        "surface": reference,
        "answers": n_all,
        "overall": [
            {**x, "advice": ADVICE[x["type"]], "examples": examples[x["type"]]}
            for x in rows(total, n_all)
        ]
        if n_all
        else [],
        "surfaces": {
            sk: {"name": surface_name(s, sk), "answers": n, "types": rows(by_surface[sk], n)}
            for sk, n in n_surface.items()
        },
        "families": fams[:12],
        "excluded": dict(excluded),
        "note": "选计划样本最多的平台，按来源标题粗分类。每条回答的同一类型计一次。只用引用完整的回答。"
        "样本少时只看方向；不同平台的来源不完全一致。",
    }
