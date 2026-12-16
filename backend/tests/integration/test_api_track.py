"""API 联网回答轨道：官方 API 回答 → 正文引用、轨道标记、未搜索时引用记未知、全局预算记账；不走浏览器。
供应商响应使用合成的 httpx.MockTransport 替身。"""

import json

import httpx
import pytest
from sqlalchemy import func, select, text

import geo.observations.executor as E
from geo.platforms import api_answer, pacing
from geo.platforms import registry as R
from geo.queries.planning import plan_run
from geo.queries.service import build_recommendation
from geo.storage.db import engine, session_scope
from geo.storage.models import (
    ModelUsage,
    PlannedSample,
    QuerySetItem,
    SampleAttempt,
    Subject,
    Surface,
)
from geo.subjects.service import get_or_create_subject

from .test_executor import JudgeGW

ANSWER = "丰台区可以考虑云弦谷音乐工作室，适合第一次进棚的人。也可以看看行人Studio。"


def _resp(search: int, annotations: list[dict], content: str = ANSWER, finish: str = "stop"):
    return {
        "model": "deepseek-flash",
        "choices": [
            {
                "finish_reason": finish,
                "message": {"role": "assistant", "content": content, "annotations": annotations},
            }
        ],
        "usage": {
            "prompt_tokens": 12000,
            "completion_tokens": 900,
            "total_tokens": 12900,
            "server_tool_use": {"tool_search": search, "tool_fetch": 0},
        },
    }


def _ann(url, title, a, b):
    return {
        "type": "url_citation",
        "url_citation": {"url": url, "title": title, "start_index": a, "end_index": b},
    }


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE sample_attempt, planned_sample, run, standard_config, connection, surface, "
                "query_set_item, query_set, prompt_revision, query, query_family, knowledge_item, subject, "
                "model_usage CASCADE"
            )
        )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(pacing, "_STATE", tmp_path / "pacing.json")
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)


def _gw(responses: list[dict], seen: list[dict]):
    from geo.model_gateway.gateway import ModelGateway

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        return httpx.Response(200, json=responses.pop(0))

    return ModelGateway(transport=httpx.MockTransport(handler))


def test_citations_dedupe_and_no_search_is_unknown():
    seen: list[dict] = []
    spec = R.spec_for_key("deepseek_api")
    url = "https://www.xiaohongshu.com/discovery/item/692f"
    gw = _gw(
        [
            _resp(
                3, [_ann(url + "#1", "录音棚笔记", 0, 20), _ann(url + "#2", "录音棚笔记", 21, 40)]
            ),
            _resp(0, []),
        ],
        seen,
    )
    ob = api_answer.observe("北京丰台有哪些录音棚？", "deepseek_api", spec, gw)
    assert seen[0]["tools"] == [{"type": "deepseek_web_search"}]
    assert seen[0]["messages"] == [{"role": "user", "content": "北京丰台有哪些录音棚？"}]
    assert ob.acquisition_status == "complete" and ob.citations_complete is True
    assert [c["url"] for c in ob.citations] == [url] and ob.citations[0]["spans"] == 2
    assert ob.citations[0]["kind"] == "displayed_citation" and ob.citations[0]["domain"] == (
        "www.xiaohongshu.com"
    )
    assert ob.observed_config["network_search"] == "used"
    nos = api_answer.observe("北京丰台有哪些录音棚？", "deepseek_api", spec, gw)
    # 没触发搜索：回答照常判读，但引用指标是未知（不是“没被引用”）
    assert nos.acquisition_status == "complete" and nos.citations_complete is None
    assert nos.observed_config["network_search"] == "not_used"


