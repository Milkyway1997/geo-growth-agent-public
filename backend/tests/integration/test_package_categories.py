"""图文包问题按 事实/措辞/格式 分类。"""

import json

import pytest
from sqlalchemy import text

from geo.model_gateway.gateway import ChatResult
from geo.publish.package import build_package
from geo.storage.db import engine, session_scope
from geo.storage.models import ContentItem, ContentVersion
from geo.subjects.service import get_or_create_subject
from tests.content_helpers import GATE_OK


class GW:
    def chat(self, purpose, messages, **kw):
        body = "想录一首婚礼歌，流程是先选歌、再预约、最后录制混音。录一首只要 ¥899，很划算。" * 3
        return ChatResult(
            purpose=purpose,
            provider="t",
            model="m",
            content=json.dumps(
                {"title": "婚礼歌录制流程", "body": body, "tags": ["录音", "婚礼", "北京"]}
            ),
        )


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text("TRUNCATE content_version, content_item, media_asset, action, subject CASCADE")
        )


def test_issues_carry_category():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        it = ContentItem(subject_id=sub.id, action_id=None, status="ready", current_version=1)
        s.add(it)
        s.flush()
        ver = ContentVersion(
            item_id=it.id,
            version=1,
            title="婚礼歌录制流程",
            body_html="<p>先选歌再预约。</p>",
            check_report=GATE_OK,
        )
        s.add(ver)
        s.flush()
        pkg = build_package(s, GW(), ver, "douyin")
        cats = {i["type"]: i["category"] for i in pkg["issues"]}
        assert pkg["ok"] is False
        assert cats.get("price_mention") == "wording"
        assert cats.get("no_media_assets") == "format"  # 素材库没有图：格式/配图类
        # 发布要求：正文绝不出现 AI/人工智能生成自述（AI 声明只走平台控件）
        assert "人工智能生成" not in pkg["body"] and "事实依据为本机构提供" not in pkg["body"]
        assert "ai_text_label" not in pkg


def test_package_refused_when_source_failed_quality_gate():
    # 回归场景 M P0：编辑 3.0 分（ok=false）的稿子仍能出包 ok=true
    class NoCall:
        def chat(self, *a, **k):
            raise AssertionError("未过门槛不应调用模型生成图文包")

    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        it = ContentItem(subject_id=sub.id, action_id=None, status="ready", current_version=1)
        s.add(it)
        s.flush()
        weak = {"ok": False, "avg": 3.0, "scores": {"useful": 2, "professional": 2}, "problems": []}
        ver = ContentVersion(
            item_id=it.id,
            version=1,
            title="t",
            body_html="<p>x</p>",
            check_report={"final_ok": True, "editor_review": weak},
        )
        s.add(ver)
        s.flush()
        pkg = build_package(s, NoCall(), ver, "douyin")
        assert pkg["ok"] is False
        assert pkg["issues"][0]["type"] == "quality_gate_failed"
        assert pkg["issues"][0]["category"] == "quality"


def test_legacy_cover_duplicate_not_uploaded_twice():
    from geo.publish.package import _package_images
    from geo.storage.models import MediaAsset

    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        ids = []
        for i in range(2):
            a = MediaAsset(
                subject_id=sub.id,
                source="owner_upload",
                file_path=f"{sub.id}/{i}.jpg",
                content_type="image/jpeg",
                bytes=10,
                sha256=f"{i}" * 64,
                use="space",
                caption=f"图{i}",
                status="active",
            )
            s.add(a)
            s.flush()
            ids.append(str(a.id))
        plan = [
            {"asset_id": ids[0], "slot": "cover", "caption": "封面"},
            {"asset_id": ids[0], "slot": "inline", "caption": "全景"},
            {"asset_id": ids[1], "slot": "inline", "caption": "设备"},
        ]
        inline = plan[1:]
        out, _ = _package_images(
            s, sub, plan, inline, {"body": "a [图1] b [图2]"}, {"min_images": 1}
        )
        assert [o["asset_id"] for o in out] == [ids[0], ids[1]]
        assert all(o["slot"] == "inline" for o in out)


