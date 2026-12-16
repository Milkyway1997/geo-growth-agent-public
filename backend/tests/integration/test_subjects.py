import pytest
from sqlalchemy import text

from geo.storage.db import engine, session_scope
from geo.subjects.service import (
    active_knowledge,
    add_knowledge,
    get_or_create_subject,
    search_knowledge,
)


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(text("TRUNCATE knowledge_item, subject CASCADE"))


def test_user_correction_supersedes_but_history_kept():
    with session_scope() as s:
        sub = get_or_create_subject(s, "测试对象", "http://x")
        assert get_or_create_subject(s, "测试对象").id == sub.id  # 幂等
        old = add_knowledge(s, sub.id, "contact", "电话", "010-000", "website", "http://x/c")
        new = add_knowledge(
            s, sub.id, "contact", "电话", "010-111", "user_correction", supersedes=old.id
        )
        sid, oid, nid = sub.id, old.id, new.id
    with session_scope() as s:
        act = active_knowledge(s, sid)
        assert [k.id for k in act] == [nid]
        assert [k.id for k in search_knowledge(s, sid, "电话")] == [nid]
        from geo.storage.models import KnowledgeItem

        assert s.get(KnowledgeItem, oid).superseded_by == nid  # 旧条目仍在


def test_ingest_parse_failure_is_visible_and_keeps_old_facts(monkeypatch):
    """模型输出不可解析 ≠ 页面没有事实：全部页面失败时任务报错，旧事实不被静默替换。"""
    import geo.subjects.service as S
    from geo.knowledge.site_reader import Page
    from geo.model_gateway.gateway import ChatResult
    from geo.storage.models import KnowledgeItem, Subject

    class BadGW:
        def chat(self, *a, **k):
            return ChatResult(purpose="extraction", provider="t", model="m", content="not json")

    with session_scope() as s:
        sub = get_or_create_subject(s, "对象", "https://x.com")
        old = add_knowledge(s, sub.id, "contact", "电话", "010-0", "website", "https://x.com/a")
        sid, oid = sub.id, old.id

    monkeypatch.setattr(
        S,
        "read_site",
        lambda *a, **k: [Page(url="https://x.com/a", title="t", text="正文内容" * 40)],
    )
    with pytest.raises(RuntimeError, match="抽取"), session_scope() as s:
        S.ingest_website(s, s.get(Subject, sid), BadGW(), max_pages=1)
    with session_scope() as s:
        assert s.get(KnowledgeItem, oid).superseded_by is None  # 旧事实仍在，未被静默取代


def test_ingest_exhausted_quota_stops_after_one_call(monkeypatch):
    from unittest.mock import Mock

    from geo.knowledge.site_reader import Page
    from geo.model_gateway.gateway import ModelError
    from geo.subjects import service

    pages = [Page(url=f"https://example.org/{i}", title="t", text="正文" * 80) for i in range(3)]
    monkeypatch.setattr(service, "read_site", lambda *a, **kw: pages)
    gw = Mock()
    gw.chat.side_effect = ModelError("insufficient_quota", "模型服务额度已用完", 429)
    with pytest.raises(ModelError, match="insufficient_quota"), session_scope() as s:
        sub = get_or_create_subject(s, "对象", "https://example.org")
        service.ingest_website(s, sub, gw)
    gw.chat.assert_called_once()


def test_correction_requires_current_owned_version_and_preserves_old_history():
    import uuid

    from fastapi.testclient import TestClient

    from geo.api.app import app
    from geo.storage.models import KnowledgeItem

    with session_scope() as s:
        sid = get_or_create_subject(s, "A").id
        other = get_or_create_subject(s, "B").id
        oid = add_knowledge(s, sid, "service", "资料", "v1", "staff_import").id
    client = TestClient(app)

    def change(target, prior):
        return client.post(
            f"/api/subjects/{target}/knowledge",
            json={
                "category": "service",
                "title": "资料",
                "content": "v2",
                "supersedes": str(prior),
            },
        )

    assert change(other, oid).status_code == 404
    assert change(sid, uuid.uuid4()).status_code == 404
    assert change(sid, oid).status_code == 200
    assert change(sid, oid).status_code == 409
    with session_scope() as s:
        assert not active_knowledge(s, other)
        assert [x.content for x in active_knowledge(s, sid)] == ["v2"]
        assert s.query(KnowledgeItem).count() == 2