def test_api_track_run_end_to_end_separate_track_and_budget(monkeypatch):
    seen: list[dict] = []
    url = "https://www.xiaohongshu.com/discovery/item/6a31"
    resps = [_resp(2, [_ann(url, "社恐也敢录歌", 0, 30)]) for _ in range(2)]
    gw_api = _gw(resps, seen)
    monkeypatch.setattr(api_answer, "_gateway", lambda: gw_api)
    judge = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, judge)
        sf, conn, cfg = E.ensure_target(s, "deepseek_api")
        assert sf.track == "api_answer" and conn.profile == "api_deepseek"
        assert cfg.config["track"] == "api_answer" and cfg.config["network_search"] == "tool_auto"
        two = {
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id).limit(2)
        }
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions=two)
        s.commit()
        st = E.run_all_surfaces(s, run, judge, sub)
        s.commit()
        assert st["done"] == 2 and run.status == "done"
        ats = s.scalars(
            select(SampleAttempt).join(PlannedSample).where(PlannedSample.run_id == run.id)
        ).all()
        assert len(ats) == 2 and all(a.is_valid and a.protocol_match == "matched" for a in ats)
        assert all(a.citations[0]["url"] == url for a in ats)
        assert s.scalar(select(Surface.track).where(Surface.key == "deepseek_api")) == "api_answer"
        # 被测回答也走全局预算记账（不能绕过日额度）
        n = s.scalar(
            select(func.count())
            .select_from(ModelUsage)
            .where(ModelUsage.purpose == "answer_api_deepseek")
        )
        assert n == 2
    assert R.is_api_profile("api_deepseek") and not R.is_api_profile("qwen")


