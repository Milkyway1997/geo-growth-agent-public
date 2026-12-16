from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from geo.publish.guard import check_publish_allowed, similarity
from geo.storage.db import engine, session_scope
from geo.storage.models import ChannelAccount, ContentItem, ContentVersion, Publication
from geo.subjects.service import get_or_create_subject
from tests.content_helpers import GATE_OK
from tests.media_helpers import give_media


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE channel_account, publication, content_version, content_item, action, subject CASCADE"
            )
        )


def _item(s, sub, title, body, status="ready"):
    it = ContentItem(subject_id=sub.id, action_id=None, status=status, current_version=1)
    s.add(it)
    s.flush()
    v = ContentVersion(item_id=it.id, version=1, title=title, body_html=body, check_report=GATE_OK)
    s.add(v)
    s.flush()
    return it, v


def test_similarity_basic():
    assert similarity("录音棚怎么选才靠谱", "录音棚怎么选才靠谱") == 1.0
    assert similarity("录音棚怎么选", "咖啡馆开在哪里") < 0.2


def test_guard_blocks_each_reason_and_allows_clean_case():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x.com", "北京")
        give_media(s, sub)
        acct = ChannelAccount(
            subject_id=sub.id,
            channel_key="wechat",
            handle="云弦谷",
            weekly_cap=1,
            declaration_status="required",
        )
        s.add(acct)
        s.flush()
        it, v = _item(
            s,
            sub,
            "选录音棚看哪几点",
            "第一看声学处理，第二看设备清单，第三看收费透明与档期安排。" * 3,
        )
        assert check_publish_allowed(s, it, v, acct) == []  # 干净情形允许
        assert any(r.startswith("no_account") for r in check_publish_allowed(s, it, v, None))
        draft, dv = _item(s, sub, "草稿", "x", status="needs_revision")
        assert any(
            r.startswith("content_not_ready") for r in check_publish_allowed(s, draft, dv, acct)
        )
        acct.declaration_status = "unknown"
        assert any(
            r.startswith("declaration_unknown") for r in check_publish_allowed(s, it, v, acct)
        )
        acct.declaration_status = "required"
        acct.status = "login_required"
        assert any(
            r.startswith("account_login_required") for r in check_publish_allowed(s, it, v, acct)
        )
        acct.status = "active"
        # 已发布 1 篇 → 达到周上限；同样内容再发 → 过于相似
        done, _dv = _item(
            s,
            sub,
            "选录音棚看哪几点",
            "第一看声学处理，第二看设备清单，第三看收费透明与档期安排。" * 3,
            status="published",
        )
        s.add(
            Publication(
                item_id=done.id,
                target_key="wechat",
                slug="a",
                remote_state="published",
                verification="passed",
                updated_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
        s.flush()
        reasons = check_publish_allowed(s, it, v, acct)
        assert any(r.startswith("weekly_cap") for r in reasons) and any(
            r.startswith("too_similar") for r in reasons
        )
        # 8 天前发的不占周额度（但仍在 30 天相似度窗口内）
        s.query(Publication).update({"updated_at": datetime.now(UTC) - timedelta(days=8)})
        s.flush()
        reasons = check_publish_allowed(s, it, v, acct)
        assert not any(r.startswith("weekly_cap") for r in reasons) and any(
            r.startswith("too_similar") for r in reasons
        )


def test_main_account_never_published_and_main_posts_similarity():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x.com", "北京")
        give_media(s, sub)
        main = ChannelAccount(
            subject_id=sub.id,
            channel_key="wechat",
            handle="主号",
            role="main",
            declaration_status="required",
        )
        sec = ChannelAccount(
            subject_id=sub.id,
            channel_key="wechat",
            handle="副号",
            role="secondary",
            declaration_status="required",
        )
        s.add_all([main, sec])
        it, v = _item(
            s,
            sub,
            "选录音棚看哪几点",
            "第一看声学处理，第二看设备清单，第三看收费透明与档期安排。" * 3,
        )
        assert any(r.startswith("main_account") for r in check_publish_allowed(s, it, v, main))
        assert check_publish_allowed(s, it, v, sec) == []
        sub.profile = {
            "main_account_posts": [
                {
                    "title": "选录音棚看哪几点",
                    "text": "第一看声学处理，第二看设备清单，第三看收费透明与档期安排。" * 3,
                }
            ]
        }
        s.flush()
        assert any(
            r.startswith("too_similar_to_main") for r in check_publish_allowed(s, it, v, sec)
        )


def test_guard_blocks_no_images_and_price_contact():
    """图文渠道无真实图片不发；正文含具体价格/联系方式不发（负责人要求）。"""
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x.com", "北京")
        acct = ChannelAccount(
            subject_id=sub.id, channel_key="baijiahao", handle="h", declaration_status="required"
        )
        s.add(acct)
        s.flush()
        it, v = _item(s, sub, "选录音棚看哪几点", "第一看声学处理，第二看设备清单。" * 5)
        assert any(r.startswith("no_images") for r in check_publish_allowed(s, it, v, acct))
        give_media(s, sub)
        assert check_publish_allowed(s, it, v, acct) == []
        it2, v2 = _item(
            s, sub, "翻唱怎么录", "录音实况拍摄起步价 999 元/首，电话 13000000000。" * 3
        )
        assert any(
            r.startswith("price_or_contact") for r in check_publish_allowed(s, it2, v2, acct)
        )


def test_promo_and_ai_self_statement_block_together_but_platform_cta_allowed():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x.com", "北京")
        give_media(s, sub)
        acct = ChannelAccount(
            subject_id=sub.id, channel_key="douyin", handle="h", declaration_status="required"
        )
        s.add(acct)
        it, v = _item(s, sub, "AI 伴奏怎么录", "<p>到店前可在评论区留言或私信确认档期。</p>")
        assert check_publish_allowed(s, it, v, acct) == []
        v.body_html += "<p>具体费用另行报价。</p><p>本文由 AI 生成。</p>"
        reasons = check_publish_allowed(s, it, v, acct, check_cadence=False)
        assert {r.split("：", 1)[0] for r in reasons} == {"promo_wording", "ai_self_statement"}


def test_account_protection_min_gap_warmup_and_absolute_wording():
    """账号保护：同账号 24 小时内不连发；新账号前 14 天每周最多 2 篇；绝对化用语不发。"""
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x.com", "北京")
        give_media(s, sub)
        acct = ChannelAccount(
            subject_id=sub.id,
            channel_key="wechat",
            handle="云弦谷",
            weekly_cap=5,
            declaration_status="required",
        )
        s.add(acct)
        s.flush()
        it, v = _item(s, sub, "录歌前怎么准备", "提前熟悉歌词，保持嗓子状态，带上参考音频。" * 4)
        for i, hours in enumerate((3, 30)):
            old, _ = _item(s, sub, f"旧文{i}", f"完全不同的旧内容第{i}篇关于混音流程。" * 4)
            s.add(
                Publication(
                    item_id=old.id,
                    target_key="wechat",
                    slug=f"o{i}",
                    remote_state="published",
                    verification="passed",
                    updated_at=datetime.now(UTC) - timedelta(hours=hours),
                )
            )
        s.flush()
        reasons = check_publish_allowed(s, it, v, acct)
        assert any(r.startswith("min_gap") for r in reasons)
        assert any(r.startswith("weekly_cap") and "预热" in r for r in reasons)  # 新号 2 篇封顶
        acct.created_at = datetime.now(UTC) - timedelta(days=30)
        s.query(Publication).update({"updated_at": datetime.now(UTC) - timedelta(hours=30)})
        s.flush()
        assert check_publish_allowed(s, it, v, acct) == []  # 老号、间隔够、2 篇 < 5
        v.title = "北京最专业的录音棚"
        assert any(r.startswith("absolute_wording") for r in check_publish_allowed(s, it, v, acct))
        v.title = "国网北京签约抢修队伍，国庆保电经验"
        assert any(
            r.startswith("sensitive_endorsement") for r in check_publish_allowed(s, it, v, acct)
        )


def test_subject_weekly_cap_and_same_content_channel_limit():
    """白帽节奏：对象每周跨渠道 ≤3 篇；同一篇内容最多 2 个渠道（不制造“多个独立来源”的假象）。"""
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x.com", "北京")
        give_media(s, sub)
        acct = ChannelAccount(
            subject_id=sub.id,
            channel_key="wechat",
            handle="云弦谷",
            weekly_cap=10,
            declaration_status="required",
            created_at=datetime.now(UTC) - timedelta(days=60),
        )
        s.add(acct)
        s.flush()
        it, v = _item(s, sub, "录歌前怎么准备", "提前熟悉歌词，保持嗓子状态，带上参考音频。" * 4)
        for ch in ("douyin", "weibo"):  # 同一篇已发两个其他渠道
            s.add(
                Publication(
                    item_id=it.id,
                    target_key=ch,
                    slug=f"same-{ch}",
                    remote_state="published",
                    verification="passed",
                    updated_at=datetime.now(UTC) - timedelta(days=3),
                )
            )
        for i in range(3):  # 本周其他内容已发 3 篇（其他渠道）
            old, _ = _item(s, sub, f"别的主题{i}", f"完全不同的内容第{i}篇讲混音与母带的区别。" * 4)
            s.add(
                Publication(
                    item_id=old.id,
                    target_key="baijiahao",
                    slug=f"w{i}",
                    remote_state="published",
                    verification="passed",
                    updated_at=datetime.now(UTC) - timedelta(days=2),
                )
            )
        s.flush()
        reasons = check_publish_allowed(s, it, v, acct)
        assert any(r.startswith("subject_weekly_cap") for r in reasons)
        assert any(r.startswith("same_content_multi_channel") for r in reasons)


def test_test_target_and_unverified_publications_do_not_count():
    """测试目标与未核对通过的登记都不能占真实渠道周上限/多渠道计数（Mac 2026-12-15）。"""
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x.com", "北京")
        give_media(s, sub)
        acct = ChannelAccount(
            subject_id=sub.id,
            channel_key="wechat",
            handle="云弦谷",
            weekly_cap=10,
            declaration_status="required",
            created_at=datetime.now(UTC) - timedelta(days=60),
        )
        s.add(acct)
        s.flush()
        it, v = _item(s, sub, "录歌前怎么准备", "提前熟悉歌词，保持嗓子状态，带上参考音频。" * 4)
        # 同一篇内容在测试 CMS 发过（已核对）不算渠道；另一篇内容只有未核对登记也不算周上限。
        s.add(
            Publication(
                item_id=it.id,
                target_key="test_cms",
                slug="t",
                remote_state="published",
                verification="passed",
                updated_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
        for i, ver in enumerate(("pending", "failed")):
            old, _ = _item(s, sub, f"未核对{i}", f"完全不同的内容第{i}篇讲混音与母带的区别。" * 4)
            s.add(
                Publication(
                    item_id=old.id,
                    target_key="douyin",
                    slug=f"u{i}",
                    remote_state="published",
                    verification=ver,
                    updated_at=datetime.now(UTC) - timedelta(days=1),
                )
            )
        s.flush()
        assert check_publish_allowed(s, it, v, acct) == []


def test_same_channel_accounts_share_guard_history_and_do_not_expand_capacity():
    from geo.planning.service import _capacity

    with session_scope() as s:
        sub = get_or_create_subject(s, "Synthetic")
        accounts = [
            ChannelAccount(
                subject_id=sub.id,
                channel_key="douyin",
                handle=h,
                weekly_cap=1,
                declaration_status="required",
            )
            for h in ("A", "B")
        ]
        s.add_all(accounts)
        done, _ = _item(s, sub, "Published", "Original", status="published")
        s.add(
            Publication(
                item_id=done.id,
                target_key="douyin",
                slug="post",
                remote_state="published",
                verification="passed",
                declaration={"account": "A"},
                published_version=1,
                updated_at=datetime.now(UTC) - timedelta(days=4),
            )
        )
        item, ver = _item(s, sub, "Candidate", "Different")
        for account in accounts:
            assert any(
                r.startswith("weekly_cap") for r in check_publish_allowed(s, item, ver, account)
            )
        assert _capacity(s, sub)["douyin"]["capacity"] == 0
        accounts[1].weekly_cap = 2
        s.flush()
        assert _capacity(s, sub)["douyin"]["capacity"] == 1


def test_compare_against_published_revision_instead_of_unpublished_rewrite():
    with session_scope() as s:
        sub = get_or_create_subject(s, "Synthetic")
        account = ChannelAccount(
            subject_id=sub.id, channel_key="wechat", handle="A", declaration_status="required"
        )
        s.add(account)
        done, _ = _item(s, sub, "Published", "First public article", status="published")
        done.current_version = 2
        candidate, ver = _item(s, sub, "Unrelated", "Completely different rewrite")
        s.add(ContentVersion(item_id=done.id, version=2, title=ver.title, body_html=ver.body_html))
        receipt = Publication(
            item_id=done.id,
            target_key="wechat",
            slug="post",
            remote_state="published",
            verification="passed",
            published_version=1,
        )
        s.add(receipt)
        s.flush()
        for version, similar in ((1, False), (2, True), (None, True), (99, True)):
            receipt.published_version = version
            s.flush()
            assert (
                any(
                    r.startswith("too_similar")
                    for r in check_publish_allowed(s, candidate, ver, account)
                )
                == similar
            )
