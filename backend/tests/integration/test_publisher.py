"""发布器对真实（独立进程、有持久化的）测试 CMS：不是 Mock。"""

import os
import socket
import subprocess
import sys
import time

import httpx
import pytest
import yaml
from sqlalchemy import select, text

from geo.publish import targets
from geo.publish.publisher import publish_item
from geo.storage.db import engine, session_scope
from geo.storage.models import ContentItem, ContentVersion, Publication, PublishOperation
from geo.subjects.service import get_or_create_subject
from tests.content_helpers import GATE_OK


@pytest.fixture(scope="module")
def direct_local_requests():
    # 独立回读使用 httpx.get/post/patch，也需直连本机测试 CMS。
    with pytest.MonkeyPatch.context() as env:
        env.setenv("no_proxy", "127.0.0.1")
        yield


@pytest.fixture(scope="module")
def cms(tmp_path_factory, direct_local_requests):
    d = tmp_path_factory.mktemp("cms")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    env = {**os.environ, "TESTCMS_DB": str(d / "cms.db")}
    p = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "geo.testcms.app:app",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        env=env,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            httpx.get(base + "/api/articles", timeout=1).raise_for_status()
            break
        except httpx.HTTPError:
            time.sleep(0.2)
    cfg = {
        "targets": {
            "t_test": {
                "name": "t",
                "environment": "test",
                "kind": "cms_api",
                "base_url": base,
                "declaration": {
                    "requirement_status": "required",
                    "basis_ref": "x",
                    "method": "platform_api",
                },
            },
            "t_unknown": {
                "name": "u",
                "environment": "test",
                "kind": "cms_api",
                "base_url": base,
                "declaration": {"requirement_status": "unknown"},
            },
            "t_prod": {
                "name": "p",
                "environment": "production",
                "kind": "cms_api",
                "base_url": base,
                "production_write_enabled": False,
                "declaration": {"requirement_status": "not_required"},
            },
            "t_prod_on": {  # 生产 CMS（测试夹具里的本地假 CMS）：写开关开，但声明要求未核实
                "name": "p2",
                "environment": "production",
                "kind": "cms_api",
                "base_url": base,
                "production_write_enabled": True,
                "declaration": {"requirement_status": "unknown"},
            },
            "t_prod_ok": {
                "name": "p3",
                "environment": "production",
                "kind": "cms_api",
                "base_url": base,
                "production_write_enabled": True,
                "declaration": {"requirement_status": "not_required"},
            },
            "t_git": {
                "name": "git 站点（未实现适配器）",
                "environment": "test",
                "kind": "git_site",
                "base_url": "https://example.com",
                "declaration": {"requirement_status": "required", "method": "visible_notice"},
            },
            "t_readonly": {
                "name": "只读目标（官网：只抓取/审计）",
                "environment": "production",
                "kind": "read_only",
                "base_url": "https://example.com",
                "production_write_enabled": True,  # 即使误开也必须拒绝
                "declaration": {"requirement_status": "not_required"},
            },
            "t_notice": {
                "name": "声明方式未实现的 CMS",
                "environment": "test",
                "kind": "cms_api",
                "base_url": base,
                "declaration": {"requirement_status": "required", "method": "visible_notice"},
            },
        }
    }
    f = d / "targets.yaml"
    f.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    old = targets.PATH
    targets.PATH = f
    yield base
    targets.PATH = old
    p.terminate()
    p.wait(5)


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE publish_operation, publication, content_version, content_item, action, subject CASCADE"
            )
        )


def item(s, title="录歌流程说明", body="<p>先预约，再到棚录音，最后修音混音。</p>"):
    sub = get_or_create_subject(s, "对象")
    it = ContentItem(subject_id=sub.id, current_version=1, status="ready")
    s.add(it)
    s.flush()
    s.add(
        ContentVersion(
            item_id=it.id,
            version=1,
            title=title,
            body_html=body,
            meta_description="摘要",
            check_report=GATE_OK,
        )
    )
    s.commit()
    return it


def remote_all(base):
    return httpx.get(base + "/api/articles").json()


def test_loopback_clients_work_with_unreachable_proxy(cms, monkeypatch):
    from geo.mcp_server import _client_from_env
    from geo.publish.publisher import Remote

    monkeypatch.delenv("no_proxy")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:0")
    monkeypatch.setenv("GEO_API_BASE", cms + "/api")
    monkeypatch.delenv("GEO_API_TOKEN", raising=False)
    with _client_from_env() as api:
        assert api.get("articles").status_code == 200
    with Remote(targets.load_target("t_test")).c as client:
        assert client.get("/api/articles").status_code == 200