def test_two_editors_cannot_fork_an_active_version():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi.testclient import TestClient

    from geo.api.app import app

    with session_scope() as s:
        sid = get_or_create_subject(s, "A").id
        oid = add_knowledge(s, sid, "hours", "时间", "v1", "staff_import").id
    barrier = Barrier(2)

    def correct(content):
        client = TestClient(app)
        barrier.wait(timeout=5)
        return client.post(
            f"/api/subjects/{sid}/knowledge",
            json={"category": "hours", "title": "时间", "content": content, "supersedes": str(oid)},
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(correct, ["v2a", "v2b"])) == [200, 409]
    with session_scope() as s:
        assert len(active_knowledge(s, sid)) == 1


@pytest.mark.parametrize("source", ["other", "fixture", "retest", "retest_base"])
def test_channel_actions_reject_foreign_or_non_monitoring_evidence(source):
    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from geo.api.app import app
    from geo.storage.models import Action

    from .test_closed_loop import _world

    with session_scope() as s:
        sub, run, _ = _world(s)
        if source == "other":
            sub = get_or_create_subject(s, "Different")
        elif source == "fixture":
            run.data_origin = source
        else:
            run.purpose = source
        sid, rid = sub.id, run.id
    r = TestClient(app).post(f"/api/subjects/{sid}/channels/actions?run_id={rid}")
    assert r.status_code == 404
    with session_scope() as s:
        assert not s.scalar(select(Action.id).where(Action.subject_id == sid))


def test_unreadable_site_is_not_success(monkeypatch):
    from geo.subjects import service

    monkeypatch.setattr(service, "read_site", lambda *a, **kw: [])
    with session_scope() as s:
        sub = get_or_create_subject(s, "Demo", "https://example.org")
        with pytest.raises(RuntimeError, match="读取"):
            service.ingest_website(s, sub, None)


def test_ingest_does_not_revive_overridden_evidence(monkeypatch):
    from geo.knowledge.extract import Fact
    from geo.knowledge.site_reader import Page
    from geo.subjects import service

    url = "https://example.org"
    before = "本店工作日每天上午十点开始营业。"
    quote = "本店工作日每天上午 十点开始营业。"
    monkeypatch.setattr(
        service, "read_site", lambda *a, **kw: [Page(url=url, title="t", text=quote)]
    )
    monkeypatch.setattr("geo.content.media.collect_site_images", lambda *a, **k: {})
    facts = [
        Fact(category="hours", title="时间", content="每天十点开门", quote=quote),
        Fact(category="service", title="业务", content="提供混音", quote="提供人声混音等专业服务"),
    ]
    monkeypatch.setattr(service, "extract_facts", lambda *a: (facts, 0))
    with session_scope() as s:
        a = get_or_create_subject(s, "Demo", url)
        b = get_or_create_subject(s, "Demo 2", url)
        old = add_knowledge(s, a.id, "hours", "开门", "每日十点开门", "website", url, before)
        new = add_knowledge(
            s, a.id, "hours", "开门", "每日九点开门", "user_correction", supersedes=old.id
        )
        add_knowledge(
            s, a.id, "hours", "开门", "每日八点开门", "user_correction", supersedes=new.id
        )
        for _ in range(2):
            result = service.ingest_website(s, a, None)
            assert {it.content for it in active_knowledge(s, a.id)} == {"每日八点开门", "提供混音"}
            assert result["skipped_corrected"] == 1
        assert service.ingest_website(s, b, None)["facts"] == 2
