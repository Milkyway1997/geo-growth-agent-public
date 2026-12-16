"""持久任务 Worker（3.5／08）：租约领取、循环执行收口、可恢复错误退避、浏览器接管会话复用。

- 队列只投递 task id；状态以 `task` 为准（进程内线程作业丢失后由租约过期重新领取）。
- 可恢复错误（网络、限流、平台 5xx）转 `retry_wait` 并按 attempt 退避；鉴权／代码错误直接 `failed`。
- 全局额度触发转 `paused(budget_daily)`，保留进度等恢复条件（13.4）。
- 浏览器一个 profile 同时只开一个会话；任务执行与「任务与接管」页共用同一会话。
"""

from __future__ import annotations

import logging
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from geo.jobs import queue
from geo.model_gateway.gateway import ModelError, ModelGateway
from geo.model_gateway.usage import BudgetExceeded
from geo.runners import browser as browser_runner
from geo.runners.browser import BrowserSession
from geo.runtime.loop import run_execution
from geo.storage.db import session_scope
from geo.storage.models import Task, TaskExecution, TaskStatus
from geo.tools.browser_tools import register_browser_tools
from geo.tools.contracts import ToolRegistry

log = logging.getLogger("geo.worker")

DEFAULT_PROFILE = "qwen"  # 与 config/surfaces.yaml、脚本默认一致
MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 15
IDLE_SECONDS = 1.0
# tool 模型默认 120s，浏览器单次调用通常 60s。一组可含多个工具，但不能替永久挂起的线程续租。
MAX_NO_PROGRESS_SECONDS = 15 * 60
RETRYABLE_MODEL_ERRORS = {"network", "rate_limit", "http"}