def test_publish_and_readback(cms):
    with session_scope() as s:
        it = item(s)
        pub = publish_item(s, it, 1, "t_test", "flow-a")
        assert pub.remote_state == "published" and pub.verification == "passed"
        assert pub.remote_id and pub.remote_url.endswith("/p/flow-a")
        assert pub.declaration["actual_result"] == "verified" and pub.declaration["methods"] == [
            "platform_api"
        ]
        page = httpx.get(pub.remote_url).text  # 独立回读真实页面
        assert "录歌流程说明" in page and "ai-label" in page
        before = len(remote_all(cms))
        publish_item(s, it, 1, "t_test", "flow-a")  # 重复调用不重复创建
        assert len(remote_all(cms)) == before


def test_create_response_lost_reconciles_without_duplicate(cms):
    with session_scope() as s:
        it = item(s)
        n0 = len(remote_all(cms))
        pub = publish_item(s, it, 1, "t_test", "lost-create", fault_header="drop_after_create")
        assert len(remote_all(cms)) == n0 + 1  # 远端只有一个对象
        assert pub.remote_state == "published" and pub.verification == "passed"
        ops = s.scalars(
            select(PublishOperation).where(
                PublishOperation.publication_id == pub.id, PublishOperation.kind == "create"
            )
        ).all()
        assert len(ops) == 1 and ops[0].result.get("reconciled") is True


def test_publish_response_lost_not_resubmitted(cms):
    with session_scope() as s:
        it = item(s)
        pub = publish_item(s, it, 1, "t_test", "lost-pub", fault_header="drop_after_published")
        assert pub.remote_state == "published" and pub.verification == "passed"
        ops = s.scalars(
            select(PublishOperation).where(
                PublishOperation.publication_id == pub.id, PublishOperation.kind == "publish"
            )
        ).all()
        assert len(ops) == 1 and ops[0].result.get("reconciled") is True


def test_update_same_remote_object_new_version(cms):
    with session_scope() as s:
        it = item(s)
        p1 = publish_item(s, it, 1, "t_test", "upd")
        rid = p1.remote_id
        s.add(
            ContentVersion(
                item_id=it.id,
                version=2,
                title="录歌流程说明（更新）",
                body_html="<p>新增：当天可取样。</p>",
                meta_description="摘要2",
                check_report=GATE_OK,
            )
        )
        it.current_version = 2
        s.commit()
        p2 = publish_item(s, it, 2, "t_test", "upd")
        assert p2.remote_id == rid and p2.published_version == 2 and p2.verification == "passed"
        assert "新增：当天可取样" in httpx.get(p2.remote_url).text
        assert httpx.get(f"{cms}/api/articles/{rid}").json()["version"] == 2


def test_production_target_disabled_refuses_before_any_write(cms):
    with session_scope() as s:
        it = item(s)
        n0 = len(remote_all(cms))
        with pytest.raises(targets.WriteRefused):
            publish_item(s, it, 1, "t_prod", "no-write")
        assert len(remote_all(cms)) == n0
        assert s.scalar(select(PublishOperation.id)) is None  # 连意图记录都没有


def test_production_cms_goes_through_publish_guard(cms):
    """审查 P2-10：生产 CMS 目标以前只跑内容门槛；现在还要过声明核实、促销/价格措辞与对象级上限，
    不通过时连意图记录都不写。"""
    with session_scope() as s:
        it = item(s)
        n0 = len(remote_all(cms))
        with pytest.raises(targets.WriteRefused, match="declaration_unknown"):
            publish_item(s, it, 1, "t_prod_on", "prod-decl")
        promo = item(s, body="<p>先预约再到棚录音，具体费用另行报价。</p>")
        with pytest.raises(targets.WriteRefused, match="promo_wording"):
            publish_item(s, promo, 1, "t_prod_ok", "prod-promo")
        assert len(remote_all(cms)) == n0
        assert s.scalar(select(PublishOperation.id)) is None
        pub = publish_item(s, it, 1, "t_prod_ok", "prod-ok")  # 过守卫的正常发布不受影响
        assert pub.remote_id


def test_declaration_unknown_is_not_treated_as_not_required(cms):
    with session_scope() as s:
        it = item(s)
        pub = publish_item(s, it, 1, "t_unknown", "decl-unknown")
        assert pub.remote_state == "draft"  # 声明要求未核验：不发布，不默认 not_required
        assert pub.declaration["actual_result"] == "pending" and pub.verification == "pending"
        assert httpx.get(f"{cms}/p/decl-unknown").status_code == 404


