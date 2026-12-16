"""周报/阶段报告导出（Markdown）：只汇总库里已有的真实数据；每个数字带分母，未知不填 0。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from geo.metrics.core import (
    citation_coverage_rate,
    non_brand_mention_rate,
    non_brand_recommendation_rate,
)
from geo.observations.executor import sample_records
from geo.observations.sources import source_gap
from geo.platforms.registry import spec_for_key
from geo.storage.models import (
    Action,
    ContentItem,
    PlannedSample,
    Publication,
    Run,
    SiteAudit,
    Subject,
)


def _m(m) -> str:
    if m.known_n == 0:
        return f"- {m.name}：暂无可判读样本（适用 {m.eligible_n}，未知 {m.unknown_n}）"
    return f"- {m.name}：{m.positive_n}/{m.known_n}（适用 {m.eligible_n}，未知 {m.unknown_n}；少量样本，不作结论）"


def build_report(s: Session, sub: Subject) -> str:
    L = [
        f"# {sub.name} 增长监测报告",
        f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}　官网：{sub.website or '（无官网）'}",
        "",
    ]
    run = s.scalar(
        select(Run)
        .where(
            Run.subject_id == sub.id,
            Run.data_origin == "live",
            Run.purpose.notin_(("retest", "retest_base")),
        )
        .order_by(Run.created_at.desc())
    )
    L.append("## 一、AI 回答监测")
    if run:
        recs = sample_records(s, run)
        total = len(recs)
        done = (
            s.scalar(
                select(func.count(PlannedSample.id)).where(
                    PlannedSample.run_id == run.id, PlannedSample.status == "done"
                )
            )
            or 0
        )
        L += [
            (
                f"最近一次：{run.created_at:%Y-%m-%d %H:%M}，状态 {run.status}，"
                f"完成 {done}/{total} 个计划单元。口径：失败/超时计入未知，不算未命中。"
            ),
        ]
        gaps = source_gap(s, run.id, sub)["by_surface"]
        for key in sorted({r.surface_key for r in recs}):
            subset = [r for r in recs if r.surface_key == key]
            spec = spec_for_key(key) or {}
            label = "千问网页版" if key == "qwen_web" else spec.get("name", key)
            L += [
                "",
                f"### {label} ({key})",
                _m(non_brand_mention_rate(subset)),
                _m(non_brand_recommendation_rate(subset, "all")),
                _m(citation_coverage_rate(subset)),
            ]
            g = gaps[key]
            cited = "、".join(
                f"{d['domain']}（{d['answers']} 条）" for d in g["top_domains"][:5] if not d["own"]
            )
            if g["own_domain_cited_answers"] is None:
                L.append("- 未登记可识别的官网，暂时无法判断官网引用。")
            elif not g["answers_checked"]:
                L.append("- 官网被引用：暂无可核对样本。")
            else:
                L.append(
                    f"- 官网被引用：{g['own_domain_cited_answers']}/{g['answers_checked']} 条回答。"
                    f"常被引用的来源：{cited or '（暂无）'}"
                )
    else:
        L.append("还没有监测数据。")
    a = s.scalar(
        select(SiteAudit)
        .where(SiteAudit.subject_id == sub.id)
        .order_by(SiteAudit.created_at.desc())
    )
    L += ["", "## 二、官网检查（只读）"]
    if a:
        if a.findings:
            L.append(
                f"检查时间 {a.created_at:%Y-%m-%d %H:%M}，读取 {len(a.pages)} 个页面，"
                f"发现 {len(a.findings)} 个问题："
            )
            L += [f"- [{f['severity']}] {f['observed']}（{f['url']}）" for f in a.findings]
        else:
            L.append(
                f"检查时间 {a.created_at:%Y-%m-%d %H:%M}，读取 {len(a.pages)} 个页面，"
                "未发现需要处理的问题。"
            )
    else:
        L.append("尚未检查。")
    acts = s.scalars(
        select(Action)
        .where(Action.subject_id == sub.id, Action.status.in_(["open", "in_progress"]))
        .order_by(Action.score.desc())
    ).all()
    L += ["", "## 三、优先行动（按得分）"]
    L += [
        f"{i}. 【{x.score:.0f} 分·{'已确认' if x.judgment_status == 'confirmed' else '待验证假设'}】{x.title}（{x.target}）"
        for i, x in enumerate(acts[:8], 1)
    ] or ["暂无。"]
    L += ["", "## 四、内容与发布"]
    items = s.scalars(select(ContentItem).where(ContentItem.subject_id == sub.id)).all()
    for it in items:
        for p in s.scalars(select(Publication).where(Publication.item_id == it.id)):
            L.append(
                f"- 目标 {p.target_key}{'（测试，非官网）' if p.target_key.startswith('test') else ''}：远端{p.remote_state}，回读{p.verification}，AI 声明 {p.declaration.get('actual_result')}，{p.remote_url or ''}"
            )
    if not items:
        L.append("暂无。")
    L += [
        "",
        "> 说明：“已发布/回读通过”只表示远端状态与页面核对结果；不等于已被收录，也不等于已被 AI 引用。测试目标不是官网。",
    ]
    return "\n".join(L)
