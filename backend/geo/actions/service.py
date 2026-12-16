"""行动生成与入库：规则识别明显问题（审计发现、监测缺口）→ 评分 → 按指纹去重。
LLM 的主动调查另行叠加；规则不是上限，只负责明显问题与排序、减少重复推理（9.3）。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.actions.scoring import ActionInput, fingerprint, score_action
from geo.seo.audit import Finding
from geo.storage.models import Action, Subject

# 审计发现 → 行动模板：kind、标题、判断、步骤、完成条件、价值因子（B 业务价值、G 缺口、C 证据支持、U 紧迫性）
RULES: dict[str, dict] = {
    "sitemap_xml_soft_404": {
        "kind": "fix_status",
        "title": "修复 /sitemap.xml 返回首页 HTML（软 404）的问题",
        "judgment": "站点真实 sitemap 在 robots.txt 声明的 sitemap-index.xml，但常见路径 /sitemap.xml 对不存在的资源返回 200 + 首页，不读 robots.txt 的抓取器会拿到错误内容。",
        "status": "confirmed",
        "steps": [
            "确认服务端对未知路径的兜底规则（SPA/静态站点的 fallback）",
            "为 /sitemap.xml 增加 301 到 /sitemap-index.xml，或让它直接返回真实 sitemap",
            "不要让其他不存在的文件路径返回 200（至少 .xml/.txt）",
        ],
        "done": "curl -I https://<域名>/sitemap.xml 返回 301 到 sitemap-index.xml 或 200 且 content-type 为 xml；读取后 URL 数与 sitemap-index 一致",
        "B": 0.5,
        "G": 0.6,
        "C": 0.95,
        "U": 0.4,
        "kind_minutes": 20,
    },
    "sitewide_soft_404": {
        "kind": "fix_status",
        "title": "整站对不存在的地址返回 200（软 404）",
        "status": "confirmed",
        "judgment": "探测一个必然不存在的地址返回 200 且是网页内容。常见原因：静态站点/SPA 的兜底规则把所有未匹配路径指向首页或 index.html。",
        "steps": [
            "复现：curl -I https://<域名>/任意不存在的路径/ ，确认状态码为 200",
            "定位兜底规则：nginx 看 try_files $uri $uri/ /index.html 或 error_page 404 =200；托管平台看 SPA fallback/重写规则",
            "改为：未匹配返回 404 状态码，并指向 404 页面（error_page 404 /404.html，不要加 =200）",
            "保存改动前的配置快照；修改后回读：不存在地址返回 404，首页/各服务页仍为 200",
            "回归：重新运行站点审计，确认 sitewide_soft_404 与 sitemap_xml_soft_404 消失",
        ],
        "done": "curl -I 不存在路径返回 404；已有页面状态码不变；审计中两项软 404 发现消失",
        "B": 0.7,
        "G": 0.8,
        "C": 0.95,
        "U": 0.6,
        "kind_minutes": 30,
    },
    "missing_title": {
        "kind": "fix_meta",
        "title": "补充页面标题",
        "judgment": "页面没有 title，搜索结果与 AI 引用首先读取它。",
        "status": "confirmed",
        "steps": ["为页面写含业务与地区词的唯一标题（≤60 字）", "发布后回读 <title> 核对"],
        "done": "回读页面 <title> 非空且与其他页面不重复",
        "B": 0.7,
        "G": 0.8,
        "C": 0.95,
        "U": 0.7,
    },
    "missing_description": {
        "kind": "fix_meta",
        "title": "补充 meta description",
        "judgment": "缺少页面摘要，结果页摘要由引擎自行截取。",
        "status": "confirmed",
        "steps": ["写 1 句说明页面回答什么问题", "发布后回读 meta description"],
        "done": "回读 meta description 非空",
        "B": 0.5,
        "G": 0.6,
        "C": 0.95,
        "U": 0.4,
    },
    "unexpected_status": {
        "kind": "fix_status",
        "title": "核对页面状态码是否符合设计意图",
        "judgment": "页面状态码与默认预期（200）不同：可能是失效链接，也可能是有意的跳转/下线；需先确认页面用途。",
        "status": "hypothesis",
        "steps": ["核对该 URL 是否应存在", "修复地址/配置或更新指向它的链接", "回读状态码"],
        "done": "目标 URL 返回预期状态码",
        "B": 0.8,
        "G": 0.9,
        "C": 0.95,
        "U": 0.9,
    },
    "unexpected_noindex": {
        "kind": "fix_meta",
        "title": "核对 noindex 是否符合设计意图",
        "judgment": "页面被设为不索引：隐私页/回执页/标签页可能是有意设置；需先确认页面用途，未在 site_expectations 声明时按待验证处理。",
        "status": "hypothesis",
        "steps": [
            "确认是否有意设置",
            "无意则移除 noindex，保存修改前版本",
            "回读 meta robots 与 X-Robots-Tag",
        ],
        "done": "回读无 noindex 且页面可访问",
        "B": 0.9,
        "G": 0.9,
        "C": 0.9,
        "U": 0.9,
    },
    "robots_blocks_all": {
        "kind": "fix_status",
        "title": "robots.txt 禁止全站抓取",
        "judgment": "robots.txt 含 Disallow: /。",
        "status": "confirmed",
        "steps": ["保存当前 robots.txt 快照", "按意图修改并回读", "检查代表性 URL 的抓取指令"],
        "done": "robots.txt 不再整站禁止，代表性 URL 可抓取",
        "B": 1.0,
        "G": 1.0,
        "C": 0.95,
        "U": 1.0,
    },
    "no_structured_data": {
        "kind": "structured_data",
        "title": "补充结构化数据（仅限页面真实存在的信息）",
        "judgment": "页面没有 JSON-LD。",
        "status": "hypothesis",
        "steps": [
            "为企业/服务页补 LocalBusiness/Service 数据，字段只取页面已展示的信息",
            "用结构化数据测试工具核对",
        ],
        "done": "回读 JSON-LD 且与正文一致",
        "B": 0.4,
        "G": 0.5,
        "C": 0.7,
        "U": 0.3,
    },
    "thin_content": {
        "kind": "update_page",
        "title": "扩充过短的页面内容",
        "judgment": "正文很短，难以直接回答用户问题。",
        "status": "hypothesis",
        "steps": ["对照该页对应的用户问题补充服务流程/价格/FAQ", "只写资料里确有的事实"],
        "done": "页面补充后字数与覆盖的问题明显增加，并安排复测",
        "B": 0.6,
        "G": 0.7,
        "C": 0.6,
        "U": 0.5,
    },
    "duplicate_title": {
        "kind": "fix_meta",
        "title": "区分重复标题",
        "judgment": "多个页面共用同一标题。",
        "status": "confirmed",
        "steps": ["为每个页面写体现各自主题的标题"],
        "done": "各页面标题唯一",
        "B": 0.5,
        "G": 0.6,
        "C": 0.9,
        "U": 0.4,
    },
    "orphan_page": {
        "kind": "internal_links",
        "title": "为孤立页面增加内链",
        "judgment": "抓取范围内没有页面链向它。",
        "status": "confirmed",
        "steps": ["在相关服务页/导航增加指向该页的链接"],
        "done": "至少一个相关页面链向该页",
        "B": 0.5,
        "G": 0.6,
        "C": 0.9,
        "U": 0.4,
    },
}


def upsert_action(
    s: Session,
    subject_id: uuid.UUID,
    *,
    kind: str,
    target: str,
    cluster: str,
    title: str,
    observation: str,
    judgment: str,
    judgment_status: str,
    steps: list[str],
    done_criteria: str,
    evidence: list,
    B: float,
    G: float,
    C: float,
    U: float,
    L: float | None = None,
    minutes: float | None = None,
    surface: str | None = None,
) -> tuple[Action, bool]:
    """按指纹去重：重复发现更新原行动的证据、紧迫性与 last_seen，不新建。返回 (行动, 是否新建)。
    L 缺省时从效果记忆学习（样本足才偏离先验 0.5，否则标注 estimated）。"""
    from geo.channels.registry import business_type
    from geo.learning.memory import learned_L

    learn = None
    if L is None:
        sub = s.get(Subject, subject_id)
        learn = learned_L(
            s,
            business_type(sub)[0],
            kind,
            cluster,
            target if cluster.startswith("channel_") or kind == "publish_content" else None,
            subject_id=subject_id,
            surface=surface,
        )
        L = learn["L"] if not learn["L_estimated"] else None
    fp = fingerprint(str(subject_id), kind, target, cluster)
    sc = score_action(
        ActionInput(
            kind=kind,
            target=target,
            cluster=cluster,
            B=B,
            G=G,
            C=C,
            U=U,
            L=L,
            active_minutes=minutes,
        )
    )
    fields = {
        "B": B,
        "G": G,
        "C": C,
        "U": U,
        "L": L if L is not None else 0.5,
        "L_estimated": sc.L_estimated,
        "L_source": (learn or {}).get("source", "given"),
        "L_basis": {
            k: learn[k]
            for k in (
                "room_to_improve",
                "surface",
                "improved",
                "records",
                "interval",
                "treated_rate",
                "control_rate",
                "control",
            )
            if learn and k in learn
        },
    }
    effort = {"minutes": sc.minutes, "E": sc.E, "estimated": sc.minutes_estimated}
    existing = s.scalar(select(Action).where(Action.fingerprint == fp))
    if existing:
        existing.seen_count += 1
        existing.last_seen = datetime.now(UTC)
        existing.evidence = evidence
        existing.observation = observation
        if existing.status == "superseded":
            # 旧计划归档后，同一主题/渠道再次被新计划选中：重新启用（不是用户手动关闭的）。
            existing.status = "open"
            existing.factors, existing.score, existing.effort = fields, sc.score, effort
        elif existing.status in ("open", "in_progress"):
            existing.factors, existing.score, existing.effort = fields, sc.score, effort
        return existing, False
    a = Action(
        subject_id=subject_id,
        fingerprint=fp,
        kind=kind,
        target=target,
        cluster=cluster,
        title=title,
        observation=observation,
        judgment=judgment,
        judgment_status=judgment_status,
        steps=steps,
        done_criteria=done_criteria,
        evidence=evidence,
        factors=fields,
        score=sc.score,
        effort=effort,
    )
    s.add(a)
    s.flush()
    return a, True


def actions_from_findings(s: Session, subject_id: uuid.UUID, findings: list[Finding]) -> dict:
    """把审计发现转成行动。同类发现在多个页面时合并为一条（目标为站点或首个页面，证据列全部 URL）。"""
    grouped: dict[str, list[Finding]] = {}
    for f in findings:
        if f.code in RULES:
            grouped.setdefault(f.code, []).append(f)
    created = updated = 0
    for code, fs in grouped.items():
        r = RULES[code]
        # 目标用稳定站点根：同类发现的页面数变化（多→少）不应改变指纹而重复建行动；
        # 具体页面列在 evidence 里，执行时按 evidence 逐页处理。
        parts = fs[0].url.split("/", 3)
        target = f"{parts[0]}//{parts[2]}" if len(parts) >= 3 else fs[0].url
        obs = fs[0].observed if len(fs) == 1 else f"{len(fs)} 个页面：{fs[0].observed}"
        _, new = upsert_action(
            s,
            subject_id,
            kind=r["kind"],
            target=target,
            cluster=code,
            title=r["title"],
            observation=obs,
            judgment=r["judgment"],
            judgment_status=r["status"],
            steps=r["steps"],
            done_criteria=r["done"],
            evidence=[{"url": f.url, "observed": f.observed, "evidence": f.evidence} for f in fs][
                :20
            ],
            B=r["B"],
            G=r["G"],
            C=r["C"],
            U=r["U"],
            minutes=r.get("kind_minutes"),
        )
        created += new
        updated += not new
    return {"created": created, "updated": updated}


def _best_page(pages: list[dict], text: str) -> str | None:
    """按标题/URL 与问题的字面重合挑目标页面；重合很弱时返回 None（建议新页面）。"""
    from geo.queries.ranking import bigrams

    q = bigrams(text)
    best, score = None, 0.0
    for p in pages:
        if p.get("status") != 200:
            continue
        cand = (p.get("title") or "") + " " + p.get("final_url", "")
        b = bigrams(cand)
        sc = len(q & b) / max(1, len(q))
        if sc > score:
            best, score = p.get("final_url"), sc
    return best if score >= 0.12 else None


def actions_from_run(s: Session, run, sub) -> dict:
    """监测→行动：推荐类问题的问题族里，可判读答案均未提及我方 → 内容渠道发布行动（假设，待复测验证）。
    官网只读：不生成“改官网页面”的行动，官网相关页面只作为给负责人的建议写在步骤里。
    只用可判读样本（失败/截断不算未命中）；证据含回答摘录与真实展示的引用来源。"""
    from collections import defaultdict

    from geo.metrics.core import known_mention
    from geo.observations.executor import sample_records
    from geo.planning.service import channel_chooser
    from geo.storage.models import (
        PlannedSample,
        PromptRevision,
        Query,
        SiteAudit,
    )

    audit = s.scalar(
        select(SiteAudit)
        .where(SiteAudit.subject_id == sub.id)
        .order_by(SiteAudit.created_at.desc())
    )
    pages = audit.pages if audit else []
    choose = channel_chooser(s, sub)
    recs = [
        r
        for r in sample_records(s, run)
        if r.recommendation_eligible and r.intent_group != "brand" and known_mention(r)
    ]
    # Identify a gap per surface. One family maps to one action, prioritizing
    # the most observed gap, then a deterministic surface key on ties.
    groups = defaultdict(list)
    for r in recs:
        groups[r.family_id, r.surface_key].append(r)
    by_fam = {}
    for (fid, _), rs in sorted(groups.items(), key=lambda x: (-len(x[1]), x[0])):
        if not any(r.mention for r in rs):
            by_fam.setdefault(fid, rs)
    created = updated = 0
    for fam_id, rs in by_fam.items():
        ps = s.get(PlannedSample, uuid.UUID(rs[0].planned_id))
        pr = s.get(PromptRevision, ps.prompt_revision_id)
        q = s.get(Query, pr.query_id)
        evidence = [
            {
                "surface": r.surface_key,
                "query": r.prompt,
                "note": r.answer_text[:160].replace("\n", " "),
                "cited_domains": [c["domain"] for c in r.citations][:8]
                if r.citations_complete
                else [],
                "run_id": str(run.id),
                "attempt_id": r.attempt_id,
            }
            for r in rs[:3]
        ]
        ch, _fit = choose(fam_id)
        surfaces = "、".join(sorted({r.surface_key for r in rs}))
        n_rec = len(rs)
        site_hint = _best_page(pages, pr.prompt + " " + q.keyword) if pages else None
        _, new = upsert_action(
            s,
            sub.id,
            kind="publish_content",
            surface=rs[0].surface_key,
            target=ch,
            cluster=f"topic:{fam_id}",
            title=f"补内容缺口：{q.keyword}",
            observation=f"{surfaces} 对“{pr.prompt[:50]}…”等 {n_rec} 次可判读回答均未提及{sub.name}",
            judgment="回答没有提到我方。优化只通过内容渠道（官网只读，不修改）；渠道按该主题回答里展示的来源与效果记忆选择。"
            "这是待验证假设，需先核对业务确有该服务。",
            judgment_status="hypothesis",
            steps=[
                "核对业务资料：是否确实提供该服务（资料没有就不写）",
                "查看证据中被引用的来源，对比它们回答了哪些细节",
                f"起草并生成{ch}图文包，只写资料里确有的事实；通过发布守卫后在副账号发布",
                "登记链接并回读核对；系统自动安排复测（含对照组）",
            ]
            + ([f"（给负责人的官网建议，系统不改官网）相关页面：{site_hint}"] if site_hint else []),
            done_criteria="已发布并回读核对；7 天复测完成并写入效果记忆（两次观察不证明因果）",
            evidence=evidence,
            B=min(1.0, (pr.priority or 50) / 100),
            G=1.0,
            C=min(1.0, 0.4 + 0.15 * n_rec),
            U=0.5,
        )
        created += new
        updated += not new
    return {
        "created": created,
        "updated": updated,
        "families_without_mention": len(by_fam),
    }


def actions_from_sources(s: Session, run, sub) -> dict:
    """信源差距 → 行动：被回答反复引用、而我方没有存在的第三方信源（假设：补充真实、可核对的资料）。"""
    from geo.observations.sources import source_gap

    gaps = source_gap(s, run.id, sub)["by_surface"]
    created = updated = 0
    selected = {}
    for sk, group in sorted(gaps.items(), key=lambda kv: (-kv[1]["answers_checked"], kv[0])):
        if group["answers_checked"] < 4:
            continue
        for domain in [d for d in group["top_domains"] if not d["own"]][:3]:
            share = domain["answers"] / group["answers_checked"]
            if share >= 0.3:
                selected.setdefault(domain["domain"], (sk, group, domain, share))
    for sk, g, d, share in selected.values():
        own = g["own_domain_cited_answers"]
        site_observation = f"官网被引用 {own} 条" if own is not None else "未登记可识别的官网"
        _, new = upsert_action(
            s,
            sub.id,
            kind="other",
            target=d["domain"],
            surface=sk,
            cluster="source_presence",
            title=f"核对并完善在 {d['domain']} 的真实资料",
            observation=f"{sk} 的 {g['answers_checked']} 条可核对回答中有 {d['answers']} 条展示了来自 {d['domain']} 的引用。{site_observation}",
            judgment="该信源被消费端反复展示。若我方在该平台已有真实资料，核对其与官网一致；没有则评估是否值得建立。这是待验证假设，不代表补充后会被引用。",
            judgment_status="hypothesis",
            steps=[
                "确认我方在该平台是否已有主页/词条/店铺",
                "核对名称、地址、营业时间、服务与价格与官网一致（只写资料确有的信息）",
                "需要登录或开通的操作由负责人提供账号",
                "复测同一问题族，记录引用变化",
            ],
            done_criteria="平台资料已核对/更新并回读；复测引用与提及的变化已记录（不证明因果）",
            evidence=[
                {
                    "url": d["domain"],
                    "surface": sk,
                    "observed": f"{d['citations']} 次引用 / {d['answers']} 条回答",
                    "run_id": str(run.id),
                }
            ],
            B=0.6,
            G=0.8,
            C=min(1.0, 0.3 + share),
            U=0.4,
        )
        created += new
        updated += not new
    return {"created": created, "updated": updated}
