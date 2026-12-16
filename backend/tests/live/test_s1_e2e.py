"""S1 真实多步任务：真模型 + 真浏览器 + 持久任务，经 API 创建并轮询。证据写入 runtime/live/S1/。"""

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from geo.api.app import app
from geo.storage.db import engine
from geo.subjects.bootstrap import configured_subject

pytestmark = pytest.mark.live
EVID = Path(__file__).resolve().parents[3] / "runtime" / "live" / "S1"


def wait(c, tid, until, timeout=240):
    t0 = time.time()
    while time.time() - t0 < timeout:
        d = c.get(f"/api/tasks/{tid}").json()
        if d["status"] in until:
            return d
        time.sleep(2)
    raise AssertionError(f"超时，最后状态 {d['status']}")


def test_real_multistep_site_task():
    settings = configured_subject(require_website=True)
    with engine().begin() as conn:
        conn.execute(text("TRUNCATE operation_record, task_step, task_execution, task CASCADE"))
    with TestClient(app) as c:
        r = c.post(
            "/api/tasks",
            json={
                "goal": f"打开 {settings.website} ，读取首页，再点进一个介绍服务或关于我们的页面读取内容，"
                "最后用 3 句话概括这家机构做什么、提供哪些服务。只根据页面实际内容回答，页面里没有就说没有。",
                "spec": {"budget": {"max_steps": 16}},
            },
        )
        tid = r.json()["id"]
        d = wait(c, tid, {"succeeded", "partial", "failed", "paused", "waiting_user", "verifying"})
        EVID.mkdir(parents=True, exist_ok=True)
        (EVID / "e2e_site_task.json").write_text(
            json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(d, ensure_ascii=False)[:1500])
        assert d["status"] == "succeeded", d
        tools = [s["tool"] for s in d["steps"] if s["kind"] == "tool"]
        assert len(tools) >= 3 and "browser_act" in tools
