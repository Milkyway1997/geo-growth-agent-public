"""发布后追踪：这篇已发布的内容，有没有出现在 AI 回答展示的来源里（“已被 AI 引用”的直接证据）。

不额外提问：只扫描该对象在发布之后已有的有效样本（各轨道照常采样时顺带记录的 displayed_citation）。
匹配从强到弱：
- id：平台内容 ID 相同（同一篇的手机版/电脑版链接视为同一篇）。
- url：规范化后的链接相同。
- title：同平台域名，且来源标题包含发布标题的前段（较弱，单独标出）。
口径：
- 只有“引用抓全”的回答，才能说没出现；引用没抓全的回答单列为“无法判断”，不当作“没被引用”。
- 已发布 ≠ 已收录 ≠ 已被 AI 引用；本模块只回答最后一项，并给出检查了多少条回答（分母）。
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from geo.evaluation.refusal import is_refusal
from geo.observations.citations import normalize_citations
from geo.publish.evidence import content_key, norm_url, verified_publications
from geo.storage.models import (
    ContentItem,
    PlannedSample,
    Publication,
    Run,
    SampleAttempt,
    StandardConfig,
    Surface,
)

__all__ = [
    "TRACE_VERSION",
    "content_key",
    "match",
    "norm_url",
    "trace",
    "trace_many",
    "verified_publications",
]

TRACE_VERSION = "trace-v3"
_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)


def _host_root(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").removeprefix("www.")
    except ValueError:
        return ""


def _title_key(t: str) -> str:
    return _PUNCT.sub("", (t or "").lower())


def _same_site_title(pub_key: str, prefix: str, cite_key: str, title: str) -> bool:
    # A conflicting pair of platform IDs always rules out a title match.
    return (
        len(prefix) >= 8
        and (pub_key.startswith("url:") or cite_key.startswith("url:"))
        and prefix in title
    )


def match(pub_url: str, pub_title: str, cite: dict) -> str | None:
    """一条展示来源是否就是这篇发布；返回匹配强度 id / url / title，或 None。"""
    cu = cite.get("url") or ""
    if not cu:
        return None
    pk, ck = content_key(pub_url), content_key(cu)
    if pk == ck:
        return "id" if not pk.startswith("url:") else "url"
    host = _host_root(cu)
    if (
        host
        and host == _host_root(pub_url)
        and _same_site_title(
            pk, _title_key(pub_title)[:15], ck, _title_key(cite.get("title") or "")
        )
    ):
        return "title"
    return None


def _empty_trace() -> dict:
    return {
        "version": TRACE_VERSION,
        "cited": False,
        "answers_cited": 0,
        "title_candidates": 0,
        "checked_complete": 0,
        "checked_incomplete": 0,
        "surfaces": {},
        "match": None,
        "first_seen_at": None,
        "skipped": "not_a_live_publication",
    }


def _answers(s: Session, subject_id: UUID, since: datetime, end: datetime | None):
    # Match sample_records: only the earliest confirmed attempt per planned unit counts.
    prior = aliased(SampleAttempt)
    query = (
        select(
            SampleAttempt.started_at,
            SampleAttempt.answer_text,
            SampleAttempt.citations,
            SampleAttempt.citations_complete,
            Surface.key,
        )
        .join(PlannedSample, PlannedSample.id == SampleAttempt.planned_sample_id)
        .join(Run, Run.id == PlannedSample.run_id)
        .join(Surface, Surface.id == PlannedSample.surface_id)
        .join(StandardConfig, StandardConfig.id == PlannedSample.standard_config_id)
        .where(
            Run.subject_id == subject_id,
            Run.data_origin == "live",
            StandardConfig.surface_id == Surface.id,
            StandardConfig.config["citation_capability"].as_string().is_distinct_from("none"),
            SampleAttempt.is_valid.is_(True),
            SampleAttempt.started_at >= since,
            SampleAttempt.protocol_match == "matched",
            SampleAttempt.acquisition_status == "complete",
            SampleAttempt.turn_finished.is_(True),
            SampleAttempt.text_complete.is_(True),
            SampleAttempt.response_kind.is_distinct_from("refusal"),
            ~select(prior.id)
            .where(
                prior.planned_sample_id == SampleAttempt.planned_sample_id,
                prior.is_valid.is_(True),
                prior.attempt_no < SampleAttempt.attempt_no,
            )
            .exists(),
        )
        .order_by(SampleAttempt.started_at.desc(), SampleAttempt.id)
        .execution_options(yield_per=256)
    )
    if end is not None:
        query = query.where(SampleAttempt.started_at < end)
    for at, text, raw, complete, key in s.execute(query):
        if not is_refusal(text):
            cites, valid = normalize_citations(raw)
            yield at, key, cites, complete is True and valid


def _surface(out: dict, key: str) -> dict:
    return out["surfaces"].setdefault(key, {"checked": 0, "incomplete": 0, "cited": 0})


def trace_many(
    s: Session,
    subject_id: UUID,
    pubs: list[Publication],
    *,
    end: datetime | None = None,
    include_retrieval: bool = True,
) -> dict[UUID, dict]:
    """Scan eligible answers once, newest first, and snapshot coverage at each publication."""
    traces = {pub.id: _empty_trace() for pub in pubs}
    live = verified_publications(s, subject_id, list(traces))
    if not live:
        return traces
    by_key = defaultdict(list)
    by_host = defaultdict(list)
    for pub in live:
        traces[pub.id].pop("skipped")
        key = content_key(pub.url)
        by_key[key].append(pub)
        title = _title_key(pub.title)[:15]
        if len(title) >= 8:
            by_host[_host_root(pub.url)].append((pub, title, key))

    pending = sorted(live, key=lambda p: p.since)
    totals = defaultdict(lambda: [0, 0])

    def finalize(pub):
        out = traces[pub.id]
        for key, (complete, incomplete) in totals.items():
            _surface(out, key).update(checked=complete, incomplete=incomplete)
            out["checked_complete"] += complete
            out["checked_incomplete"] += incomplete

    for at, surface, cites, complete in _answers(s, subject_id, pending[0].since, end):
        while pending and pending[-1].since > at:
            finalize(pending.pop())
        totals[surface][0 if complete else 1] += 1
        hits = {}
        for cite in cites:
            url = cite.get("url")
            if not url:
                continue
            key = content_key(url)
            for pub in by_key.get(key, ()):
                if pub.since <= at:
                    hits[pub.id] = "url" if key.startswith("url:") else "id"
            if cite["title"] and (candidates := by_host.get(_host_root(url))):
                title = _title_key(cite["title"])
                for pub, prefix, pub_key in candidates:
                    if (
                        pub.since <= at
                        and pub.id not in hits
                        and _same_site_title(pub_key, prefix, key, title)
                    ):
                        hits[pub.id] = "title"
        for pid, hit in hits.items():
            out = traces[pid]
            if hit == "title":
                out["title_candidates"] += 1
                continue
            out["answers_cited"] += 1
            _surface(out, surface)["cited"] += 1
            out["cited"] = True
            out["match"] = hit
            out["first_seen_at"] = at.astimezone(UTC).isoformat()
    for pub in pending:
        finalize(pub)
    if include_retrieval:
        from geo.retrieval.search import publication_presences

        candidates = publication_presences(s, subject_id, live, end=end)
        for pub in live:
            traces[pub.id]["retrieval"] = candidates.get(pub.id)
    return traces


def trace(s: Session, pub: Publication) -> dict:
    subject_id = s.scalar(select(ContentItem.subject_id).where(ContentItem.id == pub.item_id))
    if subject_id is None:
        return _empty_trace()
    return trace_many(s, subject_id, [pub])[pub.id]