def test_api_surface_not_ready_without_key(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(R.SurfaceNotReady, match="DEEPSEEK_API_KEY"):
        R.assert_ready("deepseek_api")


def test_rotation_prefers_least_recently_sampled_and_schedule_checks(monkeypatch):
    from fastapi.testclient import TestClient

    from geo.api.app import app
    from geo.observations.service import start_run

    seen: list[dict] = []
    gw_api = _gw([_resp(1, []) for _ in range(4)], seen)
    monkeypatch.setattr(api_answer, "_gateway", lambda: gw_api)
    judge = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        build_recommendation(s, sub, judge)
        r1 = start_run(s, sub, 2, 1, "scheduled", ["deepseek_api"], rotate=True)
        s.commit()
        E.run_all_surfaces(s, r1, judge, sub)
        s.commit()
        first = {p.prompt_revision_id for p in s.query(PlannedSample).filter_by(run_id=r1.id)}
        r2 = start_run(s, sub, 2, 1, "scheduled", ["deepseek_api"], rotate=True)
        s.commit()
        second = {p.prompt_revision_id for p in s.query(PlannedSample).filter_by(run_id=r2.id)}
        assert first and second and not (first & second)  # 轮转：第二天问别的题
        sid = sub.id
    with TestClient(app) as cl:
        ok = cl.post(
            f"/api/subjects/{sid}/schedules",
            json={
                "kind": "monitor",
                "interval_minutes": 1440,
                "surfaces": ["deepseek_api"],
                "rotate": True,
                "n_queries": 8,
                "replicates": 1,
            },
        )
        assert ok.status_code == 200
        bad = cl.post(
            f"/api/subjects/{sid}/schedules",
            json={"kind": "monitor", "interval_minutes": 60, "surfaces": ["qwen_web"]},
        )
        assert bad.status_code == 422  # 网页端周期监测至少每天一次（账号保护）
        man = cl.post(
            f"/api/subjects/{sid}/schedules",
            json={"kind": "monitor", "interval_minutes": 1440, "surfaces": ["doubao_manual"]},
        )
        assert man.status_code == 422


@pytest.mark.parametrize("key", ["deepseek_api", "openai_api"])
def test_retest_runs_on_baseline_surfaces_api_first(monkeypatch, key):
    monkeypatch.setenv("OPENAI_API_KEY", "stub")
    monkeypatch.setenv("OPENAI_MODEL", "chat-one")
    from geo.observations.retest import run_surface_keys, start_retest_run
    from geo.observations.service import start_run
    from geo.storage.models import Action, Retest

    judge = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        build_recommendation(s, sub, judge)
        base = start_run(s, sub, 2, 1, "scheduled", [key])
        s.commit()
        revs = [str(p.prompt_revision_id) for p in s.query(PlannedSample).filter_by(run_id=base.id)]
        act = Action(
            subject_id=sub.id,
            fingerprint="api-retest",
            kind="publish_content",
            target="x",
            cluster="topic:x",
            title="t",
            observation="o",
            judgment="j",
            judgment_status="hypothesis",
            steps=[],
            done_criteria="d",
            evidence=[],
            factors={},
            score=1,
        )
        s.add(act)
        s.flush()
        rt = Retest(
            subject_id=sub.id,
            action_id=act.id,
            baseline_run_id=base.id,
            prompt_revision_ids=revs[:1],
            control_revision_ids=revs[1:],
            kind="d7",
        )
        s.add(rt)
        s.flush()
        run = start_retest_run(s, rt)
        assert run_surface_keys(s, run) == [key]  # 基线是 API 轨道 → 复测也在 API 轨道
        if key == "openai_api":
            monkeypatch.setenv("OPENAI_MODEL", "chat-two")
            with pytest.raises(R.SurfaceNotReady, match="api_config_changed"):
                start_retest_run(s, rt)


def test_retest_never_falls_back_to_consumer_when_api_baseline_unavailable(monkeypatch):
    """API 基线到期时 Key 缺失：保持待复测并报错，不能悄悄退回 qwen_web（否则共同平台为空/口径错乱）。"""
    from geo.observations.retest import start_retest_run
    from geo.observations.service import start_run
    from geo.storage.models import Action, Retest, Run

    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        build_recommendation(s, sub, JudgeGW())
        base = start_run(s, sub, 2, 1, "scheduled", ["deepseek_api"])
        s.commit()
        revs = [str(p.prompt_revision_id) for p in s.query(PlannedSample).filter_by(run_id=base.id)]
        act = Action(
            subject_id=sub.id,
            fingerprint="api-retest-missing",
            kind="publish_content",
            target="x",
            cluster="topic:x",
            title="t",
            observation="o",
            judgment="j",
            judgment_status="hypothesis",
            steps=[],
            done_criteria="d",
            evidence=[],
            factors={},
            score=1,
        )
        s.add(act)
        s.flush()
        rt = Retest(
            subject_id=sub.id,
            action_id=act.id,
            baseline_run_id=base.id,
            prompt_revision_ids=revs[:1],
            control_revision_ids=revs[1:],
            kind="d7",
        )
        s.add(rt)
        s.flush()
        rid = rt.id
        n_runs = s.query(Run).count()
        s.commit()
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with session_scope() as s:
        rt = s.get(Retest, rid)
        with pytest.raises(R.SurfaceNotReady, match="api_baseline_unavailable"):
            start_retest_run(s, rt)
        assert rt.run_id is None  # 没有偷跑消费端复测
        assert s.query(Run).count() == n_runs
        # “需要人做的事”里能看到：到期超过 1 天、原因是 API Key 不可用（以前只在日志里）
        from datetime import UTC, datetime, timedelta

        from geo.ops.todo import todos

        rt.due_at = datetime.now(UTC) - timedelta(days=2)
        s.flush()
        late = {t["key"]: t for t in todos(s, s.get(Subject, rt.subject_id))["items"]}[
            "retest_late"
        ]
        assert late["level"] == "blocker" and "API Key" in late["why"]


def test_baseline_cites_only_counts_displayed_citations():
    """只有正文展示引用才算“基线已引用本次发布”；搜索候选/API search_source 不算。"""
    from geo.observations.retest import baseline_cites
    from geo.storage.models import SampleAttempt

    from .test_closed_loop import _world

    with session_scope() as s:
        _sub, run, _cfg = _world(s)
        at = s.scalars(select(SampleAttempt)).first()
        url = "https://www.douyin.com/note/9"
        at.citations = [{"kind": "search_source", "url": url + "/"}]
        at.citations_complete = True
        s.flush()
        assert baseline_cites(s, run, url) is False
        at.citations = [{"kind": "displayed_citation", "url": url + "/"}]
        s.flush()
        assert baseline_cites(s, run, url) is True


def _retest_for(s, sub, base, fingerprint="api-extra"):
    from geo.storage.models import Action, Retest

    revs = [str(p.prompt_revision_id) for p in s.query(PlannedSample).filter_by(run_id=base.id)]
    act = Action(
        subject_id=sub.id,
        fingerprint=fingerprint,
        kind="publish_content",
        target="x",
        cluster="topic:x",
        title="t",
        observation="o",
        judgment="j",
        judgment_status="hypothesis",
        steps=[],
        done_criteria="d",
        evidence=[],
        factors={},
        score=1,
    )
    s.add(act)
    s.flush()
    rt = Retest(
        subject_id=sub.id,
        action_id=act.id,
        baseline_run_id=base.id,
        prompt_revision_ids=revs[:1],
        control_revision_ids=revs[1:2],
        kind="d7",
    )
    s.add(rt)
    s.flush()
    return rt


def test_retest_mixed_baseline_waits_when_api_missing(monkeypatch):
    from geo.observations.retest import start_retest_run
    from geo.observations.service import start_run
    from geo.storage.models import Retest

    from .test_closed_loop import _world

    with session_scope() as s:
        sub, _run, _cfg = _world(s)  # 建好 qwen 目标
        base = start_run(s, sub, 2, 1, "scheduled", ["deepseek_api", "qwen_web"])
        s.commit()
        rt = _retest_for(s, sub, base, "mixed")
        rid = rt.id
        s.commit()
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with session_scope() as s:
        rt = s.get(Retest, rid)
        with pytest.raises(R.SurfaceNotReady, match="api_baseline_unavailable"):
            start_retest_run(s, rt)
        assert rt.run_id is None


def test_retest_uses_baseline_query_set_when_newer_questions_exist():
    from geo.observations.retest import start_retest_run
    from geo.observations.service import start_run
    from geo.storage.models import QuerySet

    from .test_closed_loop import _world

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        base = start_run(s, sub, 2, 1, "scheduled", ["deepseek_api"])
        s.commit()
        # 之后问题集重建：最新 QuerySet 不含旧 revision（旧代码会把复测过滤成 0 单元）
        s.add(QuerySet(subject_id=sub.id, version=999, note="newer after rebuild"))
        s.flush()
        rt = _retest_for(s, sub, base, "old-revision")
        run = start_retest_run(s, rt)
        assert run.query_set_id == base.query_set_id
        assert s.query(PlannedSample).filter_by(run_id=run.id).count() >= 1


def test_report_keeps_consumer_and_api_denominators_separate(monkeypatch):
    from geo.observations.service import start_run
    from geo.reports import build_report

    monkeypatch.setenv("OPENAI_API_KEY", "stub")
    monkeypatch.setenv("OPENAI_MODEL", "chat-example")
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        build_recommendation(s, sub, JudgeGW())
        start_run(s, sub, 2, 1, "scheduled", ["deepseek_api", "openai_api"])
        s.flush()
        report = build_report(s, sub)
        assert "千问网页版" not in report
        assert report.count("### OpenAI API · 无联网 (openai_api)") == 1
        assert report.count("### DeepSeek API 联网 (deepseek_api)") == 1
        assert report.count("官网被引用：暂无可核对样本") == 2


def test_adapter_drift_stops_before_remote_call(monkeypatch):
    from geo.observations.service import start_run

    with session_scope() as s:
        sub = get_or_create_subject(s, "Demo")
        build_recommendation(s, sub, JudgeGW())
        run = start_run(s, sub, 1, 1, surfaces=["deepseek_api"])
        s.commit()
        seen = []
        monkeypatch.setattr(api_answer, "_gateway", lambda: _gw([_resp(0, [])], seen))
        monkeypatch.setattr(api_answer, "adapter_version", lambda spec: "changed")
        stats = E.run_all_surfaces(s, run, JudgeGW(), sub)
        assert seen == [] and stats["attempts"] == 0
        assert stats["needs_user"] == "adapter_changed" and run.status == "needs_user"
        assert not s.scalar(select(SampleAttempt))


@pytest.mark.parametrize(
    "observed,status", [("new", "deviated"), (None, "unknown"), ("same", "matched")]
)
def test_api_protocol_requires_adapter_even_for_old_comparison_fields(observed, status):
    requested = {
        "track": "api_answer",
        "adapter": "same",
        "comparison_fields": ["new_conversation"],
        "new_conversation": True,
    }
    assert E._protocol(requested, {"new_conversation": True, "adapter": observed}) == status


def test_no_empty_paid_run_when_all_revisions_blocked():
    from geo.observations.service import NoRecommendation, start_run
    from geo.storage.models import PromptRevision, Run

    with session_scope() as s:
        sub = get_or_create_subject(s, "Demo")
        build_recommendation(s, sub, JudgeGW())
        for rev in s.scalars(select(PromptRevision)):
            rev.prompt = "名录"
        with pytest.raises(NoRecommendation):
            start_run(s, sub, 1, 1, surfaces=["deepseek_api"])
        assert not s.scalar(select(Run))
