import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from geo.api.app import app
from geo.queries.service import build_recommendation
from geo.storage.db import engine, session_scope
from geo.subjects.service import add_knowledge, get_or_create_subject

from .test_recommendation import GW


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("GEO_START_WORKER", "0")
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE sample_attempt, planned_sample, run, query_set_item, query_set, prompt_revision, "
                "query, query_family, knowledge_item, subject CASCADE"
            )
        )


def test_subjects_knowledge_queries_endpoints():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        add_knowledge(
            s,
            sub.id,
            "contact",
            "电话",
            "130-0000-0000",
            "website",
            "https://x/c",
            "电话 130-0000-0000",
        )
        build_recommendation(s, sub, GW())
        sid = str(sub.id)
    with TestClient(app) as c:
        subs = c.get("/api/subjects").json()
        assert subs[0]["knowledge_count"] == 1 and subs[0]["query_set_version"] == 1
        q = c.get(f"/api/subjects/{sid}/queries").json()
        assert (
            q["counts"] == {"fixed": 24, "exploration": 6}
            and q["items"] == q["items"][:30]
            and q["families"] >= 1
        )
        assert all("eligible" in i for i in q["items"])
        k = c.get(f"/api/subjects/{sid}/knowledge").json()
        r = c.post(
            f"/api/subjects/{sid}/knowledge",
            json={
                "category": "contact",
                "title": "电话",
                "content": "010-111",
                "supersedes": k[0]["id"],
            },
        )
        assert r.status_code == 200
        k2 = c.get(f"/api/subjects/{sid}/knowledge").json()
        assert [x["content"] for x in k2] == ["010-111"] and k2[0][
            "source_type"
        ] == "user_correction"


def test_run_requires_recommendation_first():
    with session_scope() as s:
        sid = str(get_or_create_subject(s, "空对象").id)
    with TestClient(app) as c:
        assert c.post(f"/api/subjects/{sid}/runs", json={}).status_code == 409
        assert c.get(f"/api/subjects/{sid}/queries").json()["version"] is None


def test_create_subject_validates_and_rejects_duplicate():
    with TestClient(app) as c:
        r = c.post("/api/subjects", json={"name": "  示例咖啡  ", "region": "北京"})
        assert r.status_code == 200
        d = r.json()
        assert d["name"] == "示例咖啡" and d["website"] is None and d["knowledge_count"] == 0
        assert c.post("/api/subjects", json={"name": "示例咖啡"}).status_code == 409
        assert c.post("/api/subjects", json={"name": "   "}).status_code == 422
        assert (
            c.post("/api/subjects", json={"name": "X", "website": "example.com"}).status_code == 422
        )


def test_no_website_subject_ingest_and_audit_are_readable_errors():
    """没有官网的对象（本地门店）不抛 TypeError；返回可执行的 400 原因，且不产生后台作业。"""
    with session_scope() as s:
        sid = str(get_or_create_subject(s, "无官网门店", None, "北京").id)
    with TestClient(app) as c:
        r = c.post(f"/api/subjects/{sid}/ingest")
        assert r.status_code == 400 and "没有官网" in r.text
        r = c.post(f"/api/subjects/{sid}/audit")
        assert r.status_code == 400 and "没有官网" in r.text
        assert not [k for k in c.get("/api/jobs").json() if sid in k]  # 作业落库后全局不一定为空


def test_run_purpose_and_limits_are_validated():
    with session_scope() as s:
        sub = get_or_create_subject(s, "purpose 对象", "https://example.com", "北京")
        add_knowledge(s, sub.id, "contact", "电话", "010-1", "user_correction")
        build_recommendation(s, sub, GW())
        sid = str(sub.id)
    with TestClient(app) as c:
        # 超长/未知 purpose 不再落到数据库 500，而是可读的 422
        r = c.post(f"/api/subjects/{sid}/runs", json={"purpose": "mac_qwen_login_check"})
        assert r.status_code == 422
        assert c.post(f"/api/subjects/{sid}/runs", json={"n_queries": 0}).status_code == 422
        assert c.post(f"/api/subjects/{sid}/runs", json={"replicates": 9}).status_code == 422


def test_report_markdown_no_none_and_clear_empty_states(monkeypatch):
    """报告：无官网不显示 None；无数据给出明确空状态；无发现不用悬挂冒号。"""
    from geo.reports import build_report
    from geo.storage.db import session_scope
    from geo.subjects.service import get_or_create_subject

    monkeypatch.setenv("GEO_START_WORKER", "0")
    with session_scope() as s:
        sub = get_or_create_subject(s, "无官网对象", None, None)
        md = build_report(s, sub)
    assert "None" not in md and "（无官网）" in md
    assert "还没有监测数据" in md
    assert "尚未检查" in md
    assert "常被引用的来源：" not in md  # 无样本时不出现悬挂冒号


def test_retrieval_endpoints_report_unavailable_without_key(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with session_scope() as s:
        sid = str(get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京").id)
    with TestClient(app) as c:
        r = c.post(f"/api/subjects/{sid}/retrieval")
        assert r.status_code == 422 and "DEEPSEEK_API_KEY" in r.json()["detail"]
        g = c.get(f"/api/subjects/{sid}/retrieval").json()
        assert (
            g["status"] == "none"
            and g["track"] == "retrieval"
            and "DEEPSEEK_API_KEY" in g["reason"]
        )
        u = c.get("/api/usage").json()
        from geo.model_gateway.usage import limits

        assert u["search_calls"] >= 0 and u["daily_search_calls"] == limits()["daily_search_calls"]
