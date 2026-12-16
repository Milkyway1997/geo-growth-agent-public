"""平台来源画像（负责人 2026-12-11：项目最有价值的是打通各 AI 平台的信息源、对症下药）。

每个消费端平台回答时真实展示的来源，按渠道汇总成“该平台靠哪些渠道回答”：
- 测量：本对象最近的系统采样（只计引用提取完整的回答，displayed_citation，一条回答里同渠道记 1）。
- 先验：可选的平台来源先验（config/platform_sources.yaml，带样本量）+ 渠道对该类对象的重要性权重。
  share = (k_测 + k_先 + m·w) / (n_测 + n_先 + m)，样本少时接近先验，标 estimated。
然后看本对象在这些渠道上“在不在”（商户页登记 / 账号与已发布内容 / 回答里被提及），
把“平台常用、而我们缺席”的渠道排出来，生成具体行动，并作为发布计划选渠道的依据。
比例是同一批问题的观察，不是平台算法的全量结论；样本少只看方向。
"""

from __future__ import annotations

import os
from collections import Counter
from functools import lru_cache
from pathlib import Path

import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from geo.channels.registry import business_type, channel_of, load, weight
from geo.metrics.core import citation_exclusion, wilson
from geo.observations.citations import is_own
from geo.platforms.registry import specs
from geo.publish.evidence import live_publication_filters
from geo.storage.models import (
    ChannelAccount,
    ChannelListing,
    ContentItem,
    Publication,
    Run,
    Subject,
    Surface,
)

PROFILE_VERSION = "source-profile-v2"  # v2：同一平台多轨道合并权重；竞品被推荐时引用的渠道
SURFACES = {
    "qwen_web": "千问",
    "deepseek_web": "DeepSeek",
    "doubao_web": "豆包",
    # API 联网轨道：单独一栏（轨道分开），只在有实测数据时显示；网页版停用后它是 DeepSeek 来源画像的主要数据
    "deepseek_api": "DeepSeek（API 联网）",
}
MEASURED_ONLY = {"deepseek_api"}
for _key, _spec in specs().items():
    if _spec.get("kind") in ("api", "manual"):
        SURFACES[_key] = _spec["name"]
        MEASURED_ONLY.add(_key)
RUN_WINDOW = 30  # API 轨道每天一轮，12 次很快把网页端样本挤出窗口
PRIOR_M = 2.0  # 重要性权重先验的等效样本量
_PRIORS = Path(__file__).resolve().parents[3] / "config" / "platform_sources.yaml"


@lru_cache(maxsize=1)
def priors() -> dict:
    p = Path(os.environ.get("GEO_PLATFORM_SOURCES", _PRIORS))
    try:
        return (yaml.safe_load(p.read_text("utf-8")) or {}).get("surfaces") or {}
    except FileNotFoundError:
        return {}


def action_kind(channel: str) -> str:
    cfg = load()
    if cfg["channels"][channel].get("action"):
        return cfg["channels"][channel]["action"]
    cat = cfg["channels"][channel]["category"]
    return (cfg.get("action_kinds") or {}).get(cat, "listing")


def measured(s: Session, sub: Subject, window: int = RUN_WINDOW) -> dict[str, dict]:
    """本对象各平台的实测：n 回答（引用完整）、各渠道出现的回答数、提及品牌时的渠道、
    推荐了竞品（同类可选商家，已抽取）时的渠道——说明该渠道能让这类商家被推荐。"""
    from geo.evaluation.competitors import own_matcher, recommended_competitors
    from geo.observations.executor import sample_records

    is_own = own_matcher(sub)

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
    out: dict[str, dict] = {}
    for run in runs:
        for r in sample_records(s, run):
            if citation_exclusion(r):
                continue
            m = out.setdefault(
                r.surface_key,
                {
                    "n": 0,
                    "k": Counter(),
                    "mention_n": 0,
                    "k_mention": Counter(),
                    "domains": Counter(),
                    "comp_n": 0,
                    "k_comp": Counter(),
                },
            )
            chans, doms = set(), set()
            for c in r.citations:
                if c.get("kind") != "displayed_citation" or not c.get("domain"):
                    continue
                d = c["domain"].lower().removeprefix("www.")
                doms.add(d)
                if k := channel_of(d):
                    chans.add(k)
            m["n"] += 1
            m["k"].update(chans)
            m["domains"].update(doms)
            if r.mention:
                m["mention_n"] += 1
                m["k_mention"].update(chans)
            if recommended_competitors(r.judgment, is_own, r.answer_text):
                m["comp_n"] += 1
                m["k_comp"].update(chans)
    return out


