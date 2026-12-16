"""用已保存的来源抽屉原文按新解析器重新提取引用（不重新采样）。

只更新：原文完整保存（0.1 版截在 8000 字，达到上限的不改判）且新提取条数 ≥ 旧条数的尝试。
citations_complete 按“表头总数 == 提取条数”重新判定；每次改动在 evidence_refs 留记录，可追溯。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.platforms.qwen_web.parse import parse_sources
from geo.storage.models import SampleAttempt

PARSER = "qwen_web-0.2:parse"
OLD_CAP = 8000


def reparse_citations(s: Session, apply: bool = False) -> dict:
    report: dict = {"apply": apply, "checked": 0, "changed": [], "skipped_truncated": 0}
    rows = s.scalars(select(SampleAttempt).where(SampleAttempt.acquisition_status == "complete"))
    for at in rows:
        refs = at.evidence_refs or []
        raw = next((e for e in refs if e.get("kind") == "sources_drawer"), None)
        if not raw or not raw.get("text"):
            continue
        report["checked"] += 1
        if any(e.get("kind") == "citation_reparse" and e.get("parser") == PARSER for e in refs):
            continue
        if len(raw["text"]) >= OLD_CAP and raw.get("scrolls") is None:
            report["skipped_truncated"] += 1
            continue
        items, total = parse_sources(raw["text"])
        old = at.citations or []
        complete = total is not None and total == len(items)
        if len(items) < len(old) or (
            len(items) == len(old) and complete == bool(at.citations_complete)
        ):
            continue
        ch = {
            "attempt_id": str(at.id),
            "header_total": total,
            "old_n": len(old),
            "new_n": len(items),
            "old_complete": at.citations_complete,
            "new_complete": complete,
        }
        report["changed"].append(ch)
        if apply:
            at.citations, at.citations_complete = items, complete
            at.evidence_refs = [
                *refs,
                {
                    "kind": "citation_reparse",
                    "parser": PARSER,
                    "old_n": ch["old_n"],
                    "old_complete": ch["old_complete"],
                },
            ]
    report["n_changed"] = len(report["changed"])
    report["became_complete"] = sum(
        1 for c in report["changed"] if c["new_complete"] and not c["old_complete"]
    )
    return report
