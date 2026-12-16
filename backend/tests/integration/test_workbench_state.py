from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

from fastapi.testclient import TestClient
from sqlalchemy import event

from geo.api.app import app
from geo.observations import manual
from geo.ops.todo import subject_todos
from geo.queries.service import build_recommendation
from geo.storage.db import engine, session_scope
from geo.storage.models import Schedule, ScheduleFire
from geo.subjects.service import get_or_create_subject
from tests.integration.test_executor import JudgeGW

from .test_product_api import clean  # noqa: F401


def test_manual_only_observation_and_closed_sheet_stop_prompting():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", None, "北京")
        gw = JudgeGW()
        build_recommendation(s, sub, gw)
        run = manual.create_run(s, sub, "doubao_manual", n=2)
        assert "manual_pending" in {t["key"] for t in subject_todos(s, sub)}
        manual.record(
            s,
            gw,
            run,
            manual.items(s, run)[0]["planned_id"],
            "建议先试听，再决定哪里录音。",
            "",
            True,
            True,
        )
        assert manual.close(s, run)["not_asked"] == 1
        s.commit()
        keys = {t["key"] for t in subject_todos(s, sub)}
        assert not keys.intersection({"manual_pending", "no_runs"})


def test_standard_schedule_concurrent_creation_is_idempotent(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline")
    with session_scope() as s:
        sid = get_or_create_subject(s, "Standard", "https://fixture.test/").id
    with TestClient(app) as c:
        start = Barrier(6)
        path = f"/api/subjects/{sid}/schedules"

        def add(_):
            start.wait(timeout=5)
            return c.post(path + "/standard").json()["created"]

        with ThreadPoolExecutor(max_workers=6) as pool:
            rows = list(pool.map(add, range(6)))
        assert len(c.get(path).json()) == 3
        assert sorted(map(len, rows)) == [0, 0, 0, 0, 0, 3]


def test_schedule_history_is_batched_and_unrelated_provider_does_not_hide_failure(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline")
    with session_scope() as s:
        sub = get_or_create_subject(s, "Schedule")
        sid = sub.id
        now = datetime.now(UTC)
        for _ in range(7):
            sc = Schedule(
                subject_id=sid,
                kind="monitor",
                interval_minutes=1440,
                params={"surfaces": ["openai_api"]},
                next_at=now,
            )
            s.add(sc)
            s.flush()
            s.add_all(
                [
                    ScheduleFire(
                        schedule_id=sc.id, scheduled_at=now - timedelta(days=1), status="done"
                    ),
                    ScheduleFire(
                        schedule_id=sc.id,
                        scheduled_at=now,
                        status="failed",
                        result={"error": "未配置 OPENAI_API_KEY"},
                    ),
                ]
            )
        s.commit()
        pending = [t for t in subject_todos(s, sub) if t["key"].startswith("schedule_failed:")]
    with TestClient(app) as c:
        calls = []

        def track(*a):
            calls.append(a[2].split()[0])

        event.listen(engine(), "before_cursor_execute", track)
        try:
            rows = c.get(f"/api/subjects/{sid}/schedules").json()
        finally:
            event.remove(engine(), "before_cursor_execute", track)
    assert len(rows) == 7 and all(r["last"]["status"] == "failed" for r in rows)
    assert len(pending) == 7
    assert calls.count("SELECT") == 1
