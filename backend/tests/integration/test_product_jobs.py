"""P0-2 任务持久化：起草/发布等后台作业落库，重启后 running→interrupted，不再随进程丢失。"""

import threading
import time

import pytest
from sqlalchemy import text

from geo.api import product as P
from geo.api.app import app, recover_on_startup
from geo.jobs import product_jobs as PJ
from geo.storage.db import engine, session_scope
from geo.storage.models import ProductJob


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(text("TRUNCATE product_job"))
    yield
    with engine().begin() as c:
        c.execute(text("TRUNCATE product_job"))


def test_job_survives_process_restart_and_is_marked_interrupted():
    PJ.start_job("draft:job-1")
    assert PJ.get_job("draft:job-1")["status"] == "running"
    PJ.set_job_result("draft:job-1", {"ok": True})
    PJ.finish_job("draft:job-1", "done")
    assert PJ.get_job("draft:job-1") == {"status": "done", "error": None, "result": {"ok": True}}

    # 模拟进程重启：上次仍在 running 的作业不可能继续执行，启动恢复必须标 interrupted
    PJ.start_job("publish:job-2:test_cms")
    out = recover_on_startup()
    assert out["jobs_marked_interrupted"] >= 1
    j = PJ.get_job("publish:job-2:test_cms")
    assert j["status"] == "interrupted" and "中断" in j["error"] and "重试" in j["error"]
    # 已完成的结果不受重启影响
    assert PJ.get_job("draft:job-1")["status"] == "done"

    PJ.start_job("audit:job-3")
    PJ.finish_job("audit:job-3", "failed", "TimeoutError: x")
    assert PJ.get_job("audit:job-3")["status"] == "failed"
    with session_scope() as s:
        assert s.get(ProductJob, "audit:job-3").error == "TimeoutError: x"


def test_spawn_persists_running_done_failed_and_jobs_api_reads_db():
    from fastapi.testclient import TestClient

    P._spawn("draft:spawn-ok", lambda: None)
    for _ in range(20):
        if PJ.get_job("draft:spawn-ok")["status"] != "running":
            break
        time.sleep(0.05)
    assert PJ.get_job("draft:spawn-ok")["status"] == "done"

    def boom():
        raise RuntimeError("boom")

    P._spawn("publish:spawn-fail:test_cms", boom)
    for _ in range(20):
        if PJ.get_job("publish:spawn-fail:test_cms")["status"] != "running":
            break
        time.sleep(0.05)
    j = PJ.get_job("publish:spawn-fail:test_cms")
    assert j["status"] == "failed" and "boom" in j["error"]

    # 新进程（无内存状态）也能从 /api/jobs 读到持久化作业
    c = TestClient(app)
    data = c.get("/api/jobs").json()
    assert data["draft:spawn-ok"]["status"] == "done"
    assert data["publish:spawn-fail:test_cms"]["status"] == "failed"
    one = c.get("/api/jobs/draft:spawn-ok").json()
    assert one["status"] == "done" and one["result"] == {}
    # 不存在的键仍返回 none 口径
    assert c.get("/api/jobs/draft:nope").json()["status"] == "none"
    # _jobs 兼容视图不再依赖进程内 dict
    assert "draft:spawn-ok" in P._jobs
    assert any(k.startswith("draft:") for k in P._jobs)


def test_start_job_is_atomic_only_one_claimer():
    """P2-6：两个请求同时抢同 key，只有一个能领取（不覆盖/不并发跑两个）。"""
    results: list[bool] = []
    barrier = threading.Barrier(2)

    def claim():
        barrier.wait()
        results.append(PJ.start_job("draft:race"))

    ts = [threading.Thread(target=claim) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(results) == [False, True]
    assert PJ.get_job("draft:race")["status"] == "running"
