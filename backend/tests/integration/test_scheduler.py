from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from geo.scheduler.service import tick
from geo.storage.db import engine, session_scope
from geo.storage.models import Schedule, ScheduleFire
from geo.subjects.service import get_or_create_subject


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(text("TRUNCATE schedule_fire, schedule, subject CASCADE"))


def test_due_schedule_fires_once_per_trigger_and_advances():
    now = datetime.now(UTC)
    with session_scope() as s:
        sub = get_or_create_subject(s, "对象")
        s.add(
            Schedule(
                subject_id=sub.id,
                kind="audit",
                interval_minutes=1,
                next_at=now - timedelta(seconds=5),
            )
        )
        s.commit()
        seen = []
        assert tick(s, lambda sc, f: seen.append(f.scheduled_at) or {"ok": 1}, now) == 1
        assert (
            tick(s, lambda sc, f: seen.append(f.scheduled_at), now) == 0
        )  # 同一时刻再 tick 不重复
        assert len(seen) == 1
        sc = s.scalar(select(Schedule))
        assert sc.next_at > now
        # 手工回拨 next_at 到同一触发点：唯一键阻止重复投递
        at = seen[0]
        sc.next_at = at
        s.commit()
        assert tick(s, lambda sc, f: seen.append(1), now) == 0 or len(seen) == 1
        assert s.query(ScheduleFire).count() == 1


def test_long_downtime_fires_only_latest_trigger():
    now = datetime.now(UTC)
    with session_scope() as s:
        sub = get_or_create_subject(s, "对象")
        s.add(
            Schedule(
                subject_id=sub.id,
                kind="audit",
                interval_minutes=10,
                next_at=now - timedelta(hours=5),
            )
        )
        s.commit()
        assert tick(s, lambda sc, f: {}, now) == 1
        assert s.query(ScheduleFire).count() == 1  # 不补发 30 次
        assert s.scalar(select(Schedule.next_at)) > now


def test_dispatch_failure_recorded_not_raised():
    now = datetime.now(UTC)
    with session_scope() as s:
        sub = get_or_create_subject(s, "对象")
        s.add(
            Schedule(
                subject_id=sub.id,
                kind="audit",
                interval_minutes=5,
                next_at=now - timedelta(seconds=1),
            )
        )
        s.commit()

        def boom(sc, f):
            raise RuntimeError("x")

        assert tick(s, boom, now) == 1
        fire = s.scalar(select(ScheduleFire))
        assert fire.status == "failed" and fire.result["attempts"] == 1
        assert "RuntimeError" in fire.result["error"]


def test_audit_dispatch_failure_is_retried_after_backoff_same_trigger():
    """可安全重复的 audit 计划：失败后按退避重投，复用同一触发点（不新增 ScheduleFire）。"""
    now = datetime.now(UTC)
    with session_scope() as s:
        sub = get_or_create_subject(s, "对象")
        s.add(Schedule(subject_id=sub.id, kind="audit", interval_minutes=5, next_at=now))
        s.commit()
        calls = []

        def flaky(sc, f):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("network down")
            return {"ok": True}

        assert tick(s, flaky, now, retry_after_s=0) == 2  # 首次失败 + 同 tick 内重投成功
        fire = s.scalar(select(ScheduleFire))
        assert fire.status == "done" and fire.result["attempts"] == 2 and fire.result["ok"] is True
        assert s.query(ScheduleFire).count() == 1  # 同一触发点，没有重复投递
        assert len(calls) == 2


def test_audit_retry_exhausted_after_limit():
    now = datetime.now(UTC)
    with session_scope() as s:
        sub = get_or_create_subject(s, "对象")
        s.add(Schedule(subject_id=sub.id, kind="audit", interval_minutes=5, next_at=now))
        s.commit()
        calls = []

        def boom(sc, f):
            calls.append(1)
            raise RuntimeError("still down")

        tick(s, boom, now, retry_after_s=0)  # 首次 + 一次重投，共 2 次尝试
        assert len(calls) == 2
        tick(s, boom, now, retry_after_s=0)  # 达到上限：只标记 retry_exhausted，不再派发
        fire = s.scalar(select(ScheduleFire))
        assert fire.status == "failed" and fire.result.get("retry_exhausted") is True
        assert len(calls) == 2


def test_monitor_failure_is_not_auto_retried():
    """monitor 有采样成本与重复风险：失败运行已落库，交给补采接口，不在调度层自动重投。"""
    now = datetime.now(UTC)
    with session_scope() as s:
        sub = get_or_create_subject(s, "对象")
        s.add(Schedule(subject_id=sub.id, kind="monitor", interval_minutes=5, next_at=now))
        s.commit()
        calls = []

        def boom(sc, f):
            calls.append(1)
            raise RuntimeError("platform down")

        tick(s, boom, now, retry_after_s=0)
        tick(s, boom, now, retry_after_s=0)
        fire = s.scalar(select(ScheduleFire))
        assert fire.status == "failed" and len(calls) == 1
