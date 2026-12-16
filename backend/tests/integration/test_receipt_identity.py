"""Public evidence must point to the reviewed text and one post per subject."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier

import pytest
from sqlalchemy import select, text

from geo.publish.guard import subject_caps
from geo.publish.manual import ManualPublishError, readback, register_manual_publication
from geo.storage.db import engine, session_scope
from geo.storage.models import ChannelAccount, ContentItem, ContentVersion, Publication
from geo.subjects.service import get_or_create_subject
from tests.content_helpers import GATE_OK

TITLE = "录音前的准备工作"
BODY = "第一步是准备没有人声的伴奏，第二步是确认录音版本，第三步是核实录音时间。"
URL = "https://www.douyin.com/note/12345678"


def item(s, sid):
    it = ContentItem(subject_id=sid, status="ready", current_version=1)
    s.add(it)
    s.flush()
    s.add(
        ContentVersion(
            item_id=it.id,
            version=1,
            title=TITLE,
            body_html="<p>" + BODY + "</p>",
            check_report=GATE_OK,
        )
    )
    s.flush()
    return it


@pytest.fixture
def case():
    with engine().begin() as c:
        c.execute(text("TRUNCATE subject CASCADE"))
    with session_scope() as s:
        from tests.media_helpers import give_media

        sub = get_or_create_subject(s, "Demo")
        give_media(s, sub)
        s.add(
            ChannelAccount(
                subject_id=sub.id,
                channel_key="douyin",
                handle="example",
                role="secondary",
                declaration_status="not_required",
            )
        )
        return [item(s, sub.id).id for _ in range(3)]


def page(url):
    return {"ok": True, "title": TITLE, "text": BODY}


def register(s, cid, title=None, body=None, url=URL, fetch=page):
    return register_manual_publication(
        s, s.get(ContentItem, cid), "douyin", url, title, body, False, fetchers=(fetch,)
    )


@pytest.mark.parametrize(
    "title,body", [("明天去爬山", None), (None, "带好衣物和饮水，周六出发。"), (TITLE, "第一步")]
)
def test_unrelated_manual_text_cannot_replace_reviewed_evidence(case, title, body):
    with session_scope() as s:
        with pytest.raises(ManualPublishError, match="已审核"):
            register(
                s,
                case[0],
                title,
                body,
                fetch=lambda _: {"ok": True, "title": title or TITLE, "text": body or BODY},
            )
        assert not s.scalar(select(Publication))


def test_reviewed_excerpt_cannot_shorten_verification(case):
    with session_scope() as s:
        pub = register(s, case[0], TITLE, BODY[:18])
        assert pub.verification == "passed" and pub.declaration["published_body_head"] == BODY


def test_same_title_without_body_is_insufficient():
    other = lambda _: {"ok": True, "title": TITLE, "text": "去爬山，请自备食品和饮用水。"}
    assert readback(URL, TITLE, BODY, fetchers=(other,))["result"] == "failed"


def test_same_canonical_post_cannot_be_credited_twice(case):
    with session_scope() as s:
        register(s, case[0])
        with pytest.raises(ManualPublishError, match="已登记"):
            register(s, case[1], url="https://www.douyin.com/video/12345678?from=share")


def test_different_drafts_cannot_race_to_credit_the_same_post(case):
    door = Barrier(2)

    def wait(url):
        door.wait(timeout=8)
        return page(url)

    def write(cid):
        try:
            with session_scope() as s:
                return register(s, cid, fetch=wait).verification
        except ManualPublishError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(write, case[:2])) == ["conflict", "passed"]


def test_second_channel_counts_toward_subject_week(case):
    with session_scope() as s:
        now = datetime.now(UTC)
        for i, cid in enumerate(case):
            s.add(
                Publication(
                    item_id=cid,
                    target_key="douyin",
                    slug=str(i),
                    remote_url=URL + str(i),
                    verification="passed",
                    remote_state="published",
                    updated_at=now,
                )
            )
        s.flush()
        first = s.get(ContentItem, case[0])
        assert not subject_caps(s, first, "douyin", now)
        assert any(
            issue.startswith("subject_weekly_cap") for issue in subject_caps(s, first, "weibo", now)
        )


def test_changed_content_while_reading_blocks_registration(case):
    def change(url):
        with session_scope() as other:
            it = other.get(ContentItem, case[0])
            it.status = "needs_revision"
        return page(url)

    with session_scope() as s, pytest.raises(ManualPublishError):
        register(s, case[0], fetch=change)


def test_changed_account_while_reading_blocks_registration(case):
    def change(url):
        with session_scope() as other:
            account = other.scalar(select(ChannelAccount).where(ChannelAccount.handle == "example"))
            account.status = "paused"
        return page(url)

    with session_scope() as s, pytest.raises(ManualPublishError, match="已变化"):
        register(s, case[0], fetch=change)
