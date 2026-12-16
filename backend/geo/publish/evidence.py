"""Shared post identity and publication qualifications. No network or publishing side effects."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import Row, and_, any_, select
from sqlalchemy.orm import Session

from geo.observations.citations import hostname
from geo.storage.models import ContentItem, ContentVersion, Publication

# 事后登记（半自动）时这些“节奏/历史”类原因记录但不阻断事实回填；内容/声明/账号等硬门槛仍 422。
CADENCE_PREFIXES = (
    "subject_weekly_cap",
    "same_content_multi_channel",
    "weekly_cap",
    "min_gap",
    "too_similar",
    "too_similar_to_main",
)


def is_cadence(value: str) -> bool:
    return re.split(r"[:：]", value, maxsplit=1)[0] in CADENCE_PREFIXES


def live_publication_filters() -> list:
    """算作“已发布”的条件：远端 published 且回读核对通过，并排除测试目标。

    未核对/回读失败的登记不能占周上限、多渠道计数、相似度与账号节奏；
    测试 CMS 不公开、AI 看不到，也不能消耗真实渠道额度。
    """
    from sqlalchemy import cast, func, or_
    from sqlalchemy.dialects.postgresql import JSONB, JSONPATH

    from geo.publish.targets import test_target_keys

    # Cross-check the marker against every reason, including old mixed receipts.
    allowed = "^(" + "|".join(CADENCE_PREFIXES) + ")(:|：|$)"
    invalid = f'strict $[*] ? (@.type() != "string" || !(@ like_regex "{allowed}"))'
    conds = [
        Publication.remote_state == "published",
        Publication.verification == "passed",
        ~Publication.target_key.startswith("test"),
        or_(
            Publication.declaration.is_(None),
            func.jsonb_typeof(Publication.declaration) == "object",
        ),
        # 修复前的旧记录可能“回读 passed + 硬 guard_violations”同时存在；不能算 live。
        # 新软违规记录带 cadence_only=true（P1-1），仍算真实发布。
        or_(
            Publication.declaration.is_(None),
            ~Publication.declaration.has_key("guard_violations"),
            Publication.declaration["guard_violations"] == [],
            and_(
                func.jsonb_typeof(Publication.declaration["guard_violations"]) == "array",
                Publication.declaration.contains({"cadence_only": True}),
                ~func.jsonb_path_exists(
                    Publication.declaration["guard_violations"],
                    cast(invalid, JSONPATH),
                    cast({}, JSONB),
                    True,
                ),
            ),
        ),
    ]
    test_keys = test_target_keys()
    if test_keys:
        conds.append(Publication.target_key.notin_(test_keys))
    return conds


# 平台内容 ID（同一篇在不同域名/版本的链接 → 同一个键）
ID_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"baijiahao\.baidu\.com/s\?(?:[^#]*&)?id=(\d{6,})"), "bjh"),
    (re.compile(r"douyin\.com/(?:note|video)/(\d{6,})"), "dy"),
    (re.compile(r"iesdouyin\.com/share/(?:note|video)/(\d{6,})"), "dy"),
    (re.compile(r"xiaohongshu\.com/(?:explore|discovery/item)/([0-9a-f]{24})"), "xhs"),
    (re.compile(r"zhuanlan\.zhihu\.com/p/(\d{5,})"), "zhp"),
    (re.compile(r"zhihu\.com/(?:question/\d+/)?answer/(\d{5,})"), "zha"),
    (re.compile(r"bilibili\.com/read/(?:mobile/)?(?:cv)?(\d{4,})"), "bili"),
    (re.compile(r"mp\.weixin\.qq\.com/s/([A-Za-z0-9_-]{10,})"), "wx"),
    (re.compile(r"toutiao\.com/(?:article|group|w|i)/?(\d{8,})"), "tt"),
    (re.compile(r"weibo\.(?:com|cn)/(?:\d+|detail|status)/([A-Za-z0-9]{8,})"), "wb"),
]


def norm_url(u: str) -> str:
    raw = (u or "").split("#")[0].strip()
    try:
        parsed = urlsplit(raw if "://" in raw else "//" + raw)
        host = (parsed.hostname or "").removeprefix("www.").rstrip(".")
        port = parsed.port
        if port and (parsed.scheme, port) not in {("https", 443), ("http", 80)}:
            host += f":{port}"
        return host + parsed.path.rstrip("/") + ("?" + parsed.query if parsed.query else "")
    except ValueError:
        return raw


def content_key(url: str) -> str:
    """平台内容 ID 优先；认不出就用规范化链接。"""
    u = url or ""
    try:
        parts = urlsplit(u)
        host = (parts.hostname or "").removeprefix("www.")
    except ValueError:
        return "url:" + norm_url(u)
    if host in ("x.com", "twitter.com", "mobile.twitter.com") and (
        post := re.fullmatch(r"/[\w]+/status/(\d+)/?", parts.path)
    ):
        return "x:" + post[1]
    if host == "instagram.com" and (post := re.fullmatch(r"/(?:p|reel)/([\w-]+)/?", parts.path)):
        return "ig:" + post[1]
    if host == "tiktok.com" and (
        post := re.fullmatch(r"/@[\w.]+/(?:photo|video)/(\d+)/?", parts.path)
    ):
        return "tiktok:" + post[1]
    candidate = host + parts.path
    if host == "baijiahao.baidu.com":
        candidate += "?" + parts.query
    for rx, plat in ID_PATTERNS:
        if (m := rx.match(candidate)) and candidate[m.end() : m.end() + 1] in {"", "/", "&"}:
            return f"{plat}:{m.group(1)}"
    return "url:" + norm_url(u)


def published_at(pub: Publication | Row) -> datetime | None:
    # Manual registrations preserve publication time in updated_at. Legacy
    # records can have a later database timestamp than their verification.
    return min((t for t in (pub.updated_at, pub.verified_at) if t), default=None)


@dataclass(frozen=True)
class VerifiedPublication:
    id: UUID
    subject_id: UUID
    url: str
    title: str
    since: datetime
    search_since: datetime | None


def published_title(version_title: str | None, declaration: dict | None) -> str:
    """An unlinked latest draft must not supply the title of a published work."""
    recorded = declaration.get("published_title") if isinstance(declaration, dict) else None
    return version_title or (recorded if isinstance(recorded, str) else "")


def _search_since(pub: Row) -> datetime | None:
    # The search classifier cannot know a URL is ours before it is registered
    # and verified, even for backdated posts or delayed platform approval.
    since = max(t for t in (pub.updated_at, pub.verified_at) if t)
    declaration = pub.declaration
    if not isinstance(declaration, dict) or "registered_at" not in declaration:
        return since
    try:
        registered = datetime.fromisoformat(declaration["registered_at"])
        return max(since, registered) if registered.tzinfo else None
    except (TypeError, ValueError):
        return None


def verified_publications(
    s: Session, subject_id: UUID, ids: list[UUID] | None = None
) -> list[VerifiedPublication]:
    if ids == []:
        return []
    query = (
        select(
            Publication.id,
            Publication.remote_url,
            Publication.declaration,
            Publication.verified_at,
            Publication.updated_at,
            ContentVersion.title,
        )
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .outerjoin(
            ContentVersion,
            and_(
                ContentVersion.item_id == Publication.item_id,
                ContentVersion.version == Publication.published_version,
            ),
        )
        .where(
            ContentItem.subject_id == subject_id,
            *live_publication_filters(),
            Publication.remote_url.is_not(None),
        )
    )
    if ids is not None:
        query = query.where(Publication.id == any_(ids))
    out = []
    for pub in s.execute(query):
        since = published_at(pub)
        if since and hostname(pub.remote_url, url=True):
            out.append(
                VerifiedPublication(
                    pub.id,
                    subject_id,
                    pub.remote_url,
                    published_title(pub.title, pub.declaration),
                    since,
                    _search_since(pub),
                )
            )
    return out