def test_unchecked_draft_not_published(cms):
    with session_scope() as s:
        it = item(s)
        it.status = "needs_revision"
        s.commit()
        n0 = len(remote_all(cms))
        with pytest.raises(targets.WriteRefused):
            publish_item(s, it, 1, "t_test", "blocked")
        assert len(remote_all(cms)) == n0


def test_existing_publication_keeps_original_slug(cms):
    with session_scope() as s:
        it = item(s)
        p1 = publish_item(s, it, 1, "t_test", "slug-one")
        p2 = publish_item(s, it, 1, "t_test", "slug-two")  # 传入不同 slug：沿用原远端对象与 slug
        assert (
            p2.slug == "slug-one" and p2.remote_id == p1.remote_id and p2.verification == "passed"
        )


def test_worker_crash_after_remote_create_before_local_record(cms):
    """Worker 在远端创建后、本地记录 remote_id 前中断：重启后按 client_ref 核对，沿用原对象，不重复创建。"""
    with session_scope() as s:
        it = item(s)
        httpx.post(
            cms + "/api/articles",
            json={
                "client_ref": str(it.id),
                "slug": "crash-a",
                "title": "录歌流程说明",
                "body_html": "<p>先预约，再到棚录音，最后修音混音。</p>",
                "meta_description": "摘要",
            },
        )
        n0 = len(remote_all(cms))
        pub = publish_item(s, it, 1, "t_test", "crash-a")
        assert len(remote_all(cms)) == n0 and pub.verification == "passed"
        assert (
            s.scalar(select(PublishOperation.id).where(PublishOperation.kind == "create")) is None
        )  # 没有重复创建操作


def test_failed_site_change_restores_only_this_change(cms):
    """站点改动预期未达成：只恢复本次改动涉及的字段，别人后续改动的字段保持原样（9.1.1）。"""
    from geo.seo.change import ExpectedOutcome, Snapshot, verify_and_recover

    with session_scope() as s:
        it = item(s)
        pub = publish_item(s, it, 1, "t_test", "restore-a")
        rid = pub.remote_id
        snap = Snapshot(pub.remote_url, {"title": "录歌流程说明", "meta_description": "摘要"})
        httpx.patch(
            f"{cms}/api/articles/{rid}", json={"title": "改坏的标题"}
        )  # 本次改动（标题改错）
        httpx.patch(
            f"{cms}/api/articles/{rid}", json={"body_html": "<p>别人随后改的正文</p>"}
        )  # 他人改动

        def read(part):
            return httpx.get(f"{cms}/api/articles/{rid}").json()[part]

        def restore(part, old):
            httpx.patch(f"{cms}/api/articles/{rid}", json={part: old})

        res = verify_and_recover(
            snap,
            ExpectedOutcome(pub.remote_url, {"title": lambda v: v == "录歌流程说明（新）"}),
            read,
            restore,
        )
        assert res.status == "failed_restored" and res.restored == ["title"]
        now = httpx.get(f"{cms}/api/articles/{rid}").json()
        assert now["title"] == "录歌流程说明" and now["body_html"] == "<p>别人随后改的正文</p>"


def test_stale_intent_closed_after_recovery(cms):
    """中断遗留的 intent 在恢复核对后被关闭，不留悬空操作。"""
    from geo.storage.models import Publication

    with session_scope() as s:
        it = item(s)
        pub = Publication(item_id=it.id, target_key="t_test", slug="stale-a")
        s.add(pub)
        s.commit()
        s.add(
            PublishOperation(
                publication_id=pub.id, kind="create", target_version=1, expected_outcome={}
            )
        )  # 崩溃前只写了意图
        s.commit()
        publish_item(s, it, 1, "t_test", "stale-a")
        ops = s.scalars(
            select(PublishOperation).where(PublishOperation.publication_id == pub.id)
        ).all()
        assert all(o.status != "intent" for o in ops)


def test_unpublish_with_lost_response_reconciles(cms):
    from geo.publish.publisher import unpublish_item

    with session_scope() as s:
        it = item(s)
        pub = publish_item(s, it, 1, "t_test", "unpub-a")
        assert httpx.get(pub.remote_url).status_code == 200
        p2 = unpublish_item(s, it, "t_test", fault_header="drop_after_unpublished")
        assert p2.remote_state == "unpublished" and p2.verification == "passed"
        assert httpx.get(pub.remote_url).status_code == 404  # 页面确已不可访问
        assert len(remote_all(cms)) == len({a["id"] for a in remote_all(cms)})  # 没有重新创建
        ops = s.scalars(
            select(PublishOperation).where(
                PublishOperation.publication_id == pub.id, PublishOperation.kind == "unpublish"
            )
        ).all()
        assert len(ops) == 1 and ops[0].result.get("reconciled") is True


