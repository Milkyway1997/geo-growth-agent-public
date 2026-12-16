"""对外月报：按平台分开、问题族配对对比上期、发布只写远端状态与回读、未知不算未提及。"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from geo.reports_monthly import build_monthly_report, visibility
from geo.storage.db import session_scope
from geo.storage.models import ContentItem, ContentVersion, PlannedSample, Publication, Run

from .test_closed_loop import _attempt, _world, clean  # noqa: F401


def test_monthly_report_pairs_families_against_previous_period():
    with session_scope() as s:
        sub, run, cfg = _world(s)  # 2 天前：全部未提及
        # 上期（40 天前）同一批问题：复制一份 run，全部未提及；本期把第一族改成提及
        old = Run(
            subject_id=sub.id,
            query_set_id=run.query_set_id,
            purpose=run.purpose,
            replicates=1,
            snapshot=run.snapshot,
            status="done",
            data_origin="live",
            created_at=datetime.now(UTC) - timedelta(days=40),
        )
        s.add(old)
        s.flush()
        for ps in s.scalars(select(PlannedSample).where(PlannedSample.run_id == run.id)).all():
            ps2 = PlannedSample(
                run_id=old.id,
                prompt_revision_id=ps.prompt_revision_id,
                surface_id=ps.surface_id,
                connection_id=ps.connection_id,
                standard_config_id=ps.standard_config_id,
                replicate_index=ps.replicate_index,
                panel=ps.panel,
                status="done",
            )
            s.add(ps2)
            s.flush()
            s.add(_attempt(ps2, cfg, False))
        s.flush()
        rows = visibility(s, sub, datetime.now(UTC) - timedelta(days=30), datetime.now(UTC))
        assert len(rows) == 1 and rows[0]["surface"] == "qwen_web"
        r = rows[0]
        assert r["paired"] == r["family_mention"][1] == r["prev_family_mention"][1] > 0
        assert r["improved"] == r["worsened"] == 0
        it = ContentItem(subject_id=sub.id, action_id=None, status="published")
        s.add(it)
        s.flush()
        s.add(ContentVersion(item_id=it.id, version=1, title="录音棚怎么选", body_html="<p>x</p>"))
        s.add(
            Publication(
                item_id=it.id,
                target_key="douyin",
                slug="m1",
                remote_state="published",
                verification="passed",
                remote_url="https://www.douyin.com/note/9",
            )
        )
        # 待核对/回读未通过不算“本期发布”，单独说明（P2-4）
        it2 = ContentItem(subject_id=sub.id, action_id=None, status="ready")
        s.add(it2)
        s.flush()
        s.add(ContentVersion(item_id=it2.id, version=1, title="另一篇", body_html="<p>y</p>"))
        s.add(
            Publication(
                item_id=it2.id,
                target_key="douyin",
                slug="m2",
                remote_state="pending",
                verification="pending",
                remote_url="https://www.douyin.com/note/10",
            )
        )
        s.flush()
        md = build_monthly_report(s, sub)
        assert "千问" in md and "本期发布 1 篇，回读核对通过 1 篇" in md
        assert "另有 1 篇登记待核对/回读未通过" in md and "本期发布 2 篇" not in md
        assert "改善 0、变差 0" in md
        assert "已发布/回读通过”只表示" in md and "不证明因果" in md
        assert "https://www.douyin.com/note/9" in md


def test_monthly_report_api_rejects_out_of_range_days():
    """月报 days 不再静默夹取：0/1/9999 返回 422；7/30/92 正常。"""
    from fastapi.testclient import TestClient

    from geo.api.app import app

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        sid = str(sub.id)
    c = TestClient(app)
    for bad in (0, 1, -1, 93, 9999):
        r = c.get(f"/api/subjects/{sid}/report/monthly.md?days={bad}")
        assert r.status_code == 422, (bad, r.status_code, r.text[:120])
    for ok in (7, 30, 92):
        r = c.get(f"/api/subjects/{sid}/report/monthly.md?days={ok}")
        assert r.status_code == 200 and "统计期" in r.text
