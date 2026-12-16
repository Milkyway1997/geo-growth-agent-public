"""计划 ↔ 数据库：从真实采样与账号表构造算法输入，生成并保存周计划，把计划条目落成可执行的行动。"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from geo.channels.registry import business_type, load
from geo.planning.attribution import channel_priors, family_stats, recent_runs
from geo.planning.planner import (
    DEFAULT_CAP,
    DEFAULT_CHANNELS,
    DEFAULT_CHANNELS_BY_TYPE,
    WARMUP_CAP,
    WARMUP_DAYS,
    ChannelIn,
    FamilyIn,
    expected_uplift,
    make_plan,
    ranking_weight,
)
from geo.publish.evidence import live_publication_filters
from geo.storage.models import (
    Action,
    ChannelAccount,
    ContentItem,
    ContentPlan,
    EffectRecord,
    Publication,
    Subject,
)

PUBLISH_KIND = "publish_content"
RECENT_PUBLISH_DAYS = 30
CONTROL_HOLD_DAYS = 21  # 对照期：覆盖 7 天主观察 + 14 天持续性观察
COMP_MIN = 5  # 推荐了同类商家的回答至少这么多条，才把“竞品回答里引用的渠道”并入渠道概率
COMP_W = 0.2  # 并入权重（保守：信号来自少量回答，主要仍靠整体来源画像与效果记忆）


def week_of(d: date | None = None) -> str:
    d = d or datetime.now(UTC).date()
    return (d - timedelta(days=d.weekday())).isoformat()


def topic_cluster(family_id: str) -> str:
    return f"topic:{family_id}"


def publishable_channels() -> list[str]:
    from geo.publish.package import formats

    reg = load()["channels"]
    return [k for k in formats() if k in reg]


def _published_recently(
    s: Session, sub: Subject, days: int, label_to_fid: dict[str, str] | None = None
) -> dict[str, list[Publication]]:
    """问题族 → 近 N 天在**真实渠道**已发布的记录（测试 CMS 不公开、AI 看不到，不算污染）。
    关联方式：行动 cluster=topic:<family_id>；旧版行动的 cluster 是问题族名称，按名称对应。"""
    since = datetime.now(UTC) - timedelta(days=days)
    real = set(load()["channels"])
    rows = s.execute(
        select(Action.cluster, Publication)
        .join(ContentItem, ContentItem.action_id == Action.id)
        .join(Publication, Publication.item_id == ContentItem.id)
        .where(
            Action.subject_id == sub.id,
            ContentItem.subject_id == sub.id,
            *live_publication_filters(),
            Publication.updated_at >= since,
        )
    ).all()
    out: dict[str, list[Publication]] = {}
    for cl, pub in rows:
        if pub.target_key not in real:
            continue
        fid = cl.removeprefix("topic:") if cl.startswith("topic:") else (label_to_fid or {}).get(cl)
        if fid:
            out.setdefault(fid, []).append(pub)
    return out


def _held_controls(s: Session, sub: Subject, exclude_week: str) -> set[str]:
    """近 21 天计划里被留作对照的问题族（含已归档/superseded、已启动的同周旧计划）。

    旧计划归档（P0-3）后其对照问题族仍处在 7/14 天复测窗口内；不能因为计划 superseded 就
    把对照放出来给新计划发内容，否则处理/对照会互相污染。同周按 stale 提示重新生成时也要
    保护旧计划的对照；但同周旧计划尚未启动（无发布/复测/在途）时允许释放，保持同周重算可复现。
    """
    since = datetime.now(UTC) - timedelta(days=CONTROL_HOLD_DAYS)
    held: set[str] = set()
    for p in s.scalars(
        select(ContentPlan).where(
            ContentPlan.subject_id == sub.id,
            ContentPlan.status.in_(["active", "superseded"]),
            ContentPlan.created_at >= since,
        )
    ):
        if p.week == exclude_week and not _plan_started(s, p):
            continue
        held |= {c["family_id"] for c in p.controls or []}
    return held


def _plan_started(s: Session, plan: ContentPlan) -> bool:
    """计划是否已真正进入执行：有发布记录/已发布内容/复测/在途或完成的行动。仅起草不算。"""
    from geo.storage.models import Action, ContentItem, Publication, Retest

    aids = [it.get("action_id") for it in plan.items or [] if it.get("action_id")]
    if not aids:
        return False
    ids = [uuid.UUID(str(a)) for a in aids]
    if s.scalar(
        select(Action.id).where(Action.id.in_(ids), Action.status.in_(["in_progress", "done"]))
    ):
        return True
    if s.scalar(
        select(Publication.id)
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .where(ContentItem.action_id.in_(ids))
        .limit(1)
    ):
        return True
    if s.scalar(
        select(ContentItem.id)
        .where(ContentItem.action_id.in_(ids), ContentItem.status == "published")
        .limit(1)
    ):
        return True
    return bool(s.scalar(select(Retest.id).where(Retest.action_id.in_(ids)).limit(1)))


def _channel_effects(
    s: Session, btype: str, subject_id: uuid.UUID, surface: str | None
) -> dict[str, tuple[int, int, int, int]]:
    """Each channel uses its own controls from one monitoring surface."""
    from geo.learning.memory import effect_surface, eligible_effects

    key = effect_surface()
    base = (
        eligible_effects(
            select(
                EffectRecord.channel,
                key,
                func.sum(EffectRecord.room_to_improve),
                func.sum(EffectRecord.improved),
                func.sum(EffectRecord.control_room),
                func.sum(EffectRecord.control_improved),
            ),
            subject_id,
        )
        .where(
            EffectRecord.business_type == btype,
            EffectRecord.action_kind == PUBLISH_KIND,
        )
        .group_by(EffectRecord.channel, key)
    )
    if surface is not None:
        base = base.where(key == surface)
    rows = s.execute(base).all()
    if len({row[1] for row in rows}) > 1:
        return {}
    return {c: (room, imp, cr, ci) for c, _, room, imp, cr, ci in rows if c}


def channel_memory(
    s: Session, btype: str, subject_id: uuid.UUID, *, surface: str | None = None
) -> tuple[dict[str, tuple[int, int]], tuple[int, int]]:
    """Compatibility view. A shared control exists only for a single channel."""
    rows = _channel_effects(s, btype, subject_id, surface)
    return (
        {c: v[:2] for c, v in rows.items()},
        next(iter(rows.values()))[2:] if len(rows) == 1 else (0, 0),
    )


def _capacity(s: Session, sub: Subject) -> dict[str, dict]:
    """多个副账号共享同一渠道的发布历史，选最高可用上限后扣减近七天已发篇数。"""
    now = datetime.now(UTC)
    accs = s.scalars(
        select(ChannelAccount).where(
            ChannelAccount.subject_id == sub.id,
            ChannelAccount.role == "secondary",
            ChannelAccount.status == "active",
        )
    ).all()
    allowed = set(publishable_channels())
    out: dict[str, dict] = {}
    for a in accs:
        if a.channel_key not in allowed:
            continue
        cap = a.weekly_cap
        created = a.created_at or now
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if (now - created).days < WARMUP_DAYS:
            cap = min(cap, WARMUP_CAP)
        d = out.setdefault(a.channel_key, {"capacity": 0, "base_capacity": 0, "accounts": []})
        # The guard counts all channel posts for each account. Lower-cap
        # accounts can never provide extra slots beyond the largest cap.
        d["capacity"] = d["base_capacity"] = max(d["base_capacity"], cap)
        d["accounts"].append(a.handle)
    if out:
        for ch, used in s.execute(
            select(Publication.target_key, func.count())
            .join(ContentItem, ContentItem.id == Publication.item_id)
            .where(
                ContentItem.subject_id == sub.id,
                Publication.target_key.in_(list(out)),
                *live_publication_filters(),
                Publication.updated_at >= now - timedelta(days=7),
            )
            .group_by(Publication.target_key)
        ):
            out[ch]["capacity"] = max(0, out[ch]["capacity"] - used)
    return out


def build_inputs(
    s: Session, sub: Subject, week: str
) -> tuple[list[FamilyIn], list[ChannelIn], dict, dict]:
    from geo.queries.service import latest_family_ids

    btype, _ = business_type(sub)
    all_fams = family_stats(s, sub, recent_runs(s, sub))
    reference = next((f.surface for f in all_fams.values()), None)
    current_ids = latest_family_ids(s, sub.id)
    if current_ids is not None:
        # 问题重建会换掉固定题并生成新 family；旧跑批的族不能继续拿来排期/配对对照。
        fams = {k: v for k, v in all_fams.items() if k in current_ids}
    else:
        fams = all_fams
    pri = channel_priors(fams, btype)
    recent = _published_recently(
        s, sub, RECENT_PUBLISH_DAYS, {f.label: f.family_id for f in fams.values()}
    )
    held = _held_controls(s, sub, week)
    try:  # v2：同行被推荐的理由里我方有事实可写的比例（没有抽取数据时为空 → 0.5，与 v1 相同）
        from geo.evaluation.competitors import family_winnability

        win = family_winnability(s, sub, reference)
    except Exception:  # noqa: BLE001 抽取数据异常不影响计划
        win = {}
    fins = [
        FamilyIn(
            family_id=f.family_id,
            label=f.label,
            p_mention=f.p_mention,
            known_n=f.known_n,
            priority=f.priority,
            channel_answers=dict(f.channel_answers),
            cite_n=f.cite_n,
            publishable=f.intent_group != "brand",
            recently_published=f.family_id in recent,
            in_control=f.family_id in held,
            winnable=win.get(f.family_id, 0.5),
        )
        for f in fams.values()
    ]
    # 平台来源画像：各 AI 平台回答时展示哪些渠道（实测 + 可选先验）。渠道总体概率按它校正，
    # 让“DeepSeek 靠微博、豆包靠抖音”这类证据进入选渠道（负责人：对症下药）
    try:
        from geo.planning.sources import coverage as source_coverage

        cov = source_coverage(s, sub)
    except Exception:  # noqa: BLE001 画像失败不影响计划（退回原有渠道概率）
        cov = {}
    for c, v in cov.items():
        if c in pri:
            pri[c] = {**pri[c], "p": 0.5 * pri[c]["p"] + 0.5 * v, "platform_coverage": v}
    # v2：推荐了同类商家的回答里引用哪些渠道（AI 找商家时看哪里）；≥ COMP_MIN 条回答才参与，权重 COMP_W
    try:
        from geo.planning.sources import competitor_channels

        comp_ch, comp_n = competitor_channels(s, sub)
    except Exception:  # noqa: BLE001
        comp_ch, comp_n = {}, 0
    if comp_n >= COMP_MIN:
        for c in pri:
            v = comp_ch.get(c, 0.0)
            pri[c] = {**pri[c], "p": (1 - COMP_W) * pri[c]["p"] + COMP_W * v, "competitor_share": v}
    cap = _capacity(s, sub)
    account_missing = not cap
    if account_missing:  # 没有登记副账号：按平台来源覆盖最高的可发布渠道出“建议计划”，不会发布
        pub = set(publishable_channels())
        by_cov = [c for c, _v in sorted(cov.items(), key=lambda kv: -kv[1]) if c in pub][:2]
        cap = {
            c: {"capacity": DEFAULT_CAP, "accounts": []}
            for c in (by_cov or DEFAULT_CHANNELS_BY_TYPE.get(btype, DEFAULT_CHANNELS))
        }
    per = _channel_effects(s, btype, sub.id, reference) if reference else {}
    chans = [
        ChannelIn(
            key=c,
            p_overall=pri[c]["p"],
            capacity=d["capacity"],
            accounts=d["accounts"],
            account_missing=account_missing,
            room=room,
            improved=imp,
            control_room=cr,
            control_improved=ci,
        )
        for c, d in cap.items()
        for room, imp, cr, ci in [per.get(c, (0, 0, 0, 0))]
    ]
    meta = {
        "business_type": btype,
        "reference_surface": reference,
        "families": len(fins),
        "families_with_data": sum(1 for f in fins if f.known_n),
        "families_latest_query_set": len(current_ids) if current_ids is not None else None,
        "families_total_in_runs": len(all_fams),
        "stale_old_families_excluded": len(all_fams) - len(fams),
        "recently_published": sorted(recent),
        "held_controls": sorted(held),
        "account_missing": account_missing,
        "platform_coverage": dict(sorted(cov.items(), key=lambda kv: -kv[1])[:8]),
        "competitor_channels": {
            "answers": comp_n,
            "used": comp_n >= COMP_MIN,
            "share": {
                c: round(v, 3) for c, v in sorted(comp_ch.items(), key=lambda kv: -kv[1])[:8]
            },
        },
        "winnable": {fid: round(v, 3) for fid, v in win.items()},
        "channel_effect": {
            c.key: {
                "expected_uplift": round(expected_uplift(c), 3),
                "treated": [c.improved, c.room],
                "control": [c.control_improved, c.control_room],
                "p_overall": round(c.p_overall, 3),
            }
            for c in chans
        },
    }
    return fins, chans, meta, fams


def generate_plan(
    s: Session, sub: Subject, week: str | None = None, max_items: int | None = None
) -> ContentPlan:
    from geo.actions.service import upsert_action

    week = week or week_of()
    lock_plan(s, sub)  # 同一对象的计划生成串行化（回归 7.2：两个并发请求各建一份）
    fins, chans, meta, stats = build_inputs(s, sub, week)
    if not any(f.known_n for f in fins) and not meta.get("families_total_in_runs"):
        raise ValueError("还没有可判读的真实采样，无法做计划：先在“监测与证据”完成一次采样")
    # 当前问题集还没有可判读样本、但存在旧问题集跑批时：仍生成一个空计划并把旧计划/旧行动归档，
    # 避免旧主题继续挂在“active”计划里造成孤儿 family/对照无法配对。
    no_current_data = not any(f.known_n for f in fins)
    seed = f"{sub.id}:{week}"
    if not meta["account_missing"]:
        from geo.publish.guard import SUBJECT_WEEKLY_CAP, recent_subject_count

        used = recent_subject_count(s, sub.id, datetime.now(UTC))
        remaining = max(0, SUBJECT_WEEKLY_CAP - used)
        meta.update(subject_remaining=remaining, subject_weekly_cap=SUBJECT_WEEKLY_CAP)
        max_items = remaining if max_items is None else min(max_items, remaining)
    plan = make_plan(fins, chans, seed, max_items=max_items)
    if (
        plan.get("unused_capacity")
        and "subject_remaining" in meta
        and len(plan["items"]) == meta["subject_remaining"]
    ):
        plan["unused_capacity"]["why"] = (
            f"对象近七天跨渠道总上限 {meta['subject_weekly_cap']} 篇，本次最多可排 {max_items} 篇"
        )
    if no_current_data:
        meta["no_current_data"] = (
            "最新问题集还没有可判读的真实采样：请先对当前问题集补采；旧问题集的统计不再用于排期"
        )
        if plan.get("unused_capacity"):
            plan["unused_capacity"]["why"] = meta["no_current_data"]
            plan["unused_capacity"]["excluded"] = {
                **plan["unused_capacity"]["excluded"],
                "no_data": len(fins),
            }
    fam_by = {f.family_id: f for f in fins}
    from geo.publish.package import formats

    fmt_names = {k: v["name"] for k, v in formats().items()}
    for it in plan["items"]:
        f, st = fam_by[it["family_id"]], stats[it["family_id"]]
        ch = it["channel"]
        ev = [
            {
                "query": q,
                "surface": st.surface,
                "note": f"该问题族可判读回答 {st.known_n} 条、提及我方 {st.mention_n} 条；"
                f"引用可核对回答 {f.cite_n} 条，其中展示 {fmt_names.get(ch, ch)} 的 {f.channel_answers.get(ch, 0)} 条",
            }
            for q in list(st.prompts.values())[:3]
        ]
        examples = (st.cited_titles.get(ch) or [])[:3] or [
            t for v in st.cited_titles.values() for t in v
        ][:3]
        if examples and ev:
            ev[0]["cited_titles"] = examples  # 同主题被 AI 引用的页面标题：起草时只参考角度
        it["cited_examples"] = examples
        act, _ = upsert_action(
            s,
            sub.id,
            kind=PUBLISH_KIND,
            surface=st.surface,
            target=ch,
            cluster=topic_cluster(f.family_id),
            title=f"在{fmt_names.get(ch, ch)}发布：{f.label}",
            observation=f"{st.surface} 问题族“{f.label}”平滑提及率约 {it['p_mention']:.0%}（{f.known_n} 条可判读）；"
            f"该主题回答里 {fmt_names.get(ch, ch)} 的展示比例（收缩后）{it['fit']:.0%}",
            judgment="按信源归因与效果记忆选择的主题与渠道；是待验证假设，发布后按计划复测（含对照组）。",
            judgment_status="hypothesis",
            steps=[
                "起草内容（只写资料里有的事实）并通过检查",
                f"生成{fmt_names.get(ch, ch)}图文包并通过平台格式检查",
                "通过发布守卫（副账号、声明已核实、周上限、去重）",
                "在副账号发布（半自动：人工粘贴并按平台功能标注 AI 生成），登记链接并回读核对",
                "系统自动安排 7 天、14 天复测（与对照问题族一起）",
            ],
            done_criteria="已发布并回读核对；7 天复测已完成并写入效果记忆（处理组与对照组对比，不证明因果）",
            evidence=ev,
            B=min(1.0, 0.5 + 0.5 * f.priority),
            G=min(1.0, 1 - f.p_mention),
            C=min(1.0, 0.3 + 0.1 * f.known_n),
            U=0.5,
            minutes=None,
        )
        it["action_id"] = str(act.id)
    # 新计划取代该对象所有旧 active 计划（含上周），避免多版 active 并存、旧对照继续被 held。
    for old in s.scalars(
        select(ContentPlan).where(
            ContentPlan.subject_id == sub.id,
            ContentPlan.status == "active",
        )
    ):
        old.status = "superseded"
    cp = ContentPlan(
        subject_id=sub.id,
        week=week,
        version=plan["version"],
        seed=seed,
        items=plan["items"],
        controls=plan["controls"],
        basis={
            **meta,
            "params": plan["params"],
            "capacity": plan["capacity"],
            "capacity_base": {
                c: int(d.get("base_capacity", d["capacity"])) for c, d in _capacity(s, sub).items()
            },
            "not_scheduled": plan["not_scheduled"],
            "unused_capacity": plan.get("unused_capacity"),
            "max_items": max_items,
        },
    )
    s.add(cp)
    s.flush()
    # P0-3：只有“旧计划里的” open 发布行动在不再入选时才标 superseded；
    # 监测生成的独立“补内容缺口”行动（kind=publish_content 但不在任何计划里）不归档，
    # 否则监测 upsert 会把它反复重开（审查 P1-4），也避免误伤用户手动处理的行动。
    planned_old_ids: set[str] = set()
    for old_plan in s.scalars(select(ContentPlan).where(ContentPlan.subject_id == sub.id)):
        for it in old_plan.items or []:
            if it.get("action_id"):
                planned_old_ids.add(str(it["action_id"]))
    new_action_ids = {it["action_id"] for it in plan["items"] if it.get("action_id")}
    superseded_actions = 0
    for old_action in s.scalars(
        select(Action).where(
            Action.subject_id == sub.id,
            Action.kind == PUBLISH_KIND,
            Action.status == "open",
        )
    ):
        if str(old_action.id) in planned_old_ids and str(old_action.id) not in new_action_ids:
            old_action.status = "superseded"
            superseded_actions += 1
    cp.basis = {**(cp.basis or {}), "superseded_actions": superseded_actions}
    s.flush()
    return cp


def plan_stale_reason(s: Session, sub: Subject, cp: ContentPlan | None) -> str | None:
    """计划是快照：问题集重建、账号变化后给出明确“请重新生成”的原因（不静默用孤儿 family）。"""
    if cp is None:
        return None
    reasons: list[str] = []
    from geo.queries.service import latest_family_ids

    current = latest_family_ids(s, sub.id)
    if current is not None:
        referenced: set[str] = set()
        for it in cp.items or []:
            for key in ("family_id", "control_family_id"):
                if it.get(key):
                    referenced.add(str(it[key]))
        for c in cp.controls or []:
            if c.get("family_id"):
                referenced.add(str(c["family_id"]))
        missing = referenced - current
        if missing:
            reasons.append(
                f"问题集已重建：当前计划引用的 {len(missing)} 个主题/对照不在最新问题集，"
                "旧问题集的统计不再用于排期；请补采当前问题集后点“重新生成计划”"
            )
    if (cp.basis or {}).get("no_current_data") and current_question_data_ready(s, sub):
        reasons.append("当前问题集已有可判读样本：旧空计划已过期，请重新生成计划")
    cap_now = _capacity(s, sub)
    now = {c: sorted(d["accounts"]) for c, d in cap_now.items()}
    cur_base = {c: int(d.get("base_capacity", d.get("capacity", 0))) for c, d in cap_now.items()}
    basis = cp.basis or {}
    if basis.get("account_missing") and now:
        reasons.append("生成计划后已登记副账号：请点“重新生成计划”，按真实账号与产能安排")
    elif not basis.get("account_missing"):
        old_cap = basis.get("capacity") or {}
        if set(now) != set(old_cap):
            reasons.append("生成计划后副账号有变化（新增/暂停/登录失效）：请重新生成计划")
        elif "capacity_base" in basis and any(
            cur_base.get(k) != (basis.get("capacity_base") or {}).get(k) for k in cur_base
        ):
            reasons.append("生成计划后副账号基础产能有变化（周上限/预热）：请重新生成计划")
    return "；".join(reasons) or None


def current_question_data_ready(s: Session, sub: Subject) -> bool:
    """最新问题集里是否已有可判读样本（用于空计划过期检测 / 周复盘是否重生成）。"""
    from geo.queries.service import latest_family_ids

    ids = latest_family_ids(s, sub.id)
    if ids is None:
        return False
    stats = family_stats(s, sub, recent_runs(s, sub))
    return any(fid in ids and st.known_n > 0 for fid, st in stats.items())


def lock_plan(s: Session, sub: Subject) -> None:
    """事务级咨询锁：并发的计划生成按对象排队（事务结束自动释放）。"""
    from sqlalchemy import text

    s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": (sub.id.int % (2**62)) + 7})


def plan_out(cp: ContentPlan | None) -> dict | None:
    if cp is None:
        return None
    return {
        "id": str(cp.id),
        "week": cp.week,
        "status": cp.status,
        "version": cp.version,
        "seed": cp.seed,
        "items": cp.items,
        "controls": cp.controls,
        "basis": cp.basis,
        "created_at": cp.created_at.isoformat() if cp.created_at else None,
    }


def latest_plan(s: Session, sub_id: uuid.UUID) -> ContentPlan | None:
    return s.scalar(
        select(ContentPlan)
        .where(ContentPlan.subject_id == sub_id, ContentPlan.status == "active")
        .order_by(ContentPlan.created_at.desc())
    )


def control_for_action(s: Session, action: Action) -> str | None:
    """计划条目里与该行动配对的对照问题族。"""
    for cp in s.scalars(
        select(ContentPlan)
        .where(ContentPlan.subject_id == action.subject_id)
        .order_by(ContentPlan.created_at.desc())
        .limit(12)
    ):
        for it in cp.items or []:
            if it.get("action_id") == str(action.id):
                return it.get("control_family_id")
    return None


def channel_chooser(s: Session, sub: Subject):
    """给“内容缺口”行动选渠道（与周计划同一套适配×效果估计，不含配对与产能）。返回 fid -> (渠道, fit)。"""
    from geo.planning.planner import fit as _fit

    fins, chans, _meta, _st = build_inputs(s, sub, week_of())
    by = {f.family_id: f for f in fins}

    def choose(fid: str) -> tuple[str, float]:
        f = by.get(fid)
        if f is None or not chans:
            return DEFAULT_CHANNELS[0], 0.0
        best = max(chans, key=lambda c: _fit(f, c) * ranking_weight(c))
        return best.key, _fit(f, best)

    return choose