def test_git_site_target_refuses_cms_write_and_writes_no_intent(cms):
    """git_site 适配器未实现：必须拒绝写入，不能按 CMS API 向另一个域名发请求，也不产生意图记录。"""
    with session_scope() as s:
        it = item(s)
        with pytest.raises(targets.WriteRefused) as ei:
            publish_item(s, it, 1, "t_git", "git-a")
        assert "target_kind_not_supported" in str(ei.value)
        assert s.query(PublishOperation).count() == 0


def test_target_base_url_env_override(tmp_path, monkeypatch):
    """配置里的 base_url_env 必须生效（compose.prod 用 GEO_TEST_CMS_URL 指向 testcms:8100）。"""
    cfg = {
        "targets": {
            "t_env": {
                "name": "e",
                "environment": "test",
                "kind": "cms_api",
                "base_url": "http://127.0.0.1:1",
                "base_url_env": "GEO_TEST_CMS_URL",
                "declaration": {},
            }
        }
    }
    f = tmp_path / "targets.yaml"
    f.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setenv("GEO_TEST_CMS_URL", "http://127.0.0.1:9999")
    assert targets.load_target("t_env", path=f).base_url == "http://127.0.0.1:9999"
    monkeypatch.delenv("GEO_TEST_CMS_URL")
    assert targets.load_target("t_env", path=f).base_url == "http://127.0.0.1:1"


def test_declaration_method_not_implemented_stops_before_publish(cms):
    """渠道要求 visible_notice 但适配器只实现了 platform_api：不冒充已声明，停在草稿。"""
    with session_scope() as s:
        it = item(s)
        pub = publish_item(s, it, 1, "t_notice", "notice-a")
        assert pub.declaration["actual_result"] == "unsupported"
        assert "declaration_method_not_implemented" in pub.declaration["blocked_reason"]
        assert pub.remote_state == "draft" and pub.verification == "pending"
        assert not [op for op in s.query(PublishOperation).all() if op.kind == "publish"]
        assert httpx.get(cms + "/p/notice-a").status_code == 404  # 远端仍是草稿


def test_declaration_submitted_and_verified_are_separate(cms, monkeypatch):
    """声明 API 已提交但页面回读没有标识：actual_result 保留 submitted，verification 单独记 failed。"""
    import geo.publish.publisher as P

    monkeypatch.setattr(
        P,
        "verify_page",
        lambda *a, **k: {
            "status_code": 200,
            "checks": {
                "ai_label": False,
                "title": True,
                "body": True,
                "contact": True,
                "links": True,
                "meta": True,
            },
            "passed": False,
        },
    )
    with session_scope() as s:
        it = item(s)
        pub = publish_item(s, it, 1, "t_test", "decl-a")
        assert pub.declaration["actual_result"] == "submitted"
        assert pub.declaration["verification"] == "failed"
        assert pub.verification != "passed"
        assert "未见 AI 标识" in pub.declaration["verification_note"]


def test_read_only_target_never_writable_even_if_switch_flipped(cms):
    """官网只读是代码级硬约束：即使 production_write_enabled 被误开，也拒绝写入且不产生意图。"""
    with session_scope() as s:
        it = item(s)
        with pytest.raises(targets.WriteRefused) as ei:
            publish_item(s, it, 1, "t_readonly", "ro-a")
        assert "target_is_read_only" in str(ei.value)
        assert s.query(PublishOperation).count() == 0


def test_ready_but_gate_failed_or_legacy_is_never_published(cms):
    """回归 P0：status=ready 但没过可发布门槛（或旧稿没有编辑审稿）的版本，发布入口必须拒绝，且不写远端。"""
    with session_scope() as s:
        it = item(s)
        ver = s.query(ContentVersion).filter_by(item_id=it.id, version=1).one()
        n0 = len(remote_all(cms))
        ver.check_report = {"final_ok": True, "editor_review": {"avg": 3.17, "scores": {}}}
        s.commit()
        with pytest.raises(targets.WriteRefused, match="quality_gate_failed"):
            publish_item(s, it, 1, "t_test", "gate-fail")
        ver.check_report = {}
        s.commit()
        with pytest.raises(targets.WriteRefused, match="quality_gate_missing"):
            publish_item(s, it, 1, "t_test", "gate-legacy")
        assert len(remote_all(cms)) == n0
        assert s.query(Publication).filter_by(item_id=it.id).count() == 0
