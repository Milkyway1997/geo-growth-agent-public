from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from geo.jobs.errors import failure_summary, public_error
from geo.storage.models import Schedule, ScheduleFire

log = logging.getLogger("geo.scheduler")

RETRY_LIMIT = 2  # 含首次派发在内最多尝试次数
RETRY_DELAY_S = 60.0  # 失败后至少等待多久才重投（可恢复错误按返回信息退避）
RETRY_PER_TICK = 5  # 每 tick 最多重投数量，避免故障时集中风暴


@dataclass(frozen=True)
class _LatestFire:
    scheduled_at: datetime
    status: str
    result: dict


def _public_result(result: dict | None) -> dict:
    """Also protect pre-upgrade failures in schedule history and weekly review substeps."""
    data = dict(result or {})
    if data.get("error"):
        data["error"] = public_error(data["error"])
    for key in ("fixed_panel", "retrieval", "plan"):
        step = data.get(key)
        if isinstance(step, dict):
            if step.get("error"):
                data[key] = {**step, "error": public_error(step["error"])}
            if step.get("reason") and (key == "plan" or step.get("status") == "failed"):
                data[key] = {**data[key], "reason": public_error(step["reason"])}
    if isinstance(data.get("drafts"), list):
        data["drafts"] = [
            {**item, "error": public_error(item["error"])}
            if isinstance(item, dict) and item.get("error")
            else item
            for item in data["drafts"]
        ]
    return data


def schedules_with_latest(s: Session, subject_id, *, enabled_only: bool = False):
    """Latest attempt per schedule using the (schedule_id, scheduled_at) index."""
    latest = (
        select(ScheduleFire.id)
        .where(ScheduleFire.schedule_id == Schedule.id)
        .order_by(ScheduleFire.scheduled_at.desc())
        .limit(1)
        .correlate(Schedule)
        .scalar_subquery()
    )
    query = (
        select(Schedule, ScheduleFire)
        .outerjoin(ScheduleFire, ScheduleFire.id == latest)
        .where(Schedule.subject_id == subject_id)
        .order_by(Schedule.created_at, Schedule.id)
    )
    if enabled_only:
        query = query.where(Schedule.enabled.is_(True))
    return [
        (
            sc,
            _LatestFire(fire.scheduled_at, fire.status, _public_result(fire.result))
            if fire
            else None,
        )
        for sc, fire in s.execute(query)
    ]


def _dispatch_one(s: Session, sc: Schedule, fire: ScheduleFire, dispatch) -> None:
    try:
        result = dispatch(sc, fire) or {}
        fire.status = "done"
        previous = dict(fire.result or {})
        previous.pop("error", None)
        previous.pop("failed_at", None)
        fire.result = _public_result({**previous, **result})
    except Exception as exc:  # noqa: BLE001 - persist a safe diagnosis for any dispatch failure
        summary = failure_summary(exc)
        fire.status = "failed"
        fire.result = {
            **_public_result(fire.result),
            "error": summary,
            "failed_at": datetime.now(UTC).timestamp(),
        }
        log.error("schedule dispatch failed (fire=%s, %s)", fire.id, summary)


def _retry_failed(s: Session, dispatch, now: datetime, retry_after_s: float) -> int:
    """重投失败的派发：只重投**只读、可安全重复**的 audit 计划（monitor 有采样成本与重复风险，
    失败运行本身已落库，交给补采接口处理）。同一 (schedule_id, scheduled_at) 的 fire 复用，不新增触发点。"""
    from sqlalchemy import func

    # Limit only eligible work. Claim one row per transaction, since committing a
    # batch would release the other locks before their dispatch.
    cutoff = datetime.now(UTC).timestamp() - retry_after_s
    eligible = (
        select(ScheduleFire, Schedule)
        .join(Schedule, Schedule.id == ScheduleFire.schedule_id)
        .where(
            ScheduleFire.status == "failed",
            Schedule.enabled.is_(True),
            Schedule.kind == "audit",
            ScheduleFire.result["retry_exhausted"].as_boolean().is_not(True),
        )
        .order_by(ScheduleFire.created_at, ScheduleFire.id)
        .with_for_update(of=ScheduleFire, skip_locked=True)
        .execution_options(populate_existing=True)
        .limit(1)
    )
    if retry_after_s > 0:
        eligible = eligible.where(
            func.coalesce(ScheduleFire.result["failed_at"].as_float(), 0) <= cutoff
        )
    retried = 0
    for _ in range(RETRY_PER_TICK):
        row = s.execute(eligible).first()
        if row is None:
            break
        fire, sc = row
        res = _public_result(fire.result)
        attempts = int(res.get("attempts", 1))
        if attempts >= RETRY_LIMIT:
            fire.result = {**res, "retry_exhausted": True}
            s.commit()
            continue
        res["attempts"] = attempts + 1
        fire.status, fire.result = "dispatched", res
        s.commit()
        _dispatch_one(s, sc, fire, dispatch)
        if fire.status == "failed" and res["attempts"] >= RETRY_LIMIT:
            fire.result = {**fire.result, "retry_exhausted": True}
        s.commit()
        retried += 1
    return retried


def tick(
    s: Session,
    dispatch: Callable[[Schedule, ScheduleFire], dict | None],
    now: datetime | None = None,
    retry_after_s: float = RETRY_DELAY_S,
) -> int:
    """展开到期计划。每个触发点只投递一次（唯一键）；落后多个周期时只补最近一次，不连环补发。
    派发失败的可重试计划（audit）在退避后由后续 tick 重投，仍复用同一触发点，不重复投递。"""
    now = now or datetime.now(UTC)
    n = 0
    due = (
        select(Schedule)
        .where(Schedule.enabled, Schedule.next_at <= now, Schedule.interval_minutes > 0)
        .order_by(Schedule.next_at, Schedule.id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
        .limit(1)
    )
    while (sc := s.scalar(due)) is not None:
        step = timedelta(minutes=sc.interval_minutes)
        at = sc.next_at + ((now - sc.next_at) // step) * step
        sc.next_at = at + step
        try:
            with s.begin_nested():
                fire = ScheduleFire(schedule_id=sc.id, scheduled_at=at)
                s.add(fire)
                s.flush()
        except IntegrityError:
            s.commit()
            continue  # 同一触发点已被投递
        fire.result = {"attempts": 1}
        s.commit()
        _dispatch_one(s, sc, fire, dispatch)
        s.commit()
        n += 1
    n += _retry_failed(s, dispatch, now, retry_after_s)
    return n
