"""半自动发布登记：真人在副账号后台粘贴发布后，把线上链接登记回系统；系统**未登录**回读该链接核对。

规则：
- 只接受副账号（role=secondary）所在渠道；链接域名必须属于该渠道（防止登记错平台）。
- 发布守卫在登记时重跑：与发布接口/Agent/内容列表同一口径，有违规就拒绝登记（不污染发布账本、不占周上限）；
  回读未通过不写“已发布”，只停在待核对，核对通过后才算已发布/排复测。
- 声明：账号 declaration_status=required 时，登记人必须确认已按平台功能标注 AI 生成；unknown 不默认为不需要。
- 目前 TikTok、Instagram、X 缺少已授权的官方回读接口，登记和复核均保持 pending。
- 其他渠道先普通 HTTP 读取，读不到正文再用无登录的无头浏览器渲染一次。
  海外社交平台要求完整文案匹配，其他渠道要求正文证据，只有标题吻合不足以通过。
  打不开/要登录/审核中 → pending（平台审核可能要几小时，稍后重试核对）。
- 只有 passed 才安排复测；“真人说发了”不等于“已发布核对通过”。
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.channels.registry import channel_of
from geo.publish.evidence import is_cadence
from geo.publish.guard import (
    AccountPickError,
    _bigrams,
    check_publish_allowed,
    pick_account,
)
from geo.storage.models import ChannelAccount, ContentItem, ContentVersion, Publication, Subject

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) GEO-Agent/0.1 readback"
MATCH_MIN = 0.3
SOCIAL_HOSTS = {
    "x": {"x.com", "www.x.com", "twitter.com", "www.twitter.com"},
    "instagram": {"www.instagram.com", "instagram.com"},
    "tiktok": {"www.tiktok.com", "tiktok.com"},
}
SOCIAL_PATHS = {
    "x": r"/[A-Za-z0-9_]+/status/\d+/?",
    "instagram": r"/(?:p|reel)/[A-Za-z0-9_-]+/?",
    "tiktok": r"/@[\w.]+/(?:photo|video)/\d+/?",
}


def caption_matches(body: str, text: str) -> bool:
    """Match the full reviewed caption. Reused opening lines are not unique evidence."""

    def normalize(s):
        return re.sub(r"\s+", "", s.casefold())

    caption = normalize(body)
    return len(caption) >= 16 and caption in normalize(text)


LOGIN_WALL = re.compile(
    r"登录后查看|请先登录|扫码登录|内容审核中|内容不存在|已被删除|访问异常|验证码|"
    r"log in to|sign (?:in|up) to|verify you are human|this post is unavailable|under review",
    re.IGNORECASE,
)


# Detect a restriction on the article before removing incidental login controls.
# The comment prompt is specific to comments and does not restrict the article.
LOGIN_REQUIRED = re.compile(
    r"请先(?:扫码|验证码|密码)?登录|登录(?:后|才)(?:才能|才可|即可|方可|可)?"
    r"(?:查看(?!更多(?:精彩)?评论)|可见|阅读|继续(?:阅读|查看|观看)|观看|解锁全文)"
)


# Incidental sign-in controls do not prove the article is restricted.
LOGIN_OVERLAY = re.compile(
    r"登录后查看更多(?:精彩)?评论|登录后免费畅享高清视频|扫码登录|验证码登录|密码登录|获取验证码|"
    r"登录其他账号|登录即代表同意"
)


class ManualPublishError(ValueError):
    pass


def _text(html: str) -> tuple[str, str]:
    soup = BeautifulSoup(html or "", "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    title = (soup.title.string or "").strip() if soup.title and soup.title.string else ""
    if soup.title:
        soup.title.decompose()
    return title, re.sub(r"\s+", " ", (soup.body or soup).get_text(" ")).strip()


def _plain(html: str) -> str:
    return re.sub(r"\s+", "", BeautifulSoup(html or "", "html.parser").get_text(""))


def match_page(page_title: str, page_text: str, title: str, body: str) -> dict:
    hay = re.sub(r"\s+", "", f"{page_title}{page_text}")
    t = re.sub(r"\s+", "", title or "")
    title_hit = bool(t) and t[: min(len(t), 20)] in hay
    head = _plain(body)[:200]
    hb, pb = _bigrams(head), _bigrams(page_text)
    overlap = round(len(hb & pb) / len(hb), 3) if hb else 0.0
    return {"title_found": title_hit, "body_overlap": overlap, "shared_bigrams": len(hb & pb)}


def _same_destination(url: str, destination: str) -> bool:
    """HTTP 跳转逐次核对，社交渠道只允许同一作品的规范链接。"""
    try:
        origin, target = urlparse(url), urlparse(destination)
        if target.scheme not in ("https", origin.scheme) or target.username is not None:
            return False
        channel = channel_of(origin.hostname or "")
        if not channel:
            return target.netloc == origin.netloc  # 本地测试 CMS
        if not target.hostname or target.netloc.lower() != target.hostname:
            return False
        if channel in SOCIAL_PATHS:
            return (
                target.hostname in SOCIAL_HOSTS[channel]
                and not target.params
                and target.path.rstrip("/") == origin.path.rstrip("/")
            )
        from geo.publish.evidence import content_key

        original = content_key(url)
        return channel_of(target.hostname) == channel and (
            original.startswith("url:") or original == content_key(destination)
        )
    except ValueError:
        return False


def fetch_http(url: str, client: httpx.Client | None = None) -> dict:
    c = client or httpx.Client(timeout=15, headers={"User-Agent": UA})
    try:
        current = url
        for _ in range(6):
            r = c.get(current, follow_redirects=False)
            if r.next_request is None:
                break
            current = str(r.next_request.url)
            if not _same_destination(url, current):
                return {"ok": False, "status_code": r.status_code, "error": "redirect_blocked"}
        else:
            return {"ok": False, "status_code": r.status_code, "error": "redirect_limit"}
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        return {"ok": False, "status_code": None, "error": type(e).__name__}
    finally:
        if client is None:
            c.close()
    title, text = _text(r.text)
    return {
        "ok": r.status_code == 200,
        "status_code": r.status_code,
        "title": title,
        "text": text[:20000],
        "via": "http",
    }


def fetch_rendered(url: str) -> dict:
    """无登录、一次性上下文的无头浏览器渲染（不读写任何 profile/cookie）。"""
    try:
        from playwright.sync_api import sync_playwright

        from geo.runners.browser import BROWSER_CHANNEL, CHROMIUM, launch_options

        with sync_playwright() as p:
            opts = launch_options(True, CHROMIUM, BROWSER_CHANNEL)
            opts.pop("viewport", None)
            b = p.chromium.launch(**opts)
            try:
                pg = b.new_page()
                resp = pg.goto(url, wait_until="domcontentloaded", timeout=30000)
                pg.wait_for_timeout(3000)
                code = resp.status if resp else None
                if not _same_destination(url, pg.url):
                    return {"ok": False, "status_code": code, "error": "redirect_blocked"}
                title, text = pg.title(), pg.inner_text("body")[:20000]
            finally:
                b.close()
        return {
            "ok": code == 200,
            "status_code": code,
            "title": title,
            "text": text,
            "via": "rendered",
        }
    except Exception as e:  # noqa: BLE001 浏览器不可用：如实返回，不当作通过
        return {
            "ok": False,
            "status_code": None,
            "error": f"render_unavailable:{type(e).__name__}",
            "via": "rendered",
        }


# Only an affirmative disclosure or a standalone badge counts. An incidental
# mention of AI in the article cannot confirm what was shown by the platform.
AI_LABEL_PUBLIC = re.compile(
    r"(?:(?:本?(?:作品|内容|文章))?(?:采用|包含|含有?|使用)?AI生成内容|"
    r"本?(?:作品|内容|文章)(?:由|为)AI生成|AI辅助创作|人工智能生成)"
)


def label_visible(text: str) -> bool:
    for line in re.split(r"[\n。；;]", text or ""):
        compact = re.sub(r"[\s\u200b-\u200d\ufeff]+", "", line)
        statement = re.split(r"(?:作者|平台|创作)声明[：:]?", compact, maxsplit=1)[-1]
        if AI_LABEL_PUBLIC.fullmatch(statement):
            return True
    return False


def readback(url: str, title: str, body: str, fetchers=None, want_label: bool = False) -> dict:
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return {"result": "pending", "error": "invalid_url"}
    social = channel_of(host) in SOCIAL_PATHS or any(
        host in hosts for hosts in SOCIAL_HOSTS.values()
    )
    if social and not fetchers:
        # 无官方读取权限时只保留登记，不使用通用 HTTP/浏览器；测试可注入合成响应。
        return {"result": "pending", "error": "official_readback_required"}
    fetchers = fetchers or (fetch_http, fetch_rendered)
    last: dict = {}
    verified = None
    overlay = False
    for f in fetchers:
        page = f(url)
        last = {k: v for k, v in page.items() if k != "text"}
        page_title, page_text = page.get("title", ""), page.get("text", "")
        seen = f"{page_title} {page_text}"
        compact = re.sub(r"[\s\u200b-\u200d\ufeff]+", "", seen)
        if LOGIN_REQUIRED.search(compact) or LOGIN_WALL.search(LOGIN_OVERLAY.sub(" ", seen)):
            return verified or {**last, "login_wall": True, "result": "pending"}
        overlay = overlay or bool(LOGIN_OVERLAY.search(seen))
        if page.get("status_code") in (401, 403, 404, 429) or page.get("error") in (
            "redirect_blocked",
            "redirect_limit",
        ):
            return verified or {**last, "result": "pending"}
        if not page.get("ok"):
            continue
        m = match_page(page_title, page_text, title, body)
        last.update(m)
        matches = (
            caption_matches(body, page_text)
            if social
            else m["shared_bigrams"] >= 5
            and m["body_overlap"] >= (MATCH_MIN if m["title_found"] else 0.6)
        )
        if not matches:
            continue
        if verified is None:
            verified = {**last, "result": "passed"}
        if not want_label:
            return verified
        # Only a second view of this same verified work can supply a missing label.
        visible = label_visible(page_text)
        verified["ai_label_visible"] = visible
        if visible:
            verified["ai_label_via"] = page.get("via")
            return verified
    if verified:
        return verified
    if overlay:
        # 页面有登录层而内容没对上：可能是登录层挡住了，不能下“失败”的结论。
        return {**last, "login_overlay": True, "result": "pending"}
    return {**last, "result": "failed" if last.get("ok") else "pending"}


def _permalink(channel_key: str, url: str) -> str:
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:
        raise ManualPublishError("无法解析作品链接") from None
    if (
        parsed.scheme not in ("http", "https")
        or not host
        or parsed.netloc.lower() != host
        or any(ch.isspace() or ord(ch) < 32 for ch in url)
    ):
        raise ManualPublishError("请登记不含账号和端口的公开 http(s) 作品链接")
    if channel_key in SOCIAL_PATHS:
        if (
            parsed.scheme != "https"
            or parsed.params
            or host not in SOCIAL_HOSTS[channel_key]
            or not re.fullmatch(SOCIAL_PATHS[channel_key], parsed.path)
        ):
            raise ManualPublishError("请登记平台公开作品的 HTTPS 永久链接，不接受主页或短链")
        return parsed._replace(fragment="", query="").geturl()
    if channel_of(host) != channel_key:
        raise ManualPublishError(f"链接域名 {host} 不属于渠道 {channel_key}，请检查是否登记错平台")
    return url


def _reviewed_text(item, ver, channel_key, published_title, published_body):
    pack = ((item.brief or {}).get("packages") or {}).get(channel_key) or {}
    if pack.get("content_version") != item.current_version or pack.get("ok") is not True:
        pack = {}
    if channel_key in SOCIAL_PATHS:
        if not isinstance(pack.get("caption"), str) or not pack["caption"].strip():
            raise ManualPublishError("请先生成并核对当前版本的英文发布包")
        if published_body and published_body.strip() != pack["caption"].strip():
            raise ManualPublishError("实际文案与已审核的发布包不同，请重新核对")
    title = pack.get("title") or ver.title
    body = pack.get("caption") or pack.get("body") or ver.body_html
    if published_title and _plain(published_title) != _plain(title):
        raise ManualPublishError("实际标题与已审核的标题不同，请重新核对")
    if published_body:
        # An optional excerpt confirms the selected draft. It never becomes
        # the text against which a remote receipt is checked.
        expected = _plain(re.sub(r"\[图\d+\]", "", body))
        actual = _plain(re.sub(r"\[图\d+\]", "", published_body))
        if actual != expected and (len(actual) < 16 or not expected.startswith(actual)):
            raise ManualPublishError("实际文案与已审核的稿件不同，请重新核对")
    return title, body


def _other_receipt(s, item, url):
    from geo.publish.evidence import content_key

    key = content_key(url)
    existing = s.scalars(
        select(Publication.remote_url)
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .where(
            ContentItem.subject_id == item.subject_id,
            Publication.item_id != item.id,
            Publication.remote_url.is_not(None),
        )
    )
    return any(content_key(other) == key for other in existing)


def _account_state(account):
    if not account:
        return None
    return (
        account.id,
        account.role,
        account.status,
        account.mode,
        account.handle,
        account.subject_id,
        account.channel_key,
        account.declaration_status,
        account.verified_entity,
    )


def register_manual_publication(
    s: Session,
    item: ContentItem,
    channel_key: str,
    url: str,
    published_title: str | None,
    published_body: str | None,
    ai_label_applied: bool,
    fetchers=None,
    account_id=None,
    published_at: datetime | None = None,
) -> Publication:
    if published_at is not None:
        p_at = published_at if published_at.tzinfo else published_at.replace(tzinfo=UTC)
        if p_at > datetime.now(UTC) + timedelta(minutes=5):
            raise ManualPublishError(
                "实际发布时间不能晚于现在（补录旧内容请填真实时间；留空=现在）"
            )
        published_at = p_at
    url = _permalink(channel_key, url)
    try:
        acc = pick_account(s, item.subject_id, channel_key, account_id)
    except AccountPickError as e:
        raise ManualPublishError(str(e)) from e
    if acc is None or acc.role != "secondary":
        raise ManualPublishError(
            "指定的是主账号；系统只跟踪副账号发布（主账号不进入实验）"
            if acc is not None and account_id is not None
            else "该渠道没有登记副账号；系统只跟踪副账号发布（主账号不进入实验）"
        )
    if acc.declaration_status == "required" and not ai_label_applied:
        raise ManualPublishError("该平台要求标注 AI 生成内容：请先在平台按功能标注，再登记")
    ver = s.scalar(
        select(ContentVersion).where(
            ContentVersion.item_id == item.id, ContentVersion.version == item.current_version
        )
    )
    if ver is None:
        raise ManualPublishError("找不到当前内容版本，请重新核对")
    # 硬门槛（内容 gate、声明、账号、配图、措辞、归档）与发布前节奏检查分开：
    # 半自动登记是“已发布事实的回填”，节奏/相似度/周上限不应把同渠道连续补录的真实已发内容拒掉；
    # 这些软违规如实记录到 guard_violations（不排复测），硬门槛不过仍 422。
    hard = check_publish_allowed(s, item, ver, acc, check_cadence=False)
    if hard:
        raise ManualPublishError("发布守卫未通过，不能登记：" + "；".join(hard))
    allv = check_publish_allowed(s, item, ver, acc, check_cadence=True)
    violations = [r for r in allv if r not in hard]
    pub = s.scalar(
        select(Publication).where(
            Publication.item_id == item.id, Publication.target_key == channel_key
        )
    )
    if pub is None:
        pub = Publication(
            item_id=item.id,
            target_key=channel_key,
            slug="m-" + hashlib.sha256(url.encode()).hexdigest()[:16],
        )
    title, body = _reviewed_text(item, ver, channel_key, published_title, published_body)
    if pub.verification == "passed":
        # 复测和归因绑定唯一 publication_id，换作品/版本会改写历史证据。
        declaration = pub.declaration or {}
        if (
            pub.remote_url != url
            or pub.published_version != item.current_version
            or declaration.get("account_id", str(acc.id)) != str(acc.id)
            or declaration.get("account") != acc.handle
            or (published_at is not None and pub.updated_at != published_at)
        ):
            raise ManualPublishError("已核对的发布记录不能覆盖，请为新作品单独建立内容")
        return pub
    return record_publication(
        s,
        item,
        pub,
        acc,
        url,
        title,
        body,
        ai_label_applied,
        "semi",
        violations,
        fetchers,
        published_at=published_at,
    )


def _receipt_state(pub: Publication | None) -> tuple | None:
    if pub is None or pub.id is None:
        return None
    return (
        pub.id,
        pub.remote_url,
        pub.published_version,
        pub.verification,
        pub.updated_at,
        pub.declaration or {},
    )


def record_publication(
    s: Session,
    item: ContentItem,
    pub: Publication,
    acc,
    url: str,
    title: str,
    body: str,
    ai_label_applied: bool,
    mode: str,
    violations: list,
    fetchers=None,
    extra: dict | None = None,
    check_domain: bool = True,
    published_at: datetime | None = None,
) -> Publication:
    """回读线上页面并登记发布（半自动登记与 Agent 发布共用）；回读通过且守卫无违规才排复测。"""
    host = urlparse(url).hostname or ""
    if check_domain and channel_of(host) != pub.target_key:
        raise ManualPublishError(f"链接域名 {host} 不属于渠道 {pub.target_key}")
    previous = _receipt_state(pub)
    before = (
        _account_state(acc),
        item.current_version,
        item.status,
        item.subject_id,
        item.action_id,
        (item.brief or {}).get("packages"),
    )
    same = pub.remote_url == url and pub.published_version == item.current_version
    at = published_at or (pub.updated_at if same else None) or datetime.now(UTC)
    rb = readback(url, title, body, fetchers, want_label=ai_label_applied)
    if mode in {"semi", "agent"}:
        # Serialize post identity across *different* drafts after network I/O.
        # All writers take subject, draft, account, receipt locks in this order.
        s.scalar(select(Subject.id).where(Subject.id == item.subject_id).with_for_update())
        s.refresh(item, with_for_update=True)
        current_acc = s.get(ChannelAccount, acc.id, populate_existing=True, with_for_update=True)
        if before != (
            _account_state(current_acc),
            item.current_version,
            item.status,
            item.subject_id,
            item.action_id,
            (item.brief or {}).get("packages"),
        ):
            raise ManualPublishError("核对期间内容或发布记录已变化，请刷新后重试")
        current = s.scalar(
            select(Publication)
            .where(Publication.item_id == item.id, Publication.target_key == pub.target_key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if previous != _receipt_state(current):
            raise ManualPublishError("核对期间内容或发布记录已变化，请刷新后重试")
        if _other_receipt(s, item, url):
            raise ManualPublishError("这条作品链接已登记到本对象的另一篇内容")
        if mode == "semi":
            # Recheck dynamic gates and weekly windows after any competing receipt.
            ver = s.scalar(
                select(ContentVersion)
                .where(
                    ContentVersion.item_id == item.id,
                    ContentVersion.version == item.current_version,
                )
                .execution_options(populate_existing=True)
            )
            if ver is None or check_publish_allowed(s, item, ver, current_acc, check_cadence=False):
                raise ManualPublishError("发布守卫状态已变化，请刷新后重试")
            violations = check_publish_allowed(s, item, ver, current_acc, check_cadence=True)
        if current is None:
            s.add(pub)
    pub.remote_url, pub.remote_id = url, None
    # 只有回读核对通过才算已发布；读不到/对不上停在待核对（不占周上限/不排复测）。
    pub.remote_state = "published" if rb["result"] == "passed" else "pending"
    pub.published_version = item.current_version
    pub.verification = rb["result"]
    pub.verified_at = datetime.now(UTC) if rb["result"] == "passed" else None
    pub.declaration = {
        "requirement_status": acc.declaration_status,
        "actual_result": (
            ("agent_declared" if mode == "agent" else "human_declared")
            if ai_label_applied
            else "not_applied"
        ),
        "methods": ["platform_ai_label"] if ai_label_applied else [],
        "mode": mode,
        "account": acc.handle,
        "account_id": str(acc.id),
        "guard_violations": violations,
        # 只有节奏/历史类软提示才允许事后核对转 live；旧数据里的硬违规（gate/声明等）不能靠 recheck 洗白。
        "cadence_only": bool(violations and all(is_cadence(v) for v in violations)),
        "readback": rb,
        "platform_label_visible": rb.get("ai_label_visible")
        if ai_label_applied and rb["result"] == "passed"
        else None,
        "registered_at": datetime.now(UTC).isoformat(),
        "published_title": title[:200],
        "published_body_head": body if pub.target_key in SOCIAL_PATHS else _plain(body)[:400],
        "caption_complete": pub.target_key in SOCIAL_PATHS,
        **(extra or {}),
    }
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    pub.updated_at = at  # 容量/节奏窗口按真实发布时间；未填则按登记时间
    if rb["result"] == "passed":
        item.status = "published"
    s.flush()
    if rb["result"] == "passed" and not violations:
        from geo.planning.loop import schedule_retests

        schedule_retests(s, pub)
    return pub


def recheck(s: Session, pub: Publication, fetchers=None) -> Publication:
    """平台审核后再次核对（pending/failed → 可能 passed）。"""
    d = pub.declaration or {}
    original = _receipt_state(pub)
    declared = d.get("actual_result") in ("agent_declared", "human_declared")
    body = d.get("published_body_head", "")
    if pub.target_key in SOCIAL_PATHS and not d.get("caption_complete") and len(body) >= 400:
        # 旧版本只保留 400 个字符，不能用截断片段证明整条文案已发布。
        rb = {"result": "pending", "error": "incomplete_caption"}
    else:
        rb = readback(
            pub.remote_url, d.get("published_title", ""), body, fetchers, want_label=declared
        )
    # 与半自动登记保持相同的加锁顺序，延迟回读不能覆盖新登记或重复排复测。
    s.scalar(
        select(Subject.id)
        .join(ContentItem, ContentItem.subject_id == Subject.id)
        .where(ContentItem.id == pub.item_id)
        .with_for_update(of=Subject)
    )
    item = s.get(ContentItem, pub.item_id, populate_existing=True, with_for_update=True)
    s.refresh(pub, with_for_update=True)
    if original != _receipt_state(pub):
        return pub
    if declared and rb["result"] == "passed":
        d = {**d, "platform_label_visible": rb.get("ai_label_visible")}
    if pub.verification == "passed":
        # 已经 passed 的发布不因一次反爬/登录墙被降级（否则会从 live 计数里静默消失、允许超额发布）。
        if rb["result"] != "passed":
            pub.declaration = {
                **d,
                "last_recheck": {
                    "result": rb["result"],
                    "readback": rb,
                    "at": datetime.now(UTC).isoformat(),
                    "kept": "passed",
                },
            }
            s.flush()
            return pub
        new_d = {**d, "readback": rb, "rechecked_at": datetime.now(UTC).isoformat()}
        gv_old = [str(x) for x in (d.get("guard_violations") or [])]
        if gv_old and all(is_cadence(x) for x in gv_old):
            # 旧库只有节奏软违规、已 passed 但缺 cadence_only 的行：补标记，live 过滤才能认出它
            new_d["cadence_only"] = True
        pub.declaration = new_d
        s.flush()
        return pub
    gv = [str(x) for x in (d.get("guard_violations") or [])]
    hard_old = [x for x in gv if not is_cadence(x)]
    if rb["result"] == "passed" and item is not None and _other_receipt(s, item, pub.remote_url):
        hard_old.append("duplicate_receipt")
    if rb["result"] == "passed" and hard_old:
        # 修复前登记的旧记录可能带硬违规（gate/声明等）；不能靠 recheck 变成 live。
        # verification 保持与 remote_state 一致（不写 passed+pending 的矛盾组合），下次 recheck 仍会重新判定。
        pub.verification = "failed"
        pub.remote_state = "pending"
        pub.verified_at = None
        pub.declaration = {
            **d,
            "readback": rb,
            "rechecked_at": datetime.now(UTC).isoformat(),
            "blocked_by_guard": True,
            "hard_violations": hard_old,
        }
        s.flush()
        return pub
    pub.verification = rb["result"]
    pub.verified_at = datetime.now(UTC) if rb["result"] == "passed" else None
    pub.remote_state = "published" if rb["result"] == "passed" else "pending"
    new_d = {**d, "readback": rb, "rechecked_at": datetime.now(UTC).isoformat()}
    if rb["result"] == "passed" and gv and not hard_old:
        # 旧库中只有 min_gap 等节奏软违规的 pending 行：允许转 live，但不排复测（与 P1-1 一致）。
        new_d["cadence_only"] = True
    pub.declaration = new_d
    if (
        rb["result"] == "passed"
        and item
        and item.current_version == pub.published_version
        and item.status == "ready"
    ):
        item.status = "published"
    s.flush()
    if rb["result"] == "passed" and not d.get("guard_violations"):
        from geo.planning.loop import schedule_retests

        schedule_retests(s, pub)
    return pub
