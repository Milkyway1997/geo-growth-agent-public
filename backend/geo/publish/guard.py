"""发布守卫：账号状态、声明要求、节奏上限、与近期内容的相似度、内容是否通过检查。
任何一条不满足都返回原因并拒绝；原因是给负责人看的，不是让系统绕过的。"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from geo.publish.evidence import is_cadence, live_publication_filters
from geo.storage.models import (
    Action,
    ChannelAccount,
    ContentItem,
    ContentVersion,
    Publication,
    Subject,
)

SIMILARITY_LIMIT = 0.6  # 与近期已发布内容的相似度（字二元组 Jaccard）超过则视为重复
RECENT_DAYS = 30
# 账号保护：同一账号两次发布至少间隔 MIN_GAP_H 小时；
# 新登记的账号前 WARMUP_DAYS 天每周最多 WARMUP_WEEKLY_CAP 篇（新号高频发营销内容最容易被限流/封号）。
MIN_GAP_H = 24
WARMUP_DAYS = 14
WARMUP_WEEKLY_CAP = 2
# 白帽节奏（v2 计划，2026-12-11）：清朗专项点名“GEO 恶意营销/批量同质”、小红书 GEO 禁令、上海指引禁止“制造多个独立来源
# 支持同一结论的假象”。每个对象每周跨渠道最多 SUBJECT_WEEKLY_CAP 篇；同一篇内容最多发到 MAX_CHANNELS_PER_ITEM 个渠道。
SUBJECT_WEEKLY_CAP = 3
MAX_CHANNELS_PER_ITEM = 2


def _bigrams(t: str) -> set[str]:
    t = re.sub(r"<[^>]+>|[\s\W_]+", "", t or "")
    return {t[i : i + 2] for i in range(len(t) - 1)}


def similarity(a: str, b: str) -> float:
    x, y = _bigrams(a), _bigrams(b)
    return len(x & y) / len(x | y) if x and y else 0.0


class AccountPickError(ValueError):
    pass


def pick_account(
    s: Session, subject_id, channel_key: str, account_id=None
) -> ChannelAccount | None:
    """选用于发布检查的账号。指定 account_id 时只用它（须属于该对象和渠道）；
    否则按：可用副账号 → 其它副账号（暂停/登录失效，让守卫说出真实原因）→ 主账号（守卫会拒绝）。"""
    from geo.channels.registry import load

    if channel_key not in load()["channels"]:
        raise AccountPickError(f"unknown_channel：未知渠道 {channel_key}")
    q = select(ChannelAccount).where(
        ChannelAccount.subject_id == subject_id, ChannelAccount.channel_key == channel_key
    )
    if account_id is not None:
        a = s.scalar(q.where(ChannelAccount.id == account_id))
        if a is None:
            raise AccountPickError("account_not_found：该账号不属于这个对象或渠道")
        return a
    return s.scalar(
        q.order_by(
            (ChannelAccount.role == "secondary").desc(),
            (ChannelAccount.status == "active").desc(),
            ChannelAccount.created_at,
        )
    )


def account_out(a: ChannelAccount | None) -> dict | None:
    if a is None:
        return None
    return {"id": str(a.id), "handle": a.handle, "role": a.role, "status": a.status}


def recent_subject_count(s: Session, subject_id, now: datetime, *, exclude=None) -> int:
    q = (
        s.query(Publication)
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .filter(
            ContentItem.subject_id == subject_id,
            *live_publication_filters(),
            Publication.updated_at >= now - timedelta(days=7),
        )
    )
    if exclude is not None:
        item_id, target = exclude
        q = q.filter((Publication.item_id != item_id) | (Publication.target_key != target))
    return q.count()


def subject_caps(s: Session, item: ContentItem, channel_key: str, now: datetime) -> list[str]:
    """对象级上限与跨渠道计划共享同一个滚动七天窗口。"""
    why: list[str] = []
    live = live_publication_filters()
    subj_week = recent_subject_count(s, item.subject_id, now, exclude=(item.id, channel_key))
    if subj_week >= SUBJECT_WEEKLY_CAP:
        why.append(
            f"subject_weekly_cap：该对象近 7 天跨渠道已发 {subj_week} 篇，达到上限 {SUBJECT_WEEKLY_CAP}（少而真，不批量铺稿）"
        )
    chans = {
        k
        for (k,) in s.execute(
            select(Publication.target_key).where(Publication.item_id == item.id, *live)
        ).all()
    } - {channel_key}
    if len(chans) >= MAX_CHANNELS_PER_ITEM:
        why.append(
            f"same_content_multi_channel：同一篇内容已发到 {len(chans)} 个渠道（{'、'.join(sorted(chans))}），"
            f"最多 {MAX_CHANNELS_PER_ITEM} 个（不制造“多个独立来源”的假象）"
        )
    return why


def check_cms_target_allowed(
    s: Session, item: ContentItem, ver: ContentVersion, target_key: str, declaration: dict
) -> list[str]:
    """生产 CMS 目标（不是渠道副账号）的发布守卫：内容层规则（门槛/归档/价格联系方式/促销/绝对化/敏感背书）
    + AI 声明要求已核实 + 对象级上限。测试目标不走这里（测试环境不公开、不占真实额度）。"""
    why = [w for w in check_publish_allowed(s, item, ver, None) if not w.startswith("no_account")]
    if (declaration or {}).get("requirement_status", "unknown") == "unknown":
        why.append("declaration_unknown：该目标对 AI 生成内容的声明要求未核实，先核实再发布")
    return why + subject_caps(s, item, target_key, datetime.now(UTC))


def check_publish_allowed(
    s: Session,
    item: ContentItem,
    ver: ContentVersion,
    account: ChannelAccount | None,
    now: datetime | None = None,
    check_cadence: bool = True,
) -> list[str]:
    now = now or datetime.now(UTC)
    why: list[str] = []
    from geo.content.quality import plan_archived_block, publish_block

    if (
        not ver
        or ver.item_id != item.id
        or ver.version != item.current_version
        or (account and account.subject_id != item.subject_id)
    ):
        return ["evidence_mismatch：请核对所属对象、账号与稿件版本"]
    if blk := publish_block(item.status, ver.check_report if ver else None):
        # 与发布接口、图文包同一口径（回归：guard 曾只返回声明问题，没有门槛结果）
        why.append(
            blk
            if not blk.startswith("content_not_ready")
            else "content_not_ready：内容未通过事实检查/可发布门槛"
        )
    if item.action_id:
        act = s.get(Action, item.action_id)
        if not act or act.subject_id != item.subject_id:
            return ["evidence_mismatch：行动与内容对象不一致"]
        if arch := plan_archived_block(act.status):
            why.append(arch)
    # 图文渠道无真实图片不发（负责人要求图文并茂；系统不生成“实拍”）
    from geo.content.media import assets as media_assets
    from geo.content.quality import AI_SELF, CONTACT, PRICE, PROMO
    from geo.publish.package import formats

    fmt = formats().get(account.channel_key if account else "") or {}
    need = int(fmt.get("min_images", 0))
    if need:
        have = len([a for a in media_assets(s, item.subject_id) if a.use != "logo"])
        if have < need:
            why.append(
                f"no_images：{fmt.get('name', '')}图文至少需要 {need} 张真实图片，素材库现有 {have} 张（请上传或从官网收图）"
            )
    body_txt = re.sub(r"<[^>]+>", " ", ver.body_html or "")
    if PRICE.search(f"{ver.title} {body_txt}") or CONTACT.search(f"{ver.title} {body_txt}"):
        why.append("price_or_contact：正文含具体价格或联系方式（负责人要求不写），请重新起草")
    if m := PROMO.search(f"{ver.title} {body_txt}"):
        why.append(f"promo_wording：含促销/报价类说法“{m.group(0)}”（负责人要求不写），请重新起草")
    if m := AI_SELF.search(f"{ver.title} {body_txt}"):
        why.append(
            f"ai_self_statement：正文含 AI 生成自述“{m.group(0)}”（负责人 2026-12-15：正文绝不出现，AI 声明只走平台控件）"
        )
    from geo.publish.package import ABS

    if m := ABS.search(f"{ver.title} {body_txt}"):
        why.append(
            f"absolute_wording：含绝对化/承诺用语“{m.group(0)}”（广告法与平台规范风险），请修改"
        )
    from geo.content.quality import SENSITIVE

    if m := SENSITIVE.search(f"{ver.title} {body_txt}"):
        why.append(
            f"sensitive_endorsement：含与政府/国企/国家活动相关的背书或关系表述“{m.group(0)}”（平台审核风险），请修改"
        )
    if account is None:
        return [*why, "no_account：该渠道还没有登记账号"]
    if account.role == "main":
        why.append(
            "main_account：主账号不由系统发布（负责人决定：只用副账号跑循环，避免影响主账号）"
        )
    if account.status != "active":
        why.append(
            f"account_{account.status}：账号状态为 {account.status}（登录失效需真人处理，暂停期间不发布）"
        )
    if account.declaration_status == "unknown":
        why.append(
            "declaration_unknown：该渠道对 AI 生成内容的声明要求未核实，先核实再发布（可存草稿）"
        )
    since = now - timedelta(days=7)
    live = live_publication_filters()
    why += subject_caps(s, item, account.channel_key, now)
    n = (
        s.query(Publication)
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .filter(
            ContentItem.subject_id == item.subject_id,
            Publication.target_key == account.channel_key,
            *live,
            Publication.updated_at >= since,
        )
        .count()
    )
    cap = account.weekly_cap
    created = account.created_at
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    if created is not None and now - created < timedelta(days=WARMUP_DAYS):
        cap = min(cap, WARMUP_WEEKLY_CAP)
    if n >= cap:
        why.append(
            f"weekly_cap：近 7 天已发 {n} 篇，达到该账号上限 {cap}"
            + ("（新账号预热期）" if cap < account.weekly_cap else "")
        )
    last = s.scalar(
        select(Publication.updated_at)
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .where(
            ContentItem.subject_id == item.subject_id,
            Publication.target_key == account.channel_key,
            *live,
            Publication.item_id != item.id,
        )
        .order_by(Publication.updated_at.desc())
        .limit(1)
    )
    if last is not None:
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        if now - last < timedelta(hours=MIN_GAP_H):
            why.append(
                f"min_gap：距该渠道上次发布不足 {MIN_GAP_H} 小时（同一账号不连续发，降低被判营销号的风险）"
            )
    # Only the published revision was public. If its identity is missing
    # or broken, preserve the conservative check over all historical drafts.
    actual = aliased(ContentVersion)
    has_published_version = (
        select(actual.id)
        .where(
            actual.item_id == Publication.item_id, actual.version == Publication.published_version
        )
        .correlate(Publication)
        .exists()
    )
    recent = s.execute(
        select(ContentVersion.title, ContentVersion.body_html)
        .join(Publication, Publication.item_id == ContentVersion.item_id)
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .where(
            ContentItem.subject_id == item.subject_id,
            ContentItem.id != item.id,
            *live,
            (ContentVersion.version == Publication.published_version) | ~has_published_version,
            Publication.updated_at >= now - timedelta(days=RECENT_DAYS),
        )
    ).all()
    new_text = f"{ver.title}{ver.body_html}"
    for t, b in recent:
        sim = similarity(new_text, f"{t}{b}")
        if sim >= SIMILARITY_LIMIT:
            why.append(
                f"too_similar：与近 {RECENT_DAYS} 天已发布内容《{t[:20]}》相似度 {sim:.2f}（≥{SIMILARITY_LIMIT}），不重复发布"
            )
            break
    # 与主账号近期发布内容也不得雷同（避免副账号复制主账号内容，被平台判为搬运/矩阵号）
    sub = s.get(Subject, item.subject_id)
    for post in ((sub.profile or {}).get("main_account_posts") or [])[:200]:
        sim = similarity(new_text, f"{post.get('title', '')}{post.get('text', '')}")
        if sim >= SIMILARITY_LIMIT:
            why.append(
                f"too_similar_to_main：与主账号内容《{str(post.get('title', ''))[:20]}》相似度 {sim:.2f}，副账号不复制主账号内容"
            )
            break
    if not check_cadence:
        why = [r for r in why if not is_cadence(r)]
    return why
