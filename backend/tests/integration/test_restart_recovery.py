from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text

from geo.api.app import recover_on_startup
from geo.observations import executor as E
from geo.observations.executor import refill_failed
from geo.queries.planning import plan_run
from geo.queries.service import build_recommendation
from geo.storage.db import engine, session_scope
from geo.storage.models import PlannedSample, QuerySetItem, Run, Schedule, ScheduleFire
from geo.subjects.service import get_or_create_subject
from tests.integration.test_executor import JudgeGW


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE schedule_fire, schedule, sample_attempt, planned_sample, run, standard_config, connection, surface, "
                "query_set_item, query_set, prompt_revision, query, query_family, knowledge_item, subject, "
                "product_job CASCADE"
            )
        )


def test_restart_marks_interrupted_work_and_keeps_remaining_units_resumable():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, JudgeGW())
        _sf, conn, cfg = E.ensure_qwen_target(s)
        two = {
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id).limit(2)
        }
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions=two)
        run.status = "running"  # 进程中断时的状态
        ps = s.scalars(select(PlannedSample).where(PlannedSample.run_id == run.id)).all()
        ps[0].status = "done"
        sc = Schedule(
            subject_id=sub.id, kind="audit", interval_minutes=5, next_at=datetime.now(UTC)
        )
        s.add(sc)
        s.flush()
        s.add(
            ScheduleFire(schedule_id=sc.id, scheduled_at=datetime.now(UTC))
        )  # 投递后中断，停在 dispatched
        rid = run.id
        s.commit()
    assert recover_on_startup() == {
        "runs_marked_partial": 1,
        "fires_marked_failed": 1,
        "jobs_marked_interrupted": 0,
    }
    with session_scope() as s:
        run = s.get(Run, rid)
        assert run.status == "partial"
        done = s.query(PlannedSample).filter_by(run_id=rid, status="done").count()
        assert (
            done == 1
            and s.query(PlannedSample).filter_by(run_id=rid, status="planned").count() == 1
        )  # 已完成保留，剩余可继续
        assert refill_failed(s, run) == 0
        assert s.scalar(select(ScheduleFire.status)) == "failed"


def test_pick_control_uses_other_families_non_brand_deterministic():
    from geo.observations.retest import pick_control
    from geo.storage.models import PromptRevision, Query

    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, JudgeGW())
        _sf, conn, cfg = E.ensure_qwen_target(s)
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1)
        ids = [i["prompt_revision_id"] for i in run.snapshot["items"]]
        import uuid as _u

        panel = [_u.UUID(ids[0]), _u.UUID(ids[1])]
        ctl = pick_control(s, run, panel)
        assert (
            ctl == pick_control(s, run, panel) and 0 < len(ctl) <= 2 and not set(ctl) & set(panel)
        )

        def fam(pid):
            return s.get(Query, s.get(PromptRevision, pid).query_id)

        treated_fams = {fam(p).family_id for p in panel}
        assert all(
            fam(c).family_id not in treated_fams and fam(c).intent != "品牌核验" for c in ctl
        )


def test_second_api_cannot_recover_jobs_owned_by_live_server(monkeypatch):
    from fastapi.testclient import TestClient

    from geo.api.app import app
    from geo.jobs.product_jobs import start_job
    from geo.storage.models import ProductJob

    monkeypatch.setenv("GEO_START_WORKER", "0")
    key = "test-active"
    with TestClient(app):
        assert start_job(key)
        with pytest.raises(RuntimeError, match="already running"), TestClient(app):
            pytest.fail("started a second API")
        with session_scope() as s:
            assert s.get(ProductJob, key).status == "running"
        assert not start_job(key)
    with TestClient(app), session_scope() as s:
        assert s.get(ProductJob, key).status == "interrupted"


def test_api_owner_released_after_recovery_failure(monkeypatch):
    import importlib

    from fastapi.testclient import TestClient

    mod = importlib.import_module("geo.api.app")
    monkeypatch.setenv("GEO_START_WORKER", "0")

    def unavailable():
        raise RuntimeError("synthetic failure")

    with monkeypatch.context() as m:
        m.setattr(mod, "recover_on_startup", unavailable)
        with pytest.raises(RuntimeError, match="synthetic failure"), TestClient(mod.app):
            pytest.fail("startup ignored failed recovery")
    with TestClient(mod.app) as cl:
        assert cl.get("/api/subjects").status_code == 200
