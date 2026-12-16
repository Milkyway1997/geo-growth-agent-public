from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from geo.jobs.queue import add_step, claim, enqueue
from geo.storage.db import engine, session_scope
from geo.storage.models import Task, TaskStatus, TaskStep


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(text("TRUNCATE operation_record, task_step, task_execution, task CASCADE"))


def test_concurrent_claim_never_duplicates():
    with session_scope() as s:
        for i in range(5):
            enqueue(s, f"g{i}")

    def worker(n):
        got = []
        while True:
            with session_scope() as s:
                r = claim(s, f"w{n}")
                if r is None:
                    return got
                got.append(r[0].id)

    with ThreadPoolExecutor(4) as ex:
        res = [x for g in ex.map(worker, range(4)) for x in g]
    assert len(res) == 5 and len(set(res)) == 5


def test_expired_lease_is_reclaimed_with_new_attempt_and_steps_survive():
    with session_scope() as s:
        t = enqueue(s, "g")
        tid = t.id
    with session_scope() as s:
        t, ex = claim(s, "w1")
        add_step(s, t, ex, "tool", "读页面", {"url": "x"})
        assert ex.attempt == 1
    # 另一 Worker 此时领不到（租约有效）
    with session_scope() as s:
        assert claim(s, "w2") is None
    # 模拟 Worker 崩溃：租约过期
    with session_scope() as s:
        s.get(Task, tid).lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    with session_scope() as s:
        t, ex = claim(s, "w2")
        assert t.id == tid and ex.attempt == 2 and t.lease_owner == "w2"
        steps = s.query(TaskStep).filter_by(task_id=tid).all()
        assert len(steps) == 1 and steps[0].summary == "读页面"


def test_paused_task_not_claimed():
    with session_scope() as s:
        t = enqueue(s, "g")
        t.status = TaskStatus.PAUSED
    with session_scope() as s:
        assert claim(s, "w") is None
