from __future__ import annotations

import logging
import uuid

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from geo.knowledge.extract import ExtractParseError, extract_facts
from geo.knowledge.site_reader import read_site
from geo.model_gateway.gateway import ModelError, ModelGateway
from geo.storage.models import KnowledgeItem, Subject

log = logging.getLogger("geo.subjects")


def get_or_create_subject(
    s: Session,
    name: str,
    website: str | None = None,
    region: str | None = None,
    kind: str = "business",
) -> Subject:
    sub = s.scalar(select(Subject).where(Subject.name == name))
    if sub is None:
        sub = Subject(name=name, website=website, region=region, kind=kind)
        s.add(sub)
        s.flush()
    return sub


class KnowledgeNotFound(ValueError):
    pass


class KnowledgeConflict(ValueError):
    pass


def add_knowledge(
    s: Session,
    subject_id: uuid.UUID,
    category: str,
    title: str,
    content: str,
    source_type: str,
    source_ref: str | None = None,
    source_quote: str | None = None,
    supersedes: uuid.UUID | None = None,
) -> KnowledgeItem:
    """员工修正/新版本用 supersedes 取代旧条目，旧条目保留。明确的用户修正优先于旧记忆（5.2）。"""
    old = None
    if supersedes is not None:
        old = s.scalar(
            select(KnowledgeItem)
            .where(KnowledgeItem.subject_id == subject_id, KnowledgeItem.id == supersedes)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if old is None:
            raise KnowledgeNotFound("未找到当前对象的资料")
        if old.superseded_by is not None:
            raise KnowledgeConflict("资料已有新版本，请刷新后再修正")
    item = KnowledgeItem(
        subject_id=subject_id,
        category=category,
        title=title,
        content=content,
        source_type=source_type,
        source_ref=source_ref,
        source_quote=source_quote,
    )
    s.add(item)
    s.flush()
    if old is not None:
        old.superseded_by = item.id
        s.flush()
    return item


def active_knowledge(
    s: Session, subject_id: uuid.UUID, category: str | None = None
) -> list[KnowledgeItem]:
    q = select(KnowledgeItem).where(
        KnowledgeItem.subject_id == subject_id, KnowledgeItem.superseded_by.is_(None)
    )
    if category:
        q = q.where(KnowledgeItem.category == category)
    return list(s.scalars(q.order_by(KnowledgeItem.category, KnowledgeItem.created_at)))


def search_knowledge(
    s: Session, subject_id: uuid.UUID, query: str, limit: int = 10
) -> list[KnowledgeItem]:
    terms = [t for t in query.split() if t]
    cond = [
        or_(KnowledgeItem.title.ilike(f"%{t}%"), KnowledgeItem.content.ilike(f"%{t}%"))
        for t in terms
    ]
    q = select(KnowledgeItem).where(
        KnowledgeItem.subject_id == subject_id, KnowledgeItem.superseded_by.is_(None), *cond
    )
    return list(s.scalars(q.limit(limit)))


def _key(text: str | None) -> str:
    import unicodedata

    return "".join(unicodedata.normalize("NFKC", text or "").casefold().split())


def _corrected_sources(s: Session, subject_id: uuid.UUID, url: str) -> set[str]:
    """Only direct human supersessions protect the old source, even after more edits."""
    from sqlalchemy.orm import aliased

    correction = aliased(KnowledgeItem)
    rows = s.execute(
        select(KnowledgeItem.source_quote, KnowledgeItem.content)
        .join(correction, correction.id == KnowledgeItem.superseded_by)
        .where(
            KnowledgeItem.subject_id == subject_id,
            KnowledgeItem.source_ref == url,
            KnowledgeItem.source_type == "website",
            correction.subject_id == subject_id,
            correction.source_type == "user_correction",
        )
    )
    return {_key(value) for row in rows for value in row if value}


def ingest_website(s: Session, sub: Subject, gw: ModelGateway, max_pages: int = 12) -> dict:
    """读取官网并把有来源引用的事实入库。同一页面重复读取时，先取代该页面旧的网站事实，避免堆叠重复。"""
    website = (sub.website or "").strip()
    if not website:
        raise ValueError("对象没有官网地址，无法读取官网；请先补充官网，或用员工补充手工录入事实")
    pages = read_site(website, max_pages=max_pages)
    if not pages:
        raise RuntimeError(
            "没有读取到可用页面，官网资料未更新。请核对地址、公开访问权限和抓取规则。"
        )
    try:  # 官网自有图片进素材库（图文内容用）；失败不影响事实入库
        from geo.content.media import collect_site_images

        media_stats = collect_site_images(s, sub, pages)
    except Exception as e:  # noqa: BLE001
        log.warning("collect site images failed: %s", type(e).__name__)
        media_stats = {"error": type(e).__name__}
    stats = {
        "media": media_stats,
        "pages": len(pages),
        "facts": 0,
        "skipped_corrected": 0,
        "dropped_unverified_quote": 0,
        "parse_failed": 0,
        "extract_failed": 0,
    }
    import time as _time

    failed_pages = 0
    for idx, pg in enumerate(pages, 1):
        _t0 = _time.time()
        facts, dropped = [], 0
        for attempt in (1, 2):
            probe = pg
            if attempt == 2:  # 重试时缩短输入，降低思考型模型耗尽 token 的概率
                probe = type(pg)(url=pg.url, title=pg.title, text=pg.text[:3000])
            try:
                facts, dropped = extract_facts(gw, probe)
                break
            except ExtractParseError as e:
                stats["parse_failed"] += 1
                log.warning(
                    "extract parse failed on page %s (attempt %s): %s",
                    idx,
                    attempt,
                    type(e).__name__,
                )
            except ModelError as e:
                if e.kind == "insufficient_quota":
                    raise  # 后续页面共用同一额度，保留已提交的页面并报告真实原因。
                stats["extract_failed"] += 1
                log.warning("extract model error on page %s (attempt %s): %s", idx, attempt, e.kind)
        else:
            failed_pages += 1
            log.warning("extract skipped page %s after retries", idx)
            continue
        stats["dropped_unverified_quote"] += dropped
        # Lock only the write phase. A page with no previous facts also needs
        # serialization, or two simultaneous ingests can both insert copies.
        s.scalar(select(Subject.id).where(Subject.id == sub.id).with_for_update())
        old = list(
            s.scalars(
                select(KnowledgeItem)
                .with_for_update()
                .execution_options(populate_existing=True)
                .where(
                    KnowledgeItem.subject_id == sub.id,
                    KnowledgeItem.source_type == "website",
                    KnowledgeItem.source_ref == pg.url,
                    KnowledgeItem.superseded_by.is_(None),
                )
            )
        )
        protected = _corrected_sources(s, sub.id, pg.url)
        new_ids = []
        seen = set()
        for f in facts:
            quote, content = _key(f.quote), _key(f.content)
            if quote in protected or content in protected:
                stats["skipped_corrected"] += 1
                continue
            if (f.category, content) in seen:
                continue
            seen.add((f.category, content))
            it = add_knowledge(
                s, sub.id, f.category, f.title[:200], f.content, "website", pg.url, f.quote
            )
            new_ids.append(it.id)
            stats["facts"] += 1
        if new_ids:
            for o in old:
                o.superseded_by = new_ids[0]
        s.commit()  # 每页提交：不长时间占锁，中途失败也保留已完成的页面
        log.info(
            "ingest page %s/%s %s: %s facts, %s dropped, %.1fs",
            idx,
            len(pages),
            pg.url.split("?")[0].split("#")[0],
            len(new_ids),
            dropped,
            _time.time() - _t0,
        )
    if failed_pages == len(pages):
        raise RuntimeError(
            f"全部 {len(pages)} 个页面的事实抽取都失败（模型输出不可解析），本次未写入任何事实；请重试或检查模型配置"
        )
    return stats
