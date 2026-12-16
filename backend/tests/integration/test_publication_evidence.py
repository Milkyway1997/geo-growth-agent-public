"""Manual handoff, public readback and receipt immutability. No public HTTP."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from geo.publish.manual import (
    ManualPublishError,
    fetch_http,
    readback,
    recheck,
    register_manual_publication,
)
from geo.storage.db import engine, session_scope
from geo.storage.models import ChannelAccount, ContentItem, ContentVersion, Publication
from geo.subjects.service import get_or_create_subject
from tests.content_helpers import GATE_OK

URL = "https://x.com/example/status/42"
TITLE = "Before your session"
CAPTION = (
    "Check that the backing track and microphone levels are balanced. "
    "Listen to a test take before recording a full song. Reply with questions."
)


def page(text=CAPTION, title=TITLE):
    return lambda _: {"ok": True, "status_code": 200, "title": title, "text": text}


@pytest.fixture
def prepared():
    with engine().begin() as c:
        c.execute(text("TRUNCATE subject CASCADE"))
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://example.org", "北京")
        item = ContentItem(subject_id=sub.id, status="ready", current_version=1)
        account = ChannelAccount(
            subject_id=sub.id,
            channel_key="x",
            handle="example",
            role="secondary",
            declaration_status="required",
        )
        s.add_all([item, account])
        s.flush()
        revision(s, item, 1)
        try:
            yield s, item
        finally:
            s.rollback()


def revision(s, item, version):
    item.current_version = version
    item.brief = {"packages": {"x": {"ok": True, "caption": CAPTION, "content_version": version}}}
    s.add(
        ContentVersion(
            item_id=item.id,
            version=version,
            title=TITLE,
            body_html="<p>Check levels before recording.</p>",
            check_report=GATE_OK,
        )
    )
    s.flush()


def register(s, item, *, url=URL, fetch=None, **kw):
    return register_manual_publication(
        s, item, "x", url, None, None, True, fetchers=(fetch or page(),), **kw
    )


@pytest.mark.parametrize(
    "url,wall",
    [
        (URL, "Log in to view this post"),
        ("https://instagram.com/p/Example/", "Sign in to continue"),
        ("https://www.tiktok.com/@example/photo/1", "Verify you are human"),
        ("https://www.douyin.com/note/1", "内容审核中"),
    ],
)
def test_login_or_moderation_wall_has_priority_over_previews(url, wall):
    def forbidden(_):
        pytest.fail("do not continue on a login or moderation challenge")

    result = readback(url, TITLE, CAPTION, (page(wall + " " + CAPTION), forbidden))
    assert result["result"] == "pending" and result["login_wall"]


def test_common_opening_cannot_verify_another_caption():
    other = CAPTION[:95] + "Try a different arrangement."
    assert readback(URL, TITLE, CAPTION, (page(other),))["result"] != "passed"


@pytest.mark.parametrize("target", ["https://x.com/example/status/99", "https://example.org/"])
def test_readback_does_not_follow_another_post_or_channel(target):
    calls = []

    def respond(req):
        calls.append(str(req.url))
        if len(calls) == 1:
            return httpx.Response(302, headers={"Location": target})
        return httpx.Response(200, text=CAPTION)

    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        result = fetch_http(URL, client)
        assert not result["ok"] and calls == [URL]


def test_redirect_to_canonical_social_url_is_readable():
    def respond(req):
        if req.url.host == "twitter.com":
            return httpx.Response(301, headers={"Location": URL})
        return httpx.Response(200, text=CAPTION)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert fetch_http("https://twitter.com/example/status/42", client)["ok"]


def test_recheck_updates_same_version_without_redating_publication(prepared):
    s, item = prepared
    published = datetime.now(UTC) - timedelta(days=3)
    pub = register(s, item, published_at=published, fetch=page("Log in to continue"))
    assert pub.verification == "pending" and item.status == "ready"
    recheck(s, pub, fetchers=(page(),))
    assert pub.verification == "passed" and item.status == "published"
    assert pub.updated_at == published and pub.verified_at > published


def test_pending_replacement_never_inherits_another_version_date(prepared):
    s, item = prepared
    old = datetime.now(UTC) - timedelta(days=3)
    pub = register(s, item, published_at=old, fetch=page("Log in to continue"))
    revision(s, item, 2)
    now = datetime.now(UTC)
    current = register(s, item, url="https://x.com/example/status/99")
    assert current.id == pub.id and current.published_version == 2 and current.updated_at >= now


def test_unchanged_receipt_is_idempotent_and_cannot_be_downgraded(prepared):
    s, item = prepared
    published = datetime.now(UTC) - timedelta(days=2)
    pub = register(s, item, published_at=published)
    first_check = pub.verified_at
    again = register(s, item, url=URL + "?utm_source=sample", fetch=page("Log in to continue"))
    assert again.id == pub.id and again.verification == "passed"
    assert again.updated_at == published and again.verified_at == first_check


@pytest.mark.parametrize("change", ["time", "version", "url", "account"])
def test_verified_receipt_cannot_be_rebound(prepared, change):
    s, item = prepared
    pub = register(s, item)
    verified = pub.verified_at
    args = {}
    if change == "version":
        revision(s, item, 2)
    elif change == "time":
        args["published_at"] = datetime.now(UTC) - timedelta(days=3)
    elif change == "url":
        args["url"] = "https://x.com/example/status/99"
    else:
        acct = ChannelAccount(
            subject_id=item.subject_id,
            channel_key="x",
            handle="other",
            role="secondary",
            declaration_status="required",
        )
        s.add(acct)
        s.flush()
        args["account_id"] = acct.id
    with pytest.raises(ManualPublishError):
        register(s, item, **args)
    assert pub.verified_at == verified and pub.remote_url == URL and pub.published_version == 1


def test_missing_approved_copy_does_not_leave_an_empty_receipt(prepared):
    s, item = prepared
    item.brief = {}
    with pytest.raises(ManualPublishError):
        register(s, item)
    assert s.query(Publication).count() == 0


@pytest.mark.parametrize(
    "url",
    [
        "https://[bad/status/123",
        "https://x.com/example/status/42;metadata",
        "https://x.com/example/status/42\n",
    ],
)
def test_invalid_permalink_is_a_validation_error(prepared, url):
    with pytest.raises(ManualPublishError):
        register(*prepared, url=url)


def test_late_receipt_cannot_replace_a_concurrent_verification(prepared):
    s, item = prepared
    s.commit()
    other_url = "https://x.com/example/status/43"

    def concurrent(_):
        with session_scope() as other:
            register(other, other.get(ContentItem, item.id), url=other_url)
        return page()(URL)

    with pytest.raises(ManualPublishError):
        register(s, item, fetch=concurrent)
    assert s.query(Publication).one().remote_url == other_url


def test_stale_recheck_does_not_validate_a_replaced_link(prepared):
    s, item = prepared
    pub = register(s, item, fetch=page("Log in to view"))
    s.commit()
    other_url = "https://x.com/example/status/43"

    def replace(_):
        with session_scope() as other:
            register(
                other, other.get(ContentItem, item.id), url=other_url, fetch=page("Sign in to view")
            )
        return page()(URL)

    recheck(s, pub, fetchers=(replace,))
    s.refresh(pub)
    assert pub.remote_url == other_url and pub.verification == "pending"


@pytest.mark.parametrize("status", [401, 403, 404, 429])
def test_explicit_denial_stops_readback(status):
    def blocked(_):
        return {"ok": False, "status_code": status}

    assert readback(URL, TITLE, CAPTION, (blocked, page()))["result"] == "pending"


def test_recheck_never_promotes_a_newer_draft(prepared):
    s, item = prepared
    pub = register(s, item, fetch=page("Log in to continue"))
    revision(s, item, 2)
    recheck(s, pub, fetchers=(page(),))
    assert pub.verification == "passed" and item.status == "ready"


def test_recheck_does_not_trust_a_truncated_legacy_caption(prepared):
    s, item = prepared
    pub = register(s, item, fetch=page("Log in to continue"))
    text = "x" * 400
    pub.declaration = {"mode": "semi", "published_title": TITLE, "published_body_head": text}
    s.flush()
    recheck(s, pub, fetchers=(page(text + " unrelated ending"),))
    assert pub.verification != "passed"


def test_social_title_alone_cannot_verify_a_hidden_post():
    def respond(req):
        return httpx.Response(
            200, text=f"<html><head><title>{CAPTION}</title></head><body>Other</body></html>"
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = readback(URL, TITLE, CAPTION, (lambda url: fetch_http(url, client),))
    assert result["result"] != "passed"


def test_stored_package_requires_boolean_approval(prepared):
    s, item = prepared
    item.brief = {"packages": {"x": {"ok": "false", "caption": CAPTION, "content_version": 1}}}
    with pytest.raises(ManualPublishError):
        register(s, item)


@pytest.mark.parametrize(
    "url",
    [
        URL,
        "https://twitter.com/example/status/42",
        "https://www.instagram.com/p/Example/",
        "https://www.tiktok.com/@example/photo/42",
    ],
)
def test_default_social_readback_has_no_network(monkeypatch, url):
    from geo.publish import manual

    def forbidden(_):
        pytest.fail("no generic social readback")

    monkeypatch.setattr(manual, "fetch_http", forbidden)
    monkeypatch.setattr(manual, "fetch_rendered", forbidden)
    result = readback(url, TITLE, CAPTION)
    assert result["result"] == "pending" and result["error"] == "official_readback_required"


def test_user_registration_and_recheck_stay_pending_without_approved_adapter(prepared, monkeypatch):
    from geo.publish import manual

    def forbidden(_):
        pytest.fail("no generic social readback")

    monkeypatch.setattr(manual, "fetch_http", forbidden)
    monkeypatch.setattr(manual, "fetch_rendered", forbidden)
    s, item = prepared
    pub = register_manual_publication(s, item, "x", URL, None, None, True)
    assert pub.verification == "pending" and pub.remote_state == "pending"
    recheck(s, pub)
    assert pub.verification == "pending" and item.status == "ready" and pub.verified_at is None
    assert pub.declaration["readback"]["error"] == "official_readback_required"