class Worker:
    """单进程后台 Worker：领取任务 → 执行循环 → 写回状态。"""

    def __init__(
        self,
        gateway=None,
        worker_id: str | None = None,
        profile: str | None = None,
        idle_seconds: float = IDLE_SECONDS,
    ):
        self.worker_id = worker_id or f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
        self.profile = profile or DEFAULT_PROFILE
        self.idle_seconds = idle_seconds
        self._gateway = gateway
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._session: BrowserSession | None = None
        self._session_lock = threading.Lock()

    # —— 生命周期 ——
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="geo-worker", daemon=True)
        self._thread.start()
        log.info("worker %s started (profile=%s)", self.worker_id, self.profile)

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout)
        with self._session_lock:
            session, self._session = self._session, None
        if session is not None:
            try:
                session.close()
            except (OSError, RuntimeError) as e:
                log.error("close browser session failed (%s)", type(e).__name__)

    # —— 会话释放 ——
    def reset_session(self, close: bool = True) -> None:
        """关闭当前托管的浏览器会话（登录批次完成后释放 profile 锁；下次按需重建）。"""
        with self._session_lock:
            session, self._session = self._session, None
        if close and session is not None:
            try:
                session.close()
            except (OSError, RuntimeError) as e:
                log.error("close worker session failed (%s)", type(e).__name__)

    # —— 接管页使用 ——
    def current_session(self) -> BrowserSession | None:
        """Read-only dashboard requests must never launch a browser."""
        with self._session_lock:
            return self._session if self._session and not self._session.closed else None

    def get_session(self) -> BrowserSession:
        """返回与任务执行共用的 profile 会话；一个 profile 同时只应有一个浏览器。"""
        with self._session_lock:
            if self._session is None or self._session.closed:
                self._session = browser_runner.get_session(self.profile)
            return self._session

    @property
    def gateway(self):
        if self._gateway is None:
            self._gateway = ModelGateway()
        return self._gateway

    # —— 主循环 ——
    def _loop(self) -> None:
        while not self._stop.is_set():
            work = self._claim()
            if work is None:
                self._stop.wait(self.idle_seconds)
                continue
            task_id, execution_id, attempt = work
            try:
                self._execute(task_id, execution_id, attempt)
            except SQLAlchemyError as e:
                # 连失败收口都无法写库时，保留原租约等待正常接管，不在这里重放外部动作。
                log.error("task %s finalization unavailable (%s)", task_id, type(e).__name__)
                self._stop.wait(self.idle_seconds)

    def _claim(self):
        try:
            with session_scope() as s:
                got = queue.claim(s, self.worker_id)
                if got is None:
                    return None
                task, execution = got
                return task.id, execution.id, execution.attempt
        except Exception as e:  # noqa: BLE001 领取失败应退避，不退出工作线程或输出数据库参数。
            log.error("claim failed (%s)", type(e).__name__)
            self._stop.wait(self.idle_seconds)
            return None

    @contextmanager
    def _maintain_lease(self, task_id, execution_id, version: int):
        """慢调用期间以独立短事务续租。失去租约后只允许原线程退出，不可复活旧执行。"""
        done = threading.Event()

        def pulse() -> None:
            last_progress, last_version = time.monotonic(), version
            while not done.wait(queue.LEASE.total_seconds() / 3):
                if self._stop.is_set():
                    return
                try:
                    with session_scope() as s:
                        if not queue.heartbeat(s, task_id, self.worker_id, execution_id):
                            return
                        current = s.get(Task, task_id).version
                    if current != last_version:
                        last_progress, last_version = time.monotonic(), current
                    elif time.monotonic() - last_progress >= MAX_NO_PROGRESS_SECONDS:
                        log.warning("task %s stalled, stopping lease renewal", task_id)
                        return
                except Exception as e:  # noqa: BLE001 仅记录分类，后续写入仍需通过数据库的租约检查。
                    log.error("task %s lease renewal failed (%s)", task_id, type(e).__name__)
                    return

        thread = threading.Thread(target=pulse, name="geo-worker-lease", daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join(timeout=1)

    def _active(
        self, s, task_id, execution_id, attempt: int | None = None
    ) -> tuple[Task, TaskExecution] | None:
        current = queue.current_attempt(
            s, task_id, execution_id, self.worker_id, lock=True, include_interrupted=True
        )
        if current is None:
            return None
        task, execution = current
        if attempt is not None and execution.attempt != attempt:
            return None
        if task.status != TaskStatus.RUNNING:
            execution.status, execution.stop_reason = task.status, task.status_reason or "user"
            execution.ended_at = datetime.now(UTC)
            return None
        return current

    def _execute(self, task_id, execution_id, attempt: int) -> None:
        try:
            with session_scope() as s:
                current = self._active(s, task_id, execution_id, attempt)
                if current is None:
                    return
                task, execution = current
            with self._maintain_lease(task_id, execution_id, task.version), session_scope() as s:
                registry = self._build_registry()
                run_execution(
                    s,
                    task,
                    execution,
                    self.gateway,
                    registry,
                    self.worker_id,
                    worker_owned_session=True,
                )
        except BudgetExceeded:
            log.warning("task %s paused by budget", task_id)
            self._defer(task_id, execution_id, "budget_daily")
        except Exception as e:  # noqa: BLE001 执行异常：收口为退避或失败，不静默丢失
            self._handle_failure(task_id, execution_id, attempt, e)

    def _build_registry(self) -> ToolRegistry:
        registry = ToolRegistry()
        register_browser_tools(registry, self.get_session())
        return registry

    # —— 收口 ——
    def _defer(self, task_id, execution_id, reason: str) -> None:
        with session_scope() as s:
            current = self._active(s, task_id, execution_id)
            if current is None:
                return
            task, execution = current
            task.status, task.status_reason = TaskStatus.PAUSED, reason
            task.version += 1
            execution.status, execution.stop_reason = "paused", reason
            execution.ended_at = datetime.now(UTC)

    def _handle_failure(self, task_id, execution_id, attempt: int, exc: Exception) -> None:
        # 第三方异常可能包含 URL 参数、数据库绑定值或页面原文。只保留受控分类和恢复建议。
        log.error("task %s attempt %s failed (%s)", task_id, attempt, type(exc).__name__)
        retryable = isinstance(exc, ModelError) and exc.kind in RETRYABLE_MODEL_ERRORS
        reason = f"{type(exc).__name__}：任务执行失败，请按任务编号和尝试次数核对最近一步"
        if retryable:
            reason = (
                f"模型服务暂不可用（{exc.kind}）。请检查网络、供应商状态及当前账户限流。"
                "系统会在重试次数内退避，达到尝试上限后请核对已有结果和费用，再手动决定是否继续。"
            )
        elif isinstance(exc, ModelError):
            reason = {
                "auth": "模型鉴权失败，请核对供应商密钥及权限",
                "config": "模型配置不适用，请检查模型名和参数",
                "invalid_response": "模型响应格式不完整，请先核对账单和服务状态",
                "refusal": "模型拒答，请人工核对任务目的及输入",
            }.get(exc.kind, reason)
        with session_scope() as s:
            current = self._active(s, task_id, execution_id, attempt)
            if current is None:
                return
            task, execution = current
            now = datetime.now(UTC)
            execution.status, execution.stop_reason = "failed", reason
            execution.ended_at = now
            if retryable and attempt < MAX_ATTEMPTS:
                task.status, task.status_reason = TaskStatus.RETRY_WAIT, reason
                task.run_after = now + timedelta(seconds=RETRY_BASE_SECONDS * attempt)
            else:
                task.status, task.status_reason = TaskStatus.FAILED, reason
            task.version += 1