def test_package_refused_when_content_not_ready():
    class NoCall:
        def chat(self, *a, **k):
            raise AssertionError("未就绪内容不应调用模型生成图文包")

    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        it = ContentItem(
            subject_id=sub.id, action_id=None, status="needs_revision", current_version=1
        )
        s.add(it)
        s.flush()
        ver = ContentVersion(item_id=it.id, version=1, title="t", body_html="<p>x</p>")
        s.add(ver)
        s.flush()
        pkg = build_package(s, NoCall(), ver, "baijiahao")
        assert pkg["ok"] is False and pkg["issues"][0]["type"] == "content_not_ready"


def test_package_allows_published_with_gate_and_rejects_legacy_or_failed_gate():
    """已发布内容仍可出第二渠道包/更新后出包；gate 不过/旧稿无 gate 仍拒绝。"""
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")

        def make(status, check_report):
            it = ContentItem(subject_id=sub.id, action_id=None, status=status, current_version=1)
            s.add(it)
            s.flush()
            ver = ContentVersion(
                item_id=it.id,
                version=1,
                title="婚礼歌录制流程",
                body_html="<p>先选歌再预约，最后录制混音。</p>",
                check_report=check_report,
            )
            s.add(ver)
            s.flush()
            return it, ver

        _pub_it, pub_ver = make("published", GATE_OK)
        pkg = build_package(s, GW(), pub_ver, "douyin")
        assert not any(i["type"] == "content_not_ready" for i in pkg["issues"])
        assert not any(i["type"] == "quality_gate_failed" for i in pkg["issues"])

        _weak_it, weak_ver = make(
            "published",
            {"final_ok": True, "editor_review": {"ok": False, "avg": 3.0, "scores": {}}},
        )
        pkg = build_package(s, GW(), weak_ver, "douyin")
        assert pkg["ok"] is False and pkg["issues"][0]["type"] == "quality_gate_failed"

        _legacy_it, legacy_ver = make("published", {})  # v3 前旧稿：没有编辑审稿
        pkg = build_package(s, GW(), legacy_ver, "douyin")
        assert pkg["ok"] is False and pkg["issues"][0]["type"] == "quality_gate_failed"
        assert "quality_gate_missing" in pkg["issues"][0]["value"][0]


def test_to_plain_cleans_markdown_for_plain_model_output():
    """2026-12-15 百家号实测：模型直接输出 markdown 纯文本（无 HTML）时，### 与 ** 也必须清掉。"""
    from geo.publish.package import to_plain

    body = "### 怎么选录音棚\n\n*   **看设备**：话筒与声学\n*   **看流程**：试音与修音\n\n**问：多久？**\n答：按需要沟通。"
    out = to_plain(body)
    assert "###" not in out and "**" not in out
    assert "怎么选录音棚" in out and "· 看设备：话筒与声学" in out
    # 含 HTML 时仍走原转换并清理 markdown
    out2 = to_plain("<h3>### 小标题</h3><p><strong>重点</strong></p>")
    assert "###" not in out2 and "<" not in out2 and "重点" in out2


@pytest.mark.parametrize("collision", ["another", "same", "version"])
def test_concurrent_packages_preserve_newer_decisions(monkeypatch, collision):
    from geo.publish import package

    with session_scope() as s:
        sub = get_or_create_subject(s, "Fixture")
        item = ContentItem(subject_id=sub.id, current_version=1)
        s.add(item)
        s.flush()
        iid = item.id
        s.add(ContentVersion(item_id=iid, version=1, title="t", body_html="b"))

    def build(*args):
        with session_scope() as other:
            other.execute(text("SET LOCAL lock_timeout = '500ms'"))
            row = other.get(ContentItem, iid)
            if collision == "version":
                row.current_version = 2
            key = "wechat" if collision == "another" else "weibo"
            row.brief = {"packages": {key: {"ok": True, "title": "existing"}}}
        return {"ok": True, "title": "fresh"}

    monkeypatch.setattr(package, "build_package", build)
    with session_scope() as s:
        item = s.get(ContentItem, iid)
        if collision == "another":
            assert package.save_package(s, None, item, "weibo")["ok"]
            assert set(item.brief["packages"]) == {"wechat", "weibo"}
        else:
            with pytest.raises(RuntimeError, match="变更"):
                package.save_package(s, None, item, "weibo")
            assert item.brief["packages"]["weibo"]["title"] == "existing"