def competitor_channels(s: Session, sub: Subject) -> tuple[dict[str, float], int]:
    """推荐了同类商家的回答（引用完整）里，各渠道出现的比例；返回 (比例, 回答数)。"""
    meas = measured(s, sub)
    # No vote pooling across API, browser and human observations.
    selected = min(meas, key=lambda k: (-meas[k]["n"], k), default=None)
    if not selected:
        return {}, 0
    m = meas[selected]
    n = m["comp_n"]
    return ({c: v / n for c, v in m["k_comp"].items()} if n else {}), n


def platform_of(surface_key: str) -> str:
    """同一 AI 平台的不同轨道（deepseek_web / deepseek_api / deepseek_manual）属于同一平台。"""
    return "openai" if surface_key == "chatgpt_manual" else surface_key.split("_")[0]


def _published_counts(s: Session, sub: Subject):
    return s.execute(
        select(Publication.target_key, func.count())
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .where(
            ContentItem.subject_id == sub.id,
            *live_publication_filters(),
            ~Publication.target_key.startswith("test"),
        )
        .group_by(Publication.target_key)
    )


def presence(s: Session, sub: Subject) -> dict[str, dict]:
    """本对象在各渠道的存在情况：商户页登记、账号、已发布内容。未登记＝unknown，不当作不存在。"""
    out: dict[str, dict] = {}
    for lst in s.scalars(select(ChannelListing).where(ChannelListing.subject_id == sub.id)):
        out.setdefault(lst.channel_key, {})["listing"] = lst.status
    for a in s.scalars(select(ChannelAccount).where(ChannelAccount.subject_id == sub.id)):
        out.setdefault(a.channel_key, {})["account"] = a.status
    for key, n in _published_counts(s, sub):
        out.setdefault(key, {})["published"] = n
    return out


def _status(kind: str, pres: dict) -> str:
    """present | absent | unknown（只用登记过的事实判断）。"""
    if kind == "listing":
        return pres.get("listing") or "unknown"
    if kind == "publish":
        if pres.get("published"):
            return "present"
        if pres.get("listing") == "present":
            return "present"
        # 没登记账号≠没有账号（如示例咖啡有微博但没登记）：未知
        return "unknown" if pres.get("account") is None else "account_only"
    return "n/a"


