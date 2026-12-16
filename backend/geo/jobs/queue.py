"""PG 队列：FOR UPDATE SKIP LOCKED + 租约。队列只投递 task ID，状态以 task 为准。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from geo.storage.models import Task, TaskExecution, TaskStatus, TaskStep

LEASE = timedelta(seconds=60)


def enqueue(s: Session, goal: str, spec: dict | None = None, subject_id=None) -> Task:
    t = Task(goal=goal, spec=spec or {}, subject_id=subject_id, status=TaskStatus.QUEUED)
    s.add(t)
    s.flush()
    return t


def _latest(s: Session, task_id: uuid.UUID) -> TaskExecution | None:
    return s.scalar(
        select(TaskExecution)
        .where(TaskExecution.task_id == task_id)
        .order_by(TaskExecution.attempt.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )


def claim(s: Session, owner: str) -> tuple[Task, TaskExecution] | None:
    """原子领取一个 queued/retry_wait 到期任务，或租约已过期的 running 任务（Worker 崩溃恢复）。"""
    now = datetime.now(UTC)
    q = (
        select(Task)
        .where(
            or_(
                (Task.status.in_([TaskStatus.QUEUED, TaskStatus.RETRY_WAIT]))
                & (or_(Task.run_after.is_(None), Task.run_after <= now)),
                (Task.status == TaskStatus.RUNNING) & (Task.lease_expires_at <= now),
            )
        )
        .order_by(Task.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    t = s.execute(q).scalar_one_or_none()
    if t is None:
        return None
    previous = _latest(s, t.id)
    if previous and previous.status == "running" and previous.ended_at is None:
        previous.status, previous.ended_at = "interrupted", now
        previous.stop_reason = "lease_expired" if t.status == TaskStatus.RUNNING else "superseded"
    attempt = previous.attempt + 1 if previous else 1
    t.status, t.lease_owner, t.lease_expires_at = TaskStatus.RUNNING, owner, now + LEASE
    t.version += 1
    ex = TaskExecution(task_id=t.id, attempt=attempt)
    s.add(ex)
    s.flush()
    return t, ex


def current_attempt(
    s: Session,
    task_id: uuid.UUID,
    execution_id: uuid.UUID,
    owner: str,
    *,
    lock: bool = False,
    include_interrupted: bool = False,
) -> tuple[Task, TaskExecution] | None:
    """修改前锁定任务再读最新轮次。Worker 名可重用，不能单独作为续租或写入凭据。"""
    t = s.get(Task, task_id, with_for_update=lock, populate_existing=True)
    if t is None or t.lease_owner != owner:
        return None
    if t.status != TaskStatus.RUNNING and not (
        include_interrupted and t.status in (TaskStatus.PAUSED, TaskStatus.CANCELLED)
    ):
        return None
    ex = _latest(s, task_id)
    if ex is None or ex.id != execution_id or ex.status != "running" or ex.ended_at is not None:
        return None
    if t.lease_expires_at is None or t.lease_expires_at <= datetime.now(UTC):
        return None
    return t, ex


def heartbeat(s: Session, task_id: uuid.UUID, owner: str, execution_id: uuid.UUID) -> bool:
    current = current_attempt(s, task_id, execution_id, owner, lock=True)
    if current is None:
        return False
    t, _ = current
    t.lease_expires_at = datetime.now(UTC) + LEASE
    return True


def add_step(
    s: Session,
    task: Task,
    ex: TaskExecution,
    kind: str,
    summary: str | None = None,
    payload: dict | None = None,
) -> TaskStep:
    """步骤与任务状态更新在同一事务（由调用方提交）。"""
    seq = (
        s.execute(
            select(TaskStep.seq)
            .where(TaskStep.execution_id == ex.id)
            .order_by(TaskStep.seq.desc())
            .limit(1)
        ).scalar()
        or 0
    ) + 1
    st = TaskStep(
        task_id=task.id,
        execution_id=ex.id,
        seq=seq,
        kind=kind,
        summary=summary,
        payload=payload or {},
    )
    s.add(st)
    task.version += 1
    s.flush()
    return st
