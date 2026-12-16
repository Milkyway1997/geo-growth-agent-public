"""Compare displayed sources per surface. Search candidates and incomplete lists stay out."""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict

from sqlalchemy.orm import Session

from geo.metrics.core import SampleRecord, binary_metric, citation_exclusion
from geo.observations.citations import hostname, is_own
from geo.observations.executor import sample_records
from geo.storage.models import Run, Subject


def surface_records(
    s: Session, run_id: uuid.UUID, sub: Subject, surface: str | None = None
) -> dict[str, list[SampleRecord]]:
    run = s.get(Run, run_id)
    result = defaultdict(list)
    if run is not None and run.subject_id == sub.id and run.data_origin == "live":
        for r in sample_records(s, run):
            if surface is None or r.surface_key == surface:
                result[r.surface_key].append(r)
    return dict(sorted(result.items()))


def own_site_metric(records: list[SampleRecord], website: str | None):
    """Current canonical site, not every citation, and never a missing website as a miss."""
    site = hostname(website)
    result = binary_metric(
        "own_site_citation_rate",
        records,
        scope="all",
        applies=lambda r: bool(site) and r.citation_capable,
        judged=lambda r: r.citations_complete is True,
        positive=lambda r: any(is_own(c.get("domain", ""), site) for c in r.citations),
    )
    result.notes.append(
        f"按当前官网域名 {site} 及其子域名核对" if site else "未登记可识别的官网域名"
    )
    return result


def source_gap(s: Session, run_id: uuid.UUID, sub: Subject, *, surface: str | None = None) -> dict:
    groups = surface_records(s, run_id, sub, surface)
    reports = {key: _gap(rs, sub) for key, rs in groups.items()}
    one = next(iter(reports.values())) if len(reports) == 1 else _gap([], sub)
    return {**one, "by_surface": reports, "split_required": len(reports) > 1}


def _gap(records: list[SampleRecord], sub: Subject) -> dict:
    rows = [r for r in records if citation_exclusion(r) is None]
    cnt: Counter = Counter()
    titles: dict[str, str] = {}
    answers_with = defaultdict(set)
    own_cited = 0
    for row in rows:
        if any(is_own(c["domain"], sub.website) for c in row.citations):
            own_cited += 1
        for c in row.citations:
            domain = c["domain"]
            cnt[domain] += 1
            titles.setdefault(domain, c["title"])
            answers_with[domain].add(row.planned_id)
    top = [
        {
            "domain": d,
            "citations": n,
            "answers": len(answers_with[d]),
            "example_title": titles[d][:60],
            "own": is_own(d, sub.website),
        }
        for d, n in sorted(
            cnt.items(), key=lambda pair: (-len(answers_with[pair[0]]), -pair[1], pair[0])
        )[:15]
    ]
    return {
        "answers_checked": len(rows),
        "own_domain_cited_answers": own_cited if hostname(sub.website) else None,
        "top_domains": top,
        "note": "按平台分别统计完整回答中实际展示的引用。未看到官网链接不能说明官网未收录。",
    }