def profile(s: Session, sub: Subject) -> dict:
    btype, _ = business_type(sub)
    cfg = load()["channels"]
    meas = measured(s, sub)
    pri = priors()
    pres = presence(s, sub)
    # AI 回答展示的来源里已经出现关于本对象的页面（标题/链接含本对象名称）：该渠道视为“已在”（与信源覆盖度口径一致）
    cited = {
        r["channel"] for r in source_breadth(s, sub)["channels"] if "ai_cited_page" in r["evidence"]
    }
    surfaces = []
    for sf, label in SURFACES.items():
        m = meas.get(
            sf,
            {
                "n": 0,
                "k": Counter(),
                "mention_n": 0,
                "k_mention": Counter(),
                "domains": Counter(),
                "comp_n": 0,
                "k_comp": Counter(),
            },
        )
        if sf in MEASURED_ONLY and m["n"] == 0:
            continue
        p = (pri.get(sf) or {}).get(btype) or {"answers": 0, "channels": {}}
        n_tot = m["n"] + int(p["answers"])
        rows = []
        for c in cfg:
            k_m, k_p = m["k"][c], int(p["channels"].get(c, 0))
            w = 0.3 * weight(c, btype)
            share = (k_m + k_p + PRIOR_M * w) / (n_tot + PRIOR_M)
            if k_m + k_p == 0 and share < 0.12:
                continue
            k_c = m["k_comp"][c]
            k_obs = k_m + k_p
            ci = wilson(k_obs, n_tot) if n_tot else None
            rows.append(
                {
                    "channel": c,
                    "name": cfg[c]["name"],
                    "category": cfg[c]["category"],
                    "action_kind": action_kind(c),
                    "share": round(share, 3),
                    # 透明口径（样本 4–6 条时排序主要由行业先验决定）：实际出现在多少条回答里、95% 区间、
                    # 估计值里有多少来自行业先验（同一回答引用某渠道多次只算一次，不按引用次数）
                    "observed": [k_obs, n_tot],
                    "ci95": [round(ci[0], 3), round(ci[1], 3)] if ci else None,
                    "prior_part": round(PRIOR_M * w / (n_tot + PRIOR_M) / share, 2)
                    if share
                    else None,
                    "measured": [k_m, m["n"]],
                    "prior": [k_p, int(p["answers"])],
                    "mentioned_with": m["k_mention"][c],  # 本对象实测：被提及的回答里出现该渠道
                    # 同类对象先验：品牌被提及时出现该渠道——说明该渠道能带来提及
                    "prior_mentioned_with": int((p.get("mentioned_with") or {}).get(c, 0)),
                    # 本对象实测：推荐了竞品的回答里出现该渠道（同类商家靠它被推荐）
                    "competitor_with": k_c,
                }
            )
        rows.sort(key=lambda r: -r["share"])
        surfaces.append(
            {
                "surface": sf,
                "name": label,
                "answers_measured": m["n"],
                "answers_prior": int(p["answers"]),
                "mention_answers": m["mention_n"],
                "competitor_answers": m["comp_n"],
                "platform": platform_of(sf),
                "estimated": m["n"] < 10,
                "no_data": n_tot == 0,
                "channels": rows[:12],
                "top_domains": [
                    {"domain": d, "answers": n} for d, n in m["domains"].most_common(8)
                ],
            }
        )
    # 渠道覆盖：各 AI 平台同等重要；同一平台的多个轨道（网页先验 + API 实测）按样本量分这个平台的权重，
    # 不因为多一条轨道就让该平台算两遍。没有任何数据的轨道不参与。
    have = [x for x in surfaces if x["answers_measured"] + x["answers_prior"] > 0]
    plat_n: dict[str, int] = {}
    for x in have:
        plat_n[x["platform"]] = (
            plat_n.get(x["platform"], 0) + x["answers_measured"] + x["answers_prior"]
        )
    for x in have:
        x["weight"] = round(
            (x["answers_measured"] + x["answers_prior"]) / plat_n[x["platform"]] / len(plat_n), 3
        )
    cov: dict[str, float] = {}
    for x in have:
        for r in x["channels"]:
            cov[r["channel"]] = cov.get(r["channel"], 0.0) + r["share"] * x["weight"]
    gaps = []
    for c, v in sorted(cov.items(), key=lambda kv: -kv[1]):
        kind = action_kind(c)
        if kind == "none":
            continue
        st = _status(kind, pres.get(c, {}))
        if c in cited:
            st = "present"
        used_by = [
            x["name"]
            for x in have
            for r in x["channels"]
            if r["channel"] == c and r["share"] >= 0.2
        ]
        gap = (
            v
            * (1.0 if st in ("absent", "unknown", "account_only") else 0.25)
            * (0.5 + 0.5 * weight(c, btype))
        )
        mentioned = sum(
            r["mentioned_with"] for x in have for r in x["channels"] if r["channel"] == c
        )
        if mentioned:  # 本对象已在引用该渠道的回答里被提及：这里已有我们的内容，降为“巩固”
            gap *= 0.5
        if any(r["prior_mentioned_with"] for x in have for r in x["channels"] if r["channel"] == c):
            gap *= 1.2  # 同类对象被提及时平台引用了该渠道：该渠道能带来提及
        comp = sum(r["competitor_with"] for x in have for r in x["channels"] if r["channel"] == c)
        if comp and st != "present":
            gap *= (
                1.3 if comp >= 2 else 1.15
            )  # 竞品被推荐时平台引用该渠道，而我们不在：最直接的缺口
        gaps.append(
            {
                "channel": c,
                "name": cfg[c]["name"],
                "action_kind": kind,
                "coverage": round(v, 3),
                "status": st,
                "used_by": used_by,
                "mentioned_with": mentioned,
                "competitor_with": comp,
                "gap": round(gap, 3),
            }
        )
    gaps.sort(key=lambda g: -g["gap"])
    return {
        "version": PROFILE_VERSION,
        "business_type": btype,
        "surfaces": surfaces,
        "coverage": {c: round(v, 3) for c, v in cov.items()},
        "gaps": gaps[:12],
        "note": "share＝该平台回答里展示该渠道来源的比例（实测+可选先验+重要性权重收缩）；"
        "同一平台的网页与 API 轨道按样本量分摊该平台的权重；“竞品引用”＝推荐了同类商家的回答里出现该来源（需先在对标卡片刷新竞品抽取）。"
        "样本少（estimated）只看方向。缺席判断只用登记过的事实：未登记＝未知。",
    }


