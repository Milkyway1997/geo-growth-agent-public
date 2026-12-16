"""渠道层：①AI 回答里各渠道的真实曝光 ②商户页登记与一致性核对 ③缺口 → 行动。
分母规则：曝光只统计“引用提取完整且有效”的回答；登记缺失是 unknown，不是“不存在”。"""

from __future__ import annotations

import re
import uuid
from collections import Counter, defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.channels.registry import business_type, channel_of, load, norm, weight
from geo.metrics.core import SampleRecord, citation_exclusion
from geo.observations.sources import surface_records
from geo.storage.models import ChannelListing, KnowledgeItem, Subject

_ADDR = re.compile(r"[一-龥\d]{2,}(?:路|街|道|巷|号|区|楼|层|园|大厦)[一-龥\d\-]*")


def exposure(s: Session, run_id: uuid.UUID, sub: Subject) -> dict:
    """渠道曝光：分母只含“引用提取完整且协议匹配”的可核对回答；其余如实记为 unknown 并分原因。"""
    groups = surface_records(s, run_id, sub)
    reports = {key: exposure_for_records(run_id, sub, rs) for key, rs in groups.items()}
    one = (
        next(iter(reports.values())) if len(reports) == 1 else exposure_for_records(run_id, sub, [])
    )
    return {**one, "by_surface": reports, "split_required": len(reports) > 1}


def exposure_for_records(run_id: uuid.UUID, sub: Subject, records: list[SampleRecord]) -> dict:
    if len({r.surface_key for r in records}) > 1:
        raise ValueError("exposure requires a single surface")
    rows = []
    unknown: Counter = Counter()
    for at in records:
        if at.attempt_id is None:
            continue
        unknown.update(at.extra_valid_reasons)
        if reason := citation_exclusion(at):
            unknown[reason] += 1
        else:
            rows.append(at)
    cfg = load()
    ans_with: dict[str, set] = defaultdict(set)
    cites: Counter = Counter()
    other: Counter = Counter()
    for at in rows:
        for c in at.citations or []:
            if c.get("kind") != "displayed_citation" or not c.get("domain"):
                continue
            k = channel_of(c["domain"])
            if k:
                ans_with[k].add(at.planned_id)
                cites[k] += 1
            else:
                other[c["domain"]] += 1
    n = len(rows)
    valid_n = len(rows) + sum(unknown.values())
    btype, bsrc = business_type(sub)
    out = []
    for k, c in cfg["channels"].items():
        if n and (cites[k] or weight(k, btype) >= 0.5):
            out.append(
                {
                    "channel": k,
                    "name": c["name"],
                    "category": c["category"],
                    "citations": cites[k],
                    "answers": len(ans_with[k]),
                    "answer_share": round(len(ans_with[k]) / n, 3) if n else None,
                    "weight": weight(k, btype),
                }
            )
    out.sort(key=lambda x: (-(x["answers"]), -x["weight"]))
    cat: dict[str, set] = defaultdict(set)
    for k, ids in ans_with.items():
        cat[cfg["channels"][k]["category"]] |= ids
    return {
        "run_id": str(run_id),
        "answers_checked": n,
        "valid_attempts": valid_n,
        "planned_count": len(records),
        "unobserved": sum(r.attempt_id is None for r in records),
        "unknown_n": valid_n - n,
        "unknown_reasons": dict(unknown),
        "metric_coverage": round(n / valid_n, 3) if valid_n else None,
        "business_type": btype,
        "business_type_source": bsrc,
        "channels": out,
        "categories": {
            cfg["category_names"].get(c, c): {
                "answers": len(v),
                "answer_share": round(len(v) / n, 3) if n else None,
            }
            for c, v in cat.items()
        },
        "unclassified_domains": other.most_common(8),
        "note": "仅统计页面真实展示、引用提取完整且配置匹配的引用；引用不完整/协议偏离回答记为 unknown 并在 unknown_reasons 分原因，不当作未命中。权重是先验（estimated），不是测量值。",
    }


