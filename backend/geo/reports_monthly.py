"""对外月报（Markdown）：给客户/负责人看的一页式月度结论，只汇总库里已有的真实数据。

口径（与工作台一致）：
- 各平台、各轨道分开统计（API轨道 / 网页端 / 真人提问），不混成一个数。
- 每个数带分母；失败、超时、拒答、协议偏离计入“未知”，不算未提及。
- 本期 vs 上期按**问题族配对**：两期都可判读的问题族才比较（任一次提及即“提及”）；同一问题多次采样不当作独立样本。
- 发布只写“远端状态 + 回读核对”；已发布 ≠ 已收录 ≠ 已被 AI 引用。复测和效果记忆只说明相关，不证明因果。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, aliased

from geo.storage.models import (
    Action,
    ContentItem,
    ContentPlan,
    ContentVersion,
    EffectRecord,
    Publication,
    Retest,
    Run,
    Subject,
)

RETEST_PURPOSES = ("retest", "retest_base")
TRACK_NAME = {"api_answer": "API", "consumer": "消费端", None: "消费端"}
STATUS_NAME = {
    "present": "已在",
    "absent": "没有",
    "unknown": "未登记（可能有，未核对）",
    "account_only": "有账号、未发内容",
    "n/a": "不能自发，需争取报道/收录",
}

BJ = ZoneInfo("Asia/Shanghai")  # 报告给中国负责人看：日期时间一律按北京时间显示


def _family_states(s: Session, sub: Subject, start: datetime, end: datetime) -> dict:
    """{surface: {"answers": n_valid, "unknown": n_unknown, "pos": 样本提及数, "known": 可判读样本,
    "fam": {family_id: "pos"|"neg"}}}，只看非品牌题。"""
    from geo.metrics.core import known_mention
    from geo.observations.executor import sample_records

    out: dict[str, dict] = {}
    runs = s.scalars(
        select(Run).where(
            Run.subject_id == sub.id,
            Run.data_origin == "live",
            Run.purpose.notin_(RETEST_PURPOSES),
            Run.created_at >= start,
            Run.created_at < end,
        )
    ).all()
    for run in runs:
        for r in sample_records(s, run):
            if r.intent_group == "brand":
                continue
            d = out.setdefault(
                r.surface_key,
                {"answers": 0, "unknown": 0, "pos": 0, "known": 0, "fam": {}},
            )
            if not known_mention(r):
                d["unknown"] += 1
                continue
            d["answers"] += 1
            d["known"] += 1
            d["pos"] += bool(r.mention)
            prev = d["fam"].get(r.family_id)
            d["fam"][r.family_id] = "pos" if (r.mention or prev == "pos") else "neg"
    return out


def _rate(k: int, n: int) -> str:
    return f"{k}/{n}（{k / n:.0%}）" if n else "—"


def visibility(s: Session, sub: Subject, start: datetime, end: datetime) -> list[dict]:
    from geo.planning.sources import surface_name
    from geo.platforms.registry import track_of

    span = end - start
    cur = _family_states(s, sub, start, end)
    prev = _family_states(s, sub, start - span, start)
    rows = []
    for sk in sorted(cur, key=lambda k: -cur[k]["answers"]):
        c, p = cur[sk], prev.get(sk) or {"fam": {}, "known": 0, "pos": 0}
        cf, pf = c["fam"], p["fam"]
        both = set(cf) & set(pf)
        rows.append(
            {
                "surface": sk,
                "name": surface_name(s, sk),
                "track": TRACK_NAME.get(track_of(sk), "消费端"),
                "answers": c["answers"],
                "unknown": c["unknown"],
                "sample_mention": [c["pos"], c["known"]],
                "family_mention": [sum(v == "pos" for v in cf.values()), len(cf)],
                "prev_family_mention": [sum(v == "pos" for v in pf.values()), len(pf)],
                "paired": len(both),
                "improved": sum(pf[f] == "neg" and cf[f] == "pos" for f in both),
                "worsened": sum(pf[f] == "pos" and cf[f] == "neg" for f in both),
            }
        )
    return rows


def _monthly_publications(s: Session, sub: Subject, start: datetime, end: datetime):
    from geo.publish.evidence import live_publication_filters, published_title
    from geo.publish.targets import test_target_keys

    query = (
        select(Publication, ContentVersion.title, and_(*live_publication_filters()))
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .outerjoin(
            ContentVersion,
            and_(
                ContentVersion.item_id == Publication.item_id,
                ContentVersion.version == Publication.published_version,
            ),
        )
        .where(
            ContentItem.subject_id == sub.id,
            Publication.updated_at >= start,
            Publication.updated_at < end,
            ~Publication.target_key.startswith("test"),
            Publication.target_key.notin_(test_target_keys()),
        )
        .order_by(Publication.updated_at, Publication.id)
    )
    for pub, title, live in s.execute(query):
        # Keep pending/failed receipts visible, without showing rejected drafts as releases.
        if live or pub.remote_state in {"pending", "processing"} or pub.verification == "failed":
            yield pub, published_title(title, pub.declaration), bool(live)


def _monthly_effects(s: Session, sub: Subject, start: datetime, end: datetime):
    from geo.learning.memory import effect_surface, eligible_effects

    action = aliased(Action)
    surface = effect_surface()
    return s.execute(
        eligible_effects(select(EffectRecord, action.title, surface), sub.id)
        .join(action, and_(action.id == Retest.action_id, action.subject_id == sub.id))
        .where(
            Retest.publication_id.is_not(None),
            ~EffectRecord.channel.startswith("test"),
            EffectRecord.created_at >= start,
            EffectRecord.created_at < end,
            EffectRecord.paired_known > 0,
        )
        .order_by(surface, EffectRecord.created_at, EffectRecord.id)
    ).all()


def _seen(trace: dict | None) -> str:
    if not trace or trace.get("skipped"):
        return "—（未核实公开链接）"
    if trace["cited"]:
        by_surface = "、".join(
            f"{key} {v['cited']}" for key, v in trace["surfaces"].items() if v["cited"]
        )
        return f"是：{trace['answers_cited']} 条回答（{by_surface}）"
    if not trace["surfaces"]:
        return "暂无可核对的引用数据"
    return "、".join(
        f"{key} 已查 {v['checked']} 条引用完整的回答"
        + ("，未见" if v["checked"] else "")
        + (f"，另 {v['incomplete']} 条未抓全，无法判断" if v["incomplete"] else "")
        for key, v in trace["surfaces"].items()
    )


def build_monthly_report(
    s: Session, sub: Subject, days: int = 30, now: datetime | None = None
) -> str:
    from geo.evaluation.calibration import calibration
    from geo.evaluation.competitors import share
    from geo.planning.sources import profile, source_breadth, surface_name

    end = now or datetime.now(UTC)
    start = end - timedelta(days=days)
    vis = visibility(s, sub, start, end)
    breadth = source_breadth(s, sub)
    pubs = list(_monthly_publications(s, sub, start, end))
    passed = [p for p, _, live in pubs if live]
    pending = len(pubs) - len(passed)
    effects = _monthly_effects(s, sub, start, end)

    L = [
        f"# {sub.name}｜AI 搜索可见度月报",
        (
            f"统计期：{start.astimezone(BJ):%Y-%m-%d %H:%M} 至 {end.astimezone(BJ):%Y-%m-%d %H:%M}（近 {days} 天，北京时间）　生成：{datetime.now(BJ):%Y-%m-%d %H:%M}"
            f"　官网：{sub.website or '（无官网）'}"
        ),
        "",
        "## 摘要",
    ]
    if vis:
        vol = defaultdict(int)
        for v in vis:
            vol[v["track"]] += v["answers"]
        unk = sum(v["unknown"] for v in vis)
        L.append(
            "- 本期可判读回答："
            + "，".join(f"{k} {n} 条" for k, n in vol.items())
            + (f"；另有未知 {unk} 条（失败/拒答/协议偏离，按未知计，不算未提及）" if unk else "")
            + "；各平台分开统计，不合并。"
        )
        for v in vis[:4]:
            fm, pm = v["family_mention"], v["prev_family_mention"]
            line = f"- {v['name']}：{fm[1]} 个问题族里有 {fm[0]} 个提到我们"
            if pm[1]:
                line += f"（上期 {pm[0]}/{pm[1]}）"
            if v["paired"]:
                line += f"；两期都有数据的 {v['paired']} 个问题族：改善 {v['improved']}、变差 {v['worsened']}"
            L.append(line + "。")
    else:
        L.append("- 本期没有监测数据。")
    L.append(
        f"- 信源覆盖：在 {breadth['n_channels']} 个第三方渠道有可核对的存在。渠道数不直接预测被推荐概率。"
        + (
            "这里的 0 指“尚未登记、未发布或尚未被 AI 引用到”，不代表这些渠道上没有本对象，也不代表竞品不在。"
            if breadth["n_channels"] == 0
            else ""
        )
    )
    L.append(
        f"- 本期发布 {len(passed)} 篇，回读核对通过 {len(passed)} 篇"
        + (f"；另有 {pending} 篇登记待核对/回读未通过，不计入已发布" if pending else "")
        + f"。可学习的 D7 复测 {len(effects)} 次，按入口分别列出。"
    )

    L += ["", "## 一、AI 回答里的可见度（按平台）", ""]
    if vis:
        L += [
            "| 平台 | 轨道 | 有效回答 | 未知 | 提及（回答） | 提及（问题族） | 上期（问题族） | 配对：改善/变差 |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for v in vis:
            L.append(
                f"| {v['name']} | {v['track']} | {v['answers']} | {v['unknown']} | "
                f"{_rate(*v['sample_mention'])} | {_rate(*v['family_mention'])} | "
                f"{_rate(*v['prev_family_mention'])} | "
                + (f"{v['improved']}/{v['worsened']}（{v['paired']} 族）" if v["paired"] else "—")
                + " |"
            )
        L.append("")
        L.append(
            "说明：只统计非品牌问题（用户没有点名我们时，AI 会不会提到我们）。“问题族”＝同一需求的不同问法，"
            "一个族在本期任一次回答提到我们就算提及。API轨道与 App/网页端的来源和回答不完全一致，分开看。"
        )
    else:
        L.append("本期没有监测数据。")

    comp = share(s, sub)
    L += ["", "## 二、同类商家对标（AI 推荐了谁）", ""]
    if comp["competitors"]:
        L.append("| 商家 | 被推荐次数 | 涉及平台 | 核实 |")
        L.append("|---|---|---|---|")
        for c in comp["competitors"][:8]:
            plats = "、".join(surface_name(s, k) for k in c["surfaces"])
            L.append(
                f"| {c['name']} | {c['recommended']} | {plats} | {'搜不到（可能是编造的）' if c.get('exists') == 'not_found' else '已核实' if c['verified'] else '未核实'} |"
            )
        own = []
        for key, row in comp["surfaces"].items():
            if not row["extracted"]:
                continue
            known = row["own_known"]
            unknown = row["extracted"] - known
            rate = f"{row['own_mention']}/{known}" if known else "未知"
            note = f"（另 {unknown} 条未知）" if known and unknown else ""
            own.append(f"{surface_name(s, key)} {rate}{note}")
        if own:
            L.append("")
            L.append("推荐题抽取记录里提到我们的：" + "，".join(own) + "。")
        fs = comp.get("factors") or []
        if any(f["competitor"] for f in fs):
            L.append("")
            L.append(
                "AI 推荐同类商家时写出的理由："
                + "、".join(f"{f['name']}（{f['competitor']}）" for f in fs if f["competitor"])[
                    :200
                ]
                + "。"
            )
            own_fs = [f for f in fs if f["own"]]
            if own_fs:
                L.append(
                    "推荐我们时的理由："
                    + "、".join(f"{f['name']}（{f['own']}）" for f in own_fs)
                    + "。"
                )
            todo = [f for f in fs if f["competitor"] and not f["our_facts"]]
            if todo:
                L.append(
                    "资料里还没有、需要负责人补充真实信息的方面："
                    + "、".join(f["name"] for f in todo)
                    + "（查不到就不写）。"
                )
        L.append("")
        L.append("“未核实”＝名称只出现在一个平台的回答里、来源里也没有，可能是 AI 编造。")
    else:
        L.append(
            "暂无（需要先在工作台“渠道 → 对标”刷新竞品抽取，或本期没有推荐类问题的有效回答）。"
        )
    ex = comp.get("excluded") or []
    if ex:
        ex_names = "、".join(
            f"{x['name']}（{x.get('kind_label') or x.get('kind') or '疑似'}"
            f"{'，' + '、'.join(x['names']) if len(x.get('names') or {}) > 1 else ''}）"
            for x in ex
        )
        L.append("")
        L.append(
            f"未计入同类商家：另有 {len(ex)} 组/"
            f"{comp.get('excluded_count', len(ex))} 个工具/软件/App/平台/机构/出版社型名称"
            f"（疑似，待核实；不计入同类商家份额与推荐理由）：{ex_names}。"
        )

    prof = profile(s, sub)
    L += ["", "## 三、信源：AI 靠哪些渠道回答，我们在不在", ""]
    if breadth["channels"]:
        ev_name = {
            "listing": "条目已核对",
            "published": "发布已回读",
            "ai_cited_page": "AI 引用了本对象页面",
        }
        L.append(
            "已有可核对存在的渠道："
            + "；".join(
                f"{r['name']}（{'、'.join(ev_name.get(e, e) for e in r['evidence'])}）"
                for r in breadth["channels"]
            )
            + "。"
        )
    else:
        L.append("暂未登记任何可核对的第三方渠道存在（未登记≠不存在）。")
    from geo.evaluation.page_types import summary as page_summary

    pt = page_summary(s, sub)
    if pt["overall"]:
        L.append("")
        L.append(
            f"AI 回答引用的页面类型（{pt['answers']} 条带来源的回答）："
            + "、".join(f"{x['name']} {x['share']:.0%}" for x in pt["overall"][:5])
            + "。"
        )
        top = pt["overall"][0]
        L.append(f"最常见的是“{top['name']}”：{top['advice']}。")
    gaps = [g for g in prof["gaps"] if g["status"] != "present"][:5]
    if gaps:
        L.append("")
        L.append("优先补上的来源（平台常用、我们缺席或未核实）：")
        for i, g in enumerate(gaps, 1):
            extra = (
                f"，推荐同类商家的回答里 {g['competitor_with']} 次引用"
                if g.get("competitor_with")
                else ""
            )
            L.append(
                f"{i}. {g['name']}：{'、'.join(g['used_by']) or '被监测平台'}常用{extra}；我方：{STATUS_NAME.get(g['status'], g['status'])}。"
            )

    L += ["", "## 四、本期内容与发布", ""]
    if pubs:
        from geo.learning.trace import trace_many
        from geo.observations.citations import hostname

        traces = trace_many(s, sub.id, passed, end=end, include_retrieval=False)
        L.append("| 日期 | 渠道 | 标题 | 远端状态 | 回读核对 | AI 回答来源里出现 | 链接 |")
        L.append("|---|---|---|---|---|---|---|")
        for p, title, _ in pubs:
            seen = _seen(traces.get(p.id))
            label = " ".join(title.split())[:24].replace("|", r"\|") or "—（未记录发布标题）"
            link = p.remote_url if hostname(p.remote_url, url=True) else "—"
            L.append(
                f"| {p.updated_at.astimezone(BJ):%m-%d} | {p.target_key} | {label} | {p.remote_state} | "
                f"{p.verification} | {seen} | {link} |"
            )
    else:
        L.append("本期没有发布。")
    if effects:
        L += ["", "D7 复测仅列通过学习资格检查的真实发布，按入口展示前后都可判读的配对。", ""]
        for e, title, surface in effects:
            L.append(
                f"- {surface} · {title}（{e.horizon_days} 天）处理组原本未提及的 {e.room_to_improve} 题中，"
                f"{e.improved} 题变为提及。另有 {e.worsened} 题变差。"
                f"对照组原本未提及的 {e.control_room} 题中，{e.control_improved} 题变为提及，"
                f"另有 {e.control_worsened} 题变差。"
            )

    cal = calibration(s, sub, days=min(days, 60))
    L += ["", "## 五、数据质量", ""]
    for v in vis:
        tot = v["answers"] + v["unknown"]
        if tot:
            L.append(
                f"- {v['name']}：计划 {tot} 条，未知 {v['unknown']} 条（{v['unknown'] / tot:.0%}，不算未提及）。"
            )
    for r in cal["pairs"][:3]:
        L.append(
            f"- 双轨校准 {surface_name(s, r['api'])} vs {surface_name(s, r['other'])}：{r['n_prompts']} 个共同问题，"
            f"提及一致 {r['mention_agree_rate']:.0%}"
            + (
                f"，来源域名重合 {r['domain_jaccard']:.0%}"
                if r["domain_jaccard"] is not None
                else ""
            )
            + ("（样本少）" if r["small_sample"] else "")
            + "。"
        )

    L += ["", "## 六、下期计划", ""]
    plan = s.scalar(
        select(ContentPlan)
        .where(ContentPlan.subject_id == sub.id, ContentPlan.status == "active")
        .order_by(ContentPlan.week.desc())
    )
    if plan and plan.items:
        L.append(f"内容计划（{plan.week} 周）：")
        L += [f"- {it.get('label', '')} → {it.get('channel', '')}" for it in plan.items[:6]]
    acts = s.scalars(
        select(Action)
        .where(Action.subject_id == sub.id, Action.status.in_(["open", "in_progress"]))
        .order_by(Action.score.desc())
    ).all()
    if acts:
        L.append("优先行动：")
        L += [f"{i}. {a.title}" for i, a in enumerate(acts[:6], 1)]
    if not (plan and plan.items) and not acts:
        L.append("暂无。")

    L += [
        "",
        "---",
        (
            "口径说明：数字来自系统真实采样与核对；各平台分开统计；失败/拒答计入未知；本期与上期按问题族配对比较。"
            "“已发布/回读通过”只表示内容在渠道上可见，不等于已被搜索引擎收录，也不等于已被 AI 引用。"
            "复测与效果记忆只说明相关，不证明因果；样本少时只看方向。不使用刷量、虚假评价或批量铺稿。"
        ),
    ]
    return "\n".join(L)
