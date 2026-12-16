from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from geo.envfile import load_env

load_env()  # 仓库根 .env：只补充未设置的变量，不打印不记录（不经 mac-start.sh 启动时也能拿到模型 Key）

from geo.jobs.queue import enqueue
from geo.runners.browser import PROFILE_PATTERN
from geo.runtime.loop import pause, resume
from geo.runtime.worker import Worker
from geo.storage.db import session_scope
from geo.storage.models import Task, TaskStatus, TaskStep

_worker: Worker | None = None
gateway_factory = None  # 测试可注入；默认用真实 ModelGateway


def recover_on_startup() -> dict:
    """重启后收口：进程内线程作业已丢失，把停在 running 的 run 置为 partial（剩余单元可继续），
    把停在 dispatched 的计划触发记为 failed(interrupted)。已完成的结果与发布账本不受影响。"""
    from sqlalchemy import update

    from geo.jobs.product_jobs import recover_interrupted
    from geo.storage.models import Run, ScheduleFire

    with session_scope() as s:
        r1 = s.execute(update(Run).where(Run.status == "running").values(status="partial")).rowcount
        r2 = s.execute(
            update(ScheduleFire)
            .where(ScheduleFire.status == "dispatched")
            .values(status="failed", result={"error": "interrupted_by_restart"})
        ).rowcount
    r3 = recover_interrupted()
    return {"runs_marked_partial": r1, "fires_marked_failed": r2, "jobs_marked_interrupted": r3}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """A second process must not recover the live instance's in-process work.

    This application uses local browser profiles and threads. Hold a dedicated
    PostgreSQL session for this lifespan, detach it from the pool, and have
    connection close release the session lock on any startup/shutdown path.
    """
    from geo.storage.db import engine

    with engine().connect().execution_options(isolation_level="AUTOCOMMIT") as owner:
        owner.detach()
        if not owner.exec_driver_sql("SELECT pg_try_advisory_lock(1195724593, 1)").scalar_one():
            raise RuntimeError("GEO API already running on this database. Use a single API worker.")
        recover_on_startup()
        async with _services():
            yield


@asynccontextmanager
async def _services():
    global _worker
    if os.environ.get("GEO_START_WORKER", "1") == "1":
        _worker = Worker(gateway=gateway_factory() if gateway_factory else None)
        _worker.start()
    sched = None
    if (
        os.environ.get("GEO_START_SCHEDULER", "1") == "1"
        and os.environ.get("GEO_START_WORKER", "1") == "1"
    ):
        from geo.scheduler.runner import SchedulerThread

        sched = SchedulerThread()
        sched.start()
    try:
        yield
    finally:
        from geo.runners.browser import close_all_sessions

        if sched:
            sched.stop()
        worker, _worker = _worker, None
        if worker:
            worker.stop()
        close_all_sessions()


app = FastAPI(title="GEO Agent", lifespan=lifespan)
from geo.api.product import media_files
from geo.api.product import router as product_router

app.include_router(product_router)
app.include_router(media_files)


from geo.api.app_auth import auth


class TaskIn(BaseModel):
    goal: str
    spec: dict = {}


def _task_out(t: Task) -> dict:
    return {
        "id": str(t.id),
        "goal": t.goal,
        "status": t.status,
        "status_reason": t.status_reason,
        "result": t.result,
        "created_at": t.created_at.isoformat(),
    }


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/tasks", dependencies=[Depends(auth)])
def create_task(body: TaskIn) -> dict:
    with session_scope() as s:
        return _task_out(enqueue(s, body.goal, body.spec))


@app.get("/api/tasks", dependencies=[Depends(auth)])
def list_tasks() -> list[dict]:
    with session_scope() as s:
        return [
            _task_out(t) for t in s.scalars(select(Task).order_by(Task.created_at.desc()).limit(50))
        ]


@app.get("/api/tasks/{task_id}", dependencies=[Depends(auth)])
def get_task(task_id: uuid.UUID) -> dict:
    with session_scope() as s:
        t = s.get(Task, task_id)
        if t is None:
            raise HTTPException(404)
        steps = s.scalars(
            select(TaskStep)
            .where(TaskStep.task_id == t.id)
            .order_by(TaskStep.created_at, TaskStep.seq)
        )
        return {
            **_task_out(t),
            "steps": [
                {
                    "seq": x.seq,
                    "kind": x.kind,
                    "summary": x.summary,
                    "tool": x.payload.get("tool"),
                    "status": x.payload.get("status"),
                }
                for x in steps
            ],
        }


@app.post("/api/tasks/{task_id}/pause", dependencies=[Depends(auth)])
def pause_task(task_id: uuid.UUID) -> dict:
    with session_scope() as s:
        if s.get(Task, task_id) is None:
            raise HTTPException(404, "任务不存在")
        changed = pause(s, task_id)
    return {"ok": changed}