def listing_check(s: Session, sub: Subject, lst: ChannelListing) -> dict:
    """商户页与官网资料的一致性：名称/电话/地址各自 consistent | mismatch | unknown。"""
    facts = s.scalars(
        select(KnowledgeItem).where(
            KnowledgeItem.subject_id == sub.id,
            KnowledgeItem.superseded_by.is_(None),
            KnowledgeItem.category.in_(["contact", "region", "brand", "hours"]),
        )
    ).all()
    text = "\n".join(f.content for f in facts)
    res: dict[str, str] = {}
    # 名称
    res["name"] = (
        "unknown"
        if not lst.name
        else (
            "consistent"
            if norm(sub.name)[:6] in norm(lst.name) or norm(lst.name) in norm(sub.name)
            else "mismatch"
        )
    )
    # 电话
    facts_phones = {re.sub(r"\D", "", m) for m in re.findall(r"\d[\d\- ]{6,}\d", text)}
    facts_phones = {p for p in facts_phones if len(p) >= 7}
    lp = re.sub(r"\D", "", lst.phone or "")
    if not lp or not facts_phones:
        res["phone"] = "unknown"
    else:
        res["phone"] = (
            "consistent"
            if any(lp.endswith(p[-8:]) or p.endswith(lp[-8:]) for p in facts_phones)
            else "mismatch"
        )
    # 地址
    fa = {norm(m) for m in _ADDR.findall(text)}
    la = norm(lst.address)
    if not la or not fa:
        res["address"] = "unknown"
    else:
        res["address"] = "consistent" if any(a in la or la in a for a in fa) else "mismatch"
    return res


def upsert_listing(s: Session, sub: Subject, channel_key: str, **kw) -> ChannelListing:
    if channel_key not in load()["channels"]:
        raise ValueError("unknown_channel")
    row = s.scalar(
        select(ChannelListing).where(
            ChannelListing.subject_id == sub.id, ChannelListing.channel_key == channel_key
        )
    )
    if row is None:
        row = ChannelListing(subject_id=sub.id, channel_key=channel_key)
        s.add(row)
    for k in (
        "status",
        "url",
        "name",
        "address",
        "phone",
        "hours",
        "rating",
        "review_count",
        "note",
    ):
        if k in kw:  # 显式 null 表示清除该字段（用户改错了要能撤销）
            setattr(row, k, kw[k])
    row.source = "manual"
    s.flush()
    return row


def overview(s: Session, sub: Subject) -> dict:
    btype, bsrc = business_type(sub)
    cfg = load()
    lst = {
        r.channel_key: r
        for r in s.scalars(select(ChannelListing).where(ChannelListing.subject_id == sub.id))
    }
    rows = []
    for k, c in cfg["channels"].items():
        w = weight(k, btype)
        r = lst.get(k)
        rows.append(
            {
                "channel": k,
                "name": c["name"],
                "category": cfg["category_names"].get(c["category"], c["category"]),
                "weight": w,
                "status": r.status if r else "unknown",
                "url": r.url if r else None,
                "name_on_channel": r.name if r else None,
                "address": r.address if r else None,
                "phone": r.phone if r else None,
                "hours": r.hours if r else None,
                "rating": r.rating if r else None,
                "review_count": r.review_count if r else None,
                "check": listing_check(s, sub, r) if r and r.status == "present" else None,
            }
        )
    rows.sort(key=lambda x: -x["weight"])
    known = sum(1 for x in rows if x["weight"] >= 0.5 and x["status"] != "unknown")
    total = sum(1 for x in rows if x["weight"] >= 0.5)
    return {
        "business_type": btype,
        "business_type_source": bsrc,
        "channels": rows,
        "important_known": known,
        "important_total": total,
        "note": "未登记＝未知（不是“不存在”）。权重是先验（estimated）。点评/美团/京东等需登录或验证的平台不做自动读取，登记由负责人/员工核对后填写。",
    }


class MonitoringRunNotFound(LookupError):
    pass