def coverage(s: Session, sub: Subject) -> dict[str, float]:
    return profile(s, sub)["coverage"]


_KIND_TEXT = {
    "listing": (
        "认领/新建并核对 {name} 上的条目",
        (
            "在 {name} 搜索本对象：已有就核对名称、地址、营业时间、服务与官网一致；没有就由负责人认领/新建（只填资料确有的信息）。"
            "照「渠道」页「条目资料包」的标准写法和简介填写，各平台写法保持一致"
        ),
    ),
    "publish": (
        "在 {name} 用副账号持续发布内容",
        "在发布计划里加入 {name}，按平台风格发图文（不写价格/联系方式），回读后排复测",
    ),
    "earned": (
        "争取 {name} 的报道/收录",
        "该类来源不能自发内容：整理可核验的事实（项目、活动、资质），通过正规渠道投稿或申报；做不到就跳过",
    ),
}


def actions_from_profile(s: Session, sub: Subject, top: int = 5) -> dict:
    """来源缺口 → 具体行动：哪个平台靠哪个渠道回答、我们在不在、该做什么。"""
    from geo.actions.service import upsert_action

    prof = profile(s, sub)
    created = updated = 0
    for g in prof["gaps"][:top]:
        if g["gap"] < 0.08 or g["status"] == "present":
            continue
        title_t, step_t = _KIND_TEXT[g["action_kind"]]
        plats = "、".join(g["used_by"]) or "被监测的平台"
        detail = "；".join(
            f"{x['name']} {r['share']:.0%}（实测 {r['measured'][0]}/{r['measured'][1]}，先验 {r['prior'][0]}/{r['prior'][1]}）"
            for x in prof["surfaces"]
            for r in x["channels"]
            if r["channel"] == g["channel"]
        )
        _, new = upsert_action(
            s,
            sub.id,
            kind="other",  # 发布类渠道的具体选题由周发布计划生成；这里是“该渠道要做起来”
            target=g["channel"],
            cluster="platform_source_gap",
            title=title_t.format(name=g["name"]),
            observation=f"{plats} 回答这类问题时常展示 {g['name']} 的来源：{detail}；本对象在该渠道状态：{g['status']}"
            + (
                f"；推荐同类商家的回答里有 {g['competitor_with']} 条引用了该来源"
                if g.get("competitor_with")
                else ""
            ),
            judgment="平台回答靠这些来源；我们在这里缺席或未核实，AI 就拿不到我们的信息。这是基于来源画像的假设，"
            "补上后是否被引用要复测验证（不证明因果）。",
            judgment_status="hypothesis",
            steps=[
                step_t.format(name=g["name"]),
                "完成后在「渠道」页登记链接/状态（系统据此更新来源画像的“在不在”）",
                "下一轮监测看这些平台的回答里该来源与品牌提及的变化",
            ],
            done_criteria=f"{g['name']} 上本对象的信息已建立/核对并登记；复测已记录",
            evidence=[{"url": g["channel"], "observed": detail[:300], "profile": PROFILE_VERSION}],
            minutes=30 if g["action_kind"] != "publish" else 60,
            B=0.5 + 0.5 * weight(g["channel"], prof["business_type"]),
            G=0.8,
            C=min(1.0, 0.3 + g["coverage"]),
            U=0.5,
        )
        created += new
        updated += not new
    return {"created": created, "updated": updated, "gaps": prof["gaps"][:top]}


