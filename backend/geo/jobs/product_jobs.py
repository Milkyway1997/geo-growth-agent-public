"""产品后台作业的持久化访问（起草/发布/审计/推荐/竞品/文案/Agent 发布）。

进度写 PostgreSQL；进程重启后 running → interrupted，前端提示重试。业务幂等仍由各业务表保证。
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import String, and_, cast, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from geo.jobs.errors import public_error
from geo.storage.db import session_scope
from geo.storage.models import Action, ContentItem, ProductJob

INTERRUPTED_ERROR = "服务重启，任务中断，请重试"
STATE_PREFIX = "state:"  # 借用本表存少量系统状态（如每日推送记录）：不显示在作业列表


def _out(j: ProductJob) -> dict:
    error = j.error
    if error and error != INTERRUPTED_ERROR:
        error = public_error(error)
    return {"status": j.status, "error": error, "result": j.result or {}}


def start_job(key: str) -> bool:
    """原子领取/启动一个作业：已有 running 时返回 False，不覆盖、不并发跑两个线程。"""
    now = datetime.now(UTC)
    with session_scope() as s:
        ins = (
            pg_insert(ProductJob)
            .values(key=key, status="running", error=None, result={}, updated_at=now)
            .on_conflict_do_nothing(index_elements=["key"])
            .returning(ProductJob.key)
        )
        # 用 RETURNING 判断是否真的插入成功（psycopg 对 ON CONFLICT DO NOTHING 的 rowcount 不可靠）
        if s.execute(ins).scalar_one_or_none() is not None:
            return True
        # 行已存在：只有非 running 才能领取（UPDATE 自带行锁，避免两个请求同时抢）
        res = s.execute(
            update(ProductJob)
            .where(ProductJob.key == key, ProductJob.status != "running")
            .values(status="running", error=None, result={}, updated_at=now)
        )
        return res.rowcount == 1


def finish_job(key: str, status: str = "done", error: str | None = None) -> None:
    with session_scope() as s:
        j = s.get(ProductJob, key)
        if j is None:
            s.add(
                ProductJob(
                    key=key,
                    status=status,
                    error=error,
                    result={},
                    updated_at=datetime.now(UTC),
                )
            )
        else:
            j.status, j.error, j.updated_at = status, error, datetime.now(UTC)


def set_job_result(key: str, result: dict) -> None:
    with session_scope() as s:
        j = s.get(ProductJob, key)
        if j is not None:
            j.result = result
            j.updated_at = datetime.now(UTC)


def get_job(key: str) -> dict | None:
    if key.startswith(STATE_PREFIX):
        return None
    with session_scope() as s:
        j = s.get(ProductJob, key)
        return _out(j) if j is not None else None


def jobs_by_key(s, keys: list[str]) -> dict[str, dict]:
    """Bulk read restricted to the requested runs, including older jobs."""
    keys = [k for k in keys if not k.startswith(STATE_PREFIX)]
    if not keys:
        return {}
    from sqlalchemy import any_

    return {
        j.key: _out(j) for j in s.scalars(select(ProductJob).where(ProductJob.key == any_(keys)))
    }


def content_jobs(s, subject_id, limit: int = 500) -> dict[str, dict]:
    """Scope before limiting. A draft may predate its item, a publish job its receipt."""
    key = ProductJob.key
    drafts = select("draft:" + cast(Action.id, String)).where(Action.subject_id == subject_id)
    items = select(cast(ContentItem.id, String)).where(ContentItem.subject_id == subject_id)
    # Cast known UUIDs to text, never cast an untrusted or historical job key to UUID.
    jobs = (
        select(ProductJob)
        .where(
            or_(
                key.in_(drafts),
                and_(
                    key.op("~")(r"^publish:[^:]+:[^:]+$"), func.split_part(key, ":", 2).in_(items)
                ),
            )
        )
        .order_by(ProductJob.updated_at.desc(), key)
        .limit(limit)
    )
    return {j.key: _out(j) for j in s.scalars(jobs)}


def all_jobs(prefixes: tuple[str, ...] | None = None, limit: int = 500) -> dict[str, dict]:
    with session_scope() as s:
        q = select(ProductJob).order_by(ProductJob.updated_at.desc()).limit(limit)
        q = q.where(~ProductJob.key.startswith(STATE_PREFIX))
        if prefixes:
            q = q.where(or_(*[ProductJob.key.startswith(p) for p in prefixes]))
        rows = s.scalars(q).all()
        out = {j.key: _out(j) for j in rows}
    return out


def recover_interrupted() -> int:
    """启动时调用：上次进程留下的 running 任务已不可能继续，标 interrupted 让用户重试。"""
    with session_scope() as s:
        n = s.execute(
            update(ProductJob)
            .where(ProductJob.status == "running")
            .values(status="interrupted", error=INTERRUPTED_ERROR, updated_at=datetime.now(UTC))
        ).rowcount
    return int(n or 0)