def actions_from_channels(s: Session, sub: Subject, run_id: uuid.UUID | None = None) -> dict:
    """渠道缺口 → 行动。只对重要渠道（权重≥0.6）生成；动作需要真人账号时写明，不自动操作平台。"""
    from geo.actions.service import upsert_action
    from geo.storage.models import Run

    if run_id is not None and not s.scalar(
        select(Run.id).where(
            Run.id == run_id,
            Run.subject_id == sub.id,
            Run.data_origin == "live",
            Run.purpose.notin_(("retest", "retest_base")),
        )
    ):
        raise MonitoringRunNotFound("monitoring_run_not_found")
    ov = overview(s, sub)
    ex = exposure(s, run_id, sub) if run_id else None
    surfaces = (ex or {}).get("by_surface", {})
    # Rank by planned volume, independently of the measured outcome.
    primary = max(surfaces, key=lambda k: surfaces[k]["planned_count"], default=None)
    ex = surfaces.get(primary)
    share = {c["channel"]: c for c in (ex or {}).get("channels", [])}
    created = updated = 0
    for r in ov["channels"]:
        if r["weight"] < 0.6:
            continue
        ai = share.get(r["channel"])
        ai_txt = (
            f"；{primary} 最近一轮 {ex['answers_checked']} 条可核对回答中 {ai['answers']} 条展示了该渠道来源"
            if ai and ex
            else ""
        )
        base = {
            "kind": "other",
            "target": r["channel"],
            "judgment_status": "hypothesis",
            "evidence": [
                {
                    "url": r["channel"],
                    "observed": ai_txt.lstrip("；") or "渠道登记",
                    "run_id": str(run_id) if run_id else None,
                }
            ],
            "B": r["weight"],
            "G": 0.8,
            "C": min(1.0, 0.4 + (ai["answer_share"] if ai and ai["answer_share"] else 0)),
            "U": 0.5,
        }
        if r["status"] == "unknown":
            _, new = upsert_action(
                s,
                sub.id,
                cluster="channel_unregistered",
                title=f"核对并登记 {r['name']} 上的商户页/主页",
                observation=f"{r['name']}对该类对象的重要性（先验）为 {r['weight']:.1f}，系统里还没有登记{ai_txt}",
                judgment="未登记＝未知，不代表不存在。该渠道对此类对象可能影响到店/咨询决策；先确认有没有、信息是否真实一致。",
                steps=[
                    f"负责人在 {r['name']} 搜索本对象，确认是否已有商户页/主页",
                    "把链接、名称、地址、电话、营业时间登记到「渠道」页（没有就标记“不存在”）",
                    "已有则核对与官网资料一致；没有则评估是否值得认领/建立（需要负责人账号）",
                ],
                done_criteria="该渠道状态已登记为 present 或 absent，并完成与官网资料的一致性核对",
                minutes=20,
                **base,
            )
            created += new
            updated += not new
        elif r["status"] == "absent":
            _, new = upsert_action(
                s,
                sub.id,
                cluster="channel_absent",
                title=f"评估并建立/认领 {r['name']} 商户页",
                observation=f"已登记：{r['name']} 上没有本对象的页面；该渠道重要性（先验）{r['weight']:.1f}{ai_txt}",
                judgment="消费者在该渠道可能搜不到我们。建立后需真实资料与官网一致。这是待验证假设。",
                steps=[
                    "由负责人用自己的账号发起认领/入驻（系统不代为操作平台）",
                    "只填写官网资料里确有的信息",
                    "完成后在「渠道」页登记链接并核对",
                ],
                done_criteria="页面已建立并登记，信息与官网一致；复测中该渠道来源的出现情况已记录（不证明因果）",
                minutes=60,
                **base,
            )
            created += new
            updated += not new
        elif r["status"] == "present" and r["check"]:
            bad = [k for k, v in r["check"].items() if v == "mismatch"]
            if bad:
                names = {"name": "名称", "phone": "电话", "address": "地址"}
                _, new = upsert_action(
                    s,
                    sub.id,
                    cluster="channel_mismatch",
                    title=f"更正 {r['name']} 上与官网不一致的{'、'.join(names[b] for b in bad)}",
                    observation=f"{r['name']} 的商户页登记信息与官网资料不一致：{'、'.join(names[b] for b in bad)}",
                    judgment="信息不一致会让消费者与 AI 拿到相互矛盾的答案。先判断以谁为准（官网资料/商户页），再统一。",
                    steps=[
                        "核对官网资料与商户页的差异",
                        "确认以哪边为准（负责人决定）",
                        "在平台修改并回读核对",
                    ],
                    done_criteria="商户页信息回读后与官网资料一致",
                    minutes=15,
                    **{**base, "G": 0.9, "U": 0.8},
                )
                created += new
                updated += not new
    return {"created": created, "updated": updated}