def surface_name(s: Session, key: str) -> str:
    sf = s.scalar(select(Surface).where(Surface.key == key))
    return sf.name if sf else SURFACES.get(key, key)


def source_breadth(s: Session, sub: Subject) -> dict:
    """信源覆盖度：本对象在多少个独立第三方渠道有真实存在（领先指标）。
    证据只取三类可核对的事实：①条目登记为“已在”（负责人/员工核对或公开页面读取）；②内容已发布且回读核对通过；
    ③AI 回答展示的来源里出现了关于本对象的页面（来源标题或链接含本对象全称/核心名）。官网不算第三方渠道。"""
    from geo.observations.executor import aliases_for, sample_records
    from geo.queries.generate import brand_keys

    cfg = load()["channels"]
    ev: dict[str, set] = {}
    for lst in s.scalars(select(ChannelListing).where(ChannelListing.subject_id == sub.id)):
        if lst.status == "present" and lst.channel_key in cfg:
            ev.setdefault(lst.channel_key, set()).add("listing")
    for key, _ in _published_counts(s, sub):
        if key in cfg:
            ev.setdefault(key, set()).add("published")
    keys = {*brand_keys(sub.name), *aliases_for(sub)}
    keys = {k.lower() for k in keys if k and len(k) >= 3 and "." not in k}
    pages: dict[str, set] = {}
    runs = s.scalars(
        select(Run)
        .where(
            Run.subject_id == sub.id,
            Run.data_origin == "live",
            Run.purpose.notin_(("retest", "retest_base")),
        )
        .order_by(Run.created_at.desc())
        .limit(RUN_WINDOW)
    ).all()
    for run in runs:
        for r in sample_records(s, run):
            if citation_exclusion(r):
                continue
            for c in r.citations:
                d = (c.get("domain") or "").lower().removeprefix("www.")
                if is_own(d, sub.website):
                    continue
                text = f"{c.get('title') or ''} {c.get('url') or ''}".lower()
                if not any(k in text for k in keys):
                    continue
                ch = channel_of(d)
                if ch:
                    ev.setdefault(ch, set()).add("ai_cited_page")
                    pages.setdefault(ch, set()).add(c.get("url") or d)
    rows = [
        {
            "channel": k,
            "name": cfg[k]["name"],
            "category": cfg[k]["category"],
            "evidence": sorted(v),
            "pages": sorted(pages.get(k, set()))[:3],
        }
        for k, v in sorted(ev.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]
    return {
        "n_channels": len(rows),
        "channels": rows,
        "note": "只计可核对的存在：登记为“已在”的条目、回读核对通过的发布、AI 回答来源里出现的本对象页面；未登记≠不存在。"
        "渠道数不能直接推算品牌被选入回答的概率。",
    }
