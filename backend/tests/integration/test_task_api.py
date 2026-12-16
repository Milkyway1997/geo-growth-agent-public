"""任务 API 的暂停/恢复/取消语义（HTTP 层）：状态迁移、幂等、已结束任务不改、未知任务 404。"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from geo.api.app import app
from geo.storage.db import engine


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("GEO_START_WORKER", "0")  # 只测 API 语义，不起后台 Worker
    with engine().begin() as c:
        c.execute(text("TRUNCATE operation_record, task_step, task_execution, task CASCADE"))


def _status(c: TestClient, tid: str) -> str:
    return c.get(f"/api/tasks/{tid}").json()["status"]


def test_task_pause_resume_cancel_transitions():
    with TestClient(app) as c:
        tid = c.post("/api/tasks", json={"goal": "暂停/恢复/取消测试"}).json()["id"]
        assert _status(c, tid) == "queued"

        assert c.post(f"/api/tasks/{tid}/pause").json() == {"ok": True}
        assert _status(c, tid) == "paused"
        # 已暂停再暂停：幂等、不报错、返回未变更
        assert c.post(f"/api/tasks/{tid}/pause").json() == {"ok": False}

        assert c.post(f"/api/tasks/{tid}/resume").json() == {"ok": True}
        assert _status(c, tid) == "queued"
        # 非 paused/waiting_user 不能恢复
        assert c.post(f"/api/tasks/{tid}/resume").json() == {"ok": False}

        assert c.post(f"/api/tasks/{tid}/cancel").json() == {"ok": True}
        assert _status(c, tid) == "cancelled"
        assert c.post(f"/api/tasks/{tid}/cancel").json() == {"ok": False}
        # 已结束任务不能被暂停/恢复
        assert c.post(f"/api/tasks/{tid}/pause").json() == {"ok": False}
        assert c.post(f"/api/tasks/{tid}/resume").json() == {"ok": False}
        assert _status(c, tid) == "cancelled"


def test_task_api_unknown_task_returns_404():
    missing = "00000000-0000-0000-0000-000000000000"
    with TestClient(app) as c:
        for action in ("pause", "resume", "cancel"):
            r = c.post(f"/api/tasks/{missing}/{action}")
            assert r.status_code == 404, action


def test_session_open_validates_urls_and_close_is_idempotent(monkeypatch):
    monkeypatch.setenv("GEO_START_WORKER", "0")
    with TestClient(app) as c:
        assert c.post("/api/session/open", json={"urls": ["ftp://x", ""]}).status_code == 422
        r = c.post("/api/session/close", json={"profile": "no-such-profile"})
        assert r.status_code == 200 and r.json()["closed"] is False
