from __future__ import annotations

from dataclasses import asdict

from sqlalchemy.orm import Session

from geo.actions.service import actions_from_findings
from geo.seo.audit import AUDIT_VERSION, analyze, crawl
from geo.storage.models import SiteAudit, Subject


def run_audit(s: Session, sub: Subject, max_pages: int = 25) -> tuple[SiteAudit, dict]:
    """对象官网只读审计 → 保存快照 → 发现转行动（按指纹去重）。"""
    website = (sub.website or "").strip()
    if not website:
        raise ValueError("对象没有官网地址，无法检查站点；请先补充官网")
    pages, sm, robots, diag = crawl(website, max_pages)
    # 负责人可在 subject.profile.site_expectations 声明页面设计意图，如：
    # {"https://site/privacy": {"status": 200, "indexable": false}}
    expected = (sub.profile or {}).get("site_expectations") or {}
    findings = analyze(pages, sm, robots, website, expected=expected, sitemap_diag=diag)
    rec = SiteAudit(
        subject_id=sub.id,
        root=website,
        audit_version=AUDIT_VERSION,
        sitemap_urls=len(sm),
        diag=diag,
        pages=[
            {k: v for k, v in asdict(p).items() if k != "internal_links"} for p in pages.values()
        ],
        findings=[asdict(f) for f in findings],
    )
    s.add(rec)
    s.flush()
    return rec, actions_from_findings(s, sub.id, findings)