@app.post("/api/tasks/{task_id}/resume", dependencies=[Depends(auth)])
def resume_task(task_id: uuid.UUID) -> dict:
    with session_scope() as s:
        if s.get(Task, task_id) is None:
            raise HTTPException(404, "任务不存在")
        changed = resume(s, task_id)
    return {"ok": changed}


@app.post("/api/tasks/{task_id}/cancel", dependencies=[Depends(auth)])
def cancel_task(task_id: uuid.UUID) -> dict:
    with session_scope() as s:
        t = s.get(Task, task_id, with_for_update=True)
        if t is None:
            raise HTTPException(404, "任务不存在")
        if t.status in ("succeeded", "failed", "partial", "cancelled"):
            return {"ok": False}
        t.status, t.status_reason = TaskStatus.CANCELLED, "user"
    return {"ok": True}


# —— 接管通道 ——
def _sess():
    if _worker is None:
        raise HTTPException(503, "Worker 未启动")
    try:
        return _worker.get_session()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(503, f"浏览器未就绪：{type(e).__name__}") from e


@app.get("/api/session", dependencies=[Depends(auth)])
def session_info() -> dict:
    worker = _worker
    s = worker.current_session() if worker else None
    return {
        "worker_enabled": worker is not None,
        "active": s is not None,
        "profile": worker.profile if worker else None,
        "control_owner": s.control_owner if s else "agent" if worker else None,
    }


@app.get("/api/session/qwen-state", dependencies=[Depends(auth)])
def qwen_state() -> dict:
    """登录/风控诊断：返回千问页面是否登录、是否出现验证码、模式与回答数（不返回账号信息）。"""
    from geo.platforms.qwen_web.skill import _STATE_JS

    sess = _sess()
    st = sess.call(lambda p: p.evaluate(_STATE_JS))
    return {
        "profile": sess.profile,
        "logged_out": bool(st.get("loggedOut")),
        "captcha": bool(st.get("captcha")),
        "mode": st.get("mode"),
        "answers": st.get("answers"),
        "generating": bool(st.get("generating")),
    }


@app.get("/api/session/frame", dependencies=[Depends(auth)])
def session_frame() -> dict:
    worker = _worker
    s = worker.current_session() if worker else None
    if not s or s.control_owner != "human":
        raise HTTPException(409, "请先接管浏览器")
    image = s.screenshot_b64()
    if s.control_owner != "human" or worker.current_session() is not s:
        raise HTTPException(409, "接管已结束")
    return {"control_owner": s.control_owner, "jpeg_b64": image}


class OpenUrlsIn(BaseModel):
    urls: list[str]
    profile: str = Field(default="qwen", pattern=PROFILE_PATTERN)


class CloseProfileIn(BaseModel):
    profile: str = Field(pattern=PROFILE_PATTERN)


@app.post("/api/session/open", dependencies=[Depends(auth)])
def session_open(body: OpenUrlsIn) -> dict:
    """登录批次用：在指定 profile 的可见浏览器里批量打开需要登录的网址（只接受 http/https）。

    profile 与 Worker 当前 profile 相同则复用 Worker 会话，否则单独开一个该 profile 的可见窗口
    （登录完成后调用 /api/session/close 释放，供探查脚本/技能复用该 profile）。
    """
    urls = [u.strip() for u in body.urls if u.strip().startswith(("http://", "https://"))][:10]
    if not urls:
        raise HTTPException(422, "需要至少一个 http(s) 网址")
    from geo.runners import browser as browser_runner

    if _worker is not None and body.profile == _worker.profile:
        sess = _worker.get_session()
    else:
        sess = browser_runner.get_session(body.profile)
    return {"profile": body.profile, "tabs": sess.open_tabs(urls)}


@app.post("/api/session/close", dependencies=[Depends(auth)])
def session_close(body: CloseProfileIn) -> dict:
    """关闭某个 profile 的登录窗口，释放 profile 锁（登录态已持久化在 profile 目录）。"""
    from geo.runners import browser as browser_runner

    closed = browser_runner.close_session(body.profile)
    if _worker is not None and body.profile == _worker.profile:
        _worker.reset_session(close=True)
        closed = True
    return {"closed": closed, "profile": body.profile}


@app.post("/api/session/takeover", dependencies=[Depends(auth)])
def takeover() -> dict:
    _sess().take_control()
    return {"control_owner": "human"}


@app.post("/api/session/return", dependencies=[Depends(auth)])
def give_back() -> dict:
    _sess().return_control()
    return {"control_owner": "agent"}


@app.post("/api/session/input", dependencies=[Depends(auth)])
def session_input(ev: dict) -> dict:
    try:
        _sess().human_input(ev)
    except PermissionError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


# —— 单服务部署：若存在前端构建产物，则由本服务直接提供（IT 只需起一个进程）——
_dist = os.environ.get("GEO_WEB_DIST")
if _dist and os.path.isdir(_dist):
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=_dist, html=True), name="web")
