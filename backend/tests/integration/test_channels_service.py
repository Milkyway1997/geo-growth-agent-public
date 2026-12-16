import pytest
from sqlalchemy import text

from geo.channels.service import (
    actions_from_channels,
    exposure,
    listing_check,
    overview,
    upsert_listing,
)
from geo.storage.db import engine, session_scope
from geo.storage.models import Action, KnowledgeItem
from geo.subjects.service import get_or_create_subject


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE sample_attempt, planned_sample, run, query_set_item, query_set, "
                "standard_config, connection, surface, prompt_revision, query, query_family, "
                "action, channel_listing, knowledge_item, subject CASCADE"
            )
        )


def _sub(s):
    sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
    s.add(
        KnowledgeItem(
            subject_id=sub.id,
            category="contact",
            title="联系",
            content="电话 010-0000-0001，地址：示例区样本路88号",
            source_type="website",
            source_ref="https://x",
            source_quote="电话 010-0000-0001",
        )
    )
    s.flush()
    return sub


def test_unregistered_important_channels_become_actions_unknown_not_absent():
    with session_scope() as s:
        sub = _sub(s)
        ov = overview(s, sub)
        assert all(c["status"] == "unknown" for c in ov["channels"])
        r = actions_from_channels(s, sub)
        assert r["created"] >= 3
        titles = [a.title for a in s.query(Action).all()]
        assert any("大众点评" in t for t in titles) and any("高德" in t for t in titles)
        assert actions_from_channels(s, sub)["created"] == 0  # 去重


def test_listing_mismatch_detected_and_consistent_ok():
    with session_scope() as s:
        sub = _sub(s)
        ok = upsert_listing(
            s,
            sub,
            "dianping",
            status="present",
            name="云弦谷音乐工作室",
            phone="010-0000-0001",
            address="北京示例区样本路88号",
        )
        assert listing_check(s, sub, ok) == {
            "name": "consistent",
            "phone": "consistent",
            "address": "consistent",
        }
        bad = upsert_listing(
            s,
            sub,
            "amap",
            status="present",
            name="云弦谷",
            phone="010-0000-0002",
            address="样本区示例路1号",
        )
        c = listing_check(s, sub, bad)
        assert c["phone"] == "mismatch" and c["address"] == "mismatch"
        actions_from_channels(s, sub)
        assert any("更正" in a.title and "高德" in a.title for a in s.query(Action).all())
        absent = upsert_listing(s, sub, "baidu_map", status="absent")
        assert absent.status == "absent"
        assert any(
            "建立" in a.title and "百度地图" in a.title
            for a in (actions_from_channels(s, sub) and s.query(Action).all())
        )


def test_exposure_counts_unknown_and_excludes_deviated():
    """引用不完整/协议偏离的有效回答记 unknown 并分原因，不进分母、不算未命中。"""
    from datetime import UTC, datetime

    from geo.observations.executor import ensure_qwen_target
    from geo.queries.planning import plan_run
    from geo.queries.service import build_recommendation
    from geo.storage.models import PlannedSample, QuerySetItem, SampleAttempt

    from .test_recommendation import GW as RecGW

    with session_scope() as s:
        sub = _sub(s)
        qs = build_recommendation(s, sub, RecGW())
        _sf, conn, cfg = ensure_qwen_target(s)
        one = {
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id).limit(1)
        }
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions=one)
        ps = s.query(PlannedSample).one()
        now = datetime.now(UTC)
        base = {
            "planned_sample_id": ps.id,
            "acquisition_status": "complete",
            "turn_finished": True,
            "text_complete": True,
            "is_valid": True,
            "requested_config": cfg.config,
            "observed_config": {},
            "started_at": now,
            "ended_at": now,
        }
        s.add(
            SampleAttempt(
                attempt_no=1,
                citations_complete=True,
                protocol_match="matched",
                citations=[{"kind": "displayed_citation", "domain": "dianping.com"}],
                **base,
            )
        )
        s.add(
            SampleAttempt(
                attempt_no=2,
                citations_complete=None,
                protocol_match="matched",
                citations=[],
                **base,
            )
        )
        s.add(
            SampleAttempt(
                attempt_no=3,
                citations_complete=True,
                protocol_match="deviated",
                citations=[],
                **base,
            )
        )
        s.commit()
        ex = exposure(s, run.id, sub)
    assert ex["answers_checked"] == 1 and ex["valid_attempts"] == 3
    assert ex["unknown_n"] == 2
    assert ex["unknown_reasons"] == {"citations_incomplete": 1, "protocol_deviated": 1}
    assert ex["metric_coverage"] == round(1 / 3, 3)
    dianping = next(c for c in ex["channels"] if c["channel"] == "dianping")
    assert dianping["answers"] == 1  # 只有 matched 且引用完整的那条计入


def test_listing_can_clear_stale_fields():
    """运营填错渠道信息后必须能清除（显式 null 生效），而不是永远显示旧值。"""
    with session_scope() as s:
        sub = _sub(s)
        upsert_listing(
            s,
            sub,
            "dianping",
            status="present",
            url="https://example.com/x",
            name="旧名",
            phone="010-1111",
        )
        cleared = upsert_listing(
            s, sub, "dianping", status="unknown", url=None, name=None, phone=None
        )
        assert cleared.status == "unknown"
        assert cleared.url is None and cleared.name is None and cleared.phone is None
