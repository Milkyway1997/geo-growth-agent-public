"""真人提问回收：题单（跳过高风险问法、每族先一题）→ 登记回答与来源 → 判读计入该平台；
非新对话不进指标；来源未确认完整时引用记未知；没问的题记 unknown；不会被自动采样执行。"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

import geo.observations.executor as E
from geo.api.app import app
from geo.observations import manual as M
from geo.queries.service import build_recommendation
from geo.storage.db import engine, session_scope
from geo.storage.models import PlannedSample, Run
from geo.subjects.service import get_or_create_subject

from .test_executor import JudgeGW


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE sample_attempt, planned_sample, run, standard_config, connection, surface, "
                "query_set_item, query_set, prompt_revision, query, query_family, knowledge_item, subject CASCADE"
            )
        )


def test_manual_run_flow_and_metrics(monkeypatch):
    gw = JudgeGW()
    monkeypatch.setattr(
        E,
        "_judge",
        lambda gw_, p, a, sub: {
            "mention": "云弦谷" in a,
            "label": "recommendation" if "云弦谷" in a else "none",
            "rank": 1 if "云弦谷" in a else None,
        },
    )
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        build_recommendation(s, sub, gw)
        run = M.create_run(s, sub, "doubao_manual", n=3)
        s.commit()
        its = M.items(s, run)
        assert len(its) == 3 and run.status == M.MANUAL_STATUS and run.purpose == "manual"
        a, b, c = (x["planned_id"] for x in its)
        at = M.record(
            s,
            gw,
            run,
            a,
            "推荐云弦谷音乐工作室，适合新手。",
            "https://www.xiaohongshu.com/x https://www.dianping.com/y",
            True,
            True,
        )
        assert at.is_valid and at.protocol_match == "matched" and len(at.citations) == 2
        assert at.citations_complete is True
        # 同一对话里接着问：不是新对话 → deviated（不进指标）
        at2 = M.record(s, gw, run, b, "可以看看其他几家录音棚。", "", False, False)
        assert at2.protocol_match == "deviated" and at2.citations_complete is None
        with pytest.raises(M.ManualError):
            M.record(s, gw, run, a, "重复登记同一题", "", True, True)
        # 自动采样不会执行真人题单
        st = E.run_all_surfaces(s, run, gw, sub)
        assert st["attempts"] == 0
        r = M.close(s, run)
        assert r == {"status": "partial", "not_asked": 1}
        s.commit()
        rid = run.id
        assert s.scalar(select(PlannedSample.status).where(PlannedSample.id == c)) == "planned"
    with TestClient(app) as cl:
        m = cl.get(f"/api/runs/{rid}/metrics").json()
    bs = m["by_surface"]
    assert list(bs) == ["doubao_manual"] and bs["doubao_manual"]["planned_count"] == 3
    men = bs["doubao_manual"]["metrics"][0]
    # 3 题：1 有效且新对话（提及）、1 非新对话（deviated 不计）、1 没问（unknown）
    assert men["positive_n"] == 1 and men["known_n"] == 1


def test_manual_api_and_automated_rejection():
    gw = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        build_recommendation(s, sub, gw)
        s.commit()
        sid = sub.id
    with TestClient(app) as cl:
        _manual_api(cl, sid)


def _manual_api(cl, sid):
    keys = [x["key"] for x in cl.get("/api/manual-surfaces").json()]
    assert "yuanbao_manual" in keys
    assert all(x["key"] not in keys for x in cl.get("/api/surfaces").json())
    r = cl.post(f"/api/subjects/{sid}/runs", json={"surfaces": ["yuanbao_manual"]})
    assert r.status_code == 422
    r = cl.post(f"/api/subjects/{sid}/manual-runs", json={"surface": "yuanbao_manual", "n": 2})
    assert r.status_code == 200 and len(r.json()["items"]) == 2
    rid = r.json()["run_id"]
    got = cl.get(f"/api/runs/{rid}/manual").json()
    assert got["surface"] == "元宝（真人提问）" and got["status"] == M.MANUAL_STATUS
    with session_scope() as s:
        assert s.get(Run, rid).purpose == "manual"


def test_calibration_api_vs_manual(monkeypatch):
    """双轨校准：同题 API 轨道 vs 真人回收的提及一致率与来源域名 Jaccard。"""
    import geo.platforms.api_answer as A
    from geo.evaluation.calibration import calibration
    from geo.platforms.qwen_web.skill import Observation

    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    monkeypatch.setattr(
        E,
        "_judge",
        lambda gw_, p, a, sub: {"mention": "云弦谷" in a, "label": "mention", "rank": None},
    )
    answers = iter(["推荐云弦谷音乐工作室。", "可以看看别家。", "可以看看别家。"])

    def fake_api(prompt, key, spec, gw=None):
        return Observation(
            "complete",
            answer_text=next(answers),
            turn_finished=True,
            text_complete=True,
            citations=[
                {
                    "domain": "www.xiaohongshu.com",
                    "url": "https://www.xiaohongshu.com/a",
                    "kind": "displayed_citation",
                }
            ],
            citations_complete=True,
            observed_config={"new_conversation": True, "adapter": A.adapter_version(spec)},
        )

    monkeypatch.setattr(A, "observe", fake_api)
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    gw = JudgeGW()

    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        build_recommendation(s, sub, gw)
        man = M.create_run(s, sub, "doubao_manual", n=3)
        s.commit()
        its = M.items(s, man)
        prs = {str(p.prompt_revision_id) for p in s.query(PlannedSample).filter_by(run_id=man.id)}
        from geo.queries.planning import plan_run
        from geo.storage.models import QuerySet

        qs = s.query(QuerySet).filter_by(subject_id=sub.id).one()
        _sf, conn, cfg = E.ensure_target(s, "deepseek_api")
        import uuid as U

        api_run = plan_run(
            s, sub, qs, [(conn, cfg)], replicates=1, only_revisions={U.UUID(x) for x in prs}
        )
        s.commit()
        E.run_all_surfaces(s, api_run, gw, sub)
        s.commit()
        # 真人：第 1 题提及、第 2 题未提及（与 API 顺序无关：按问题配对）
        order = [
            str(p.prompt_revision_id)
            for p in s.query(PlannedSample)
            .filter_by(run_id=api_run.id)
            .order_by(PlannedSample.replicate_index, PlannedSample.panel, PlannedSample.id)
        ]
        byp = {
            str(s.get(PlannedSample, U.UUID(x["planned_id"])).prompt_revision_id): x["planned_id"]
            for x in its
        }
        M.record(
            s,
            gw,
            man,
            byp[order[0]],
            "推荐云弦谷音乐工作室。",
            "https://www.xiaohongshu.com/b https://www.dianping.com/c",
            True,
            True,
        )
        M.record(
            s,
            gw,
            man,
            byp[order[1]],
            "可以去点评上搜搜。",
            "https://www.dianping.com/c",
            True,
            True,
        )
        s.commit()
        cal = calibration(s, sub)
        row = cal["pairs"][0]
        assert row["api"] == "deepseek_api" and row["other"] == "doubao_manual"
        assert row["n_prompts"] == 2 and row["mention_agree"] == 2 and row["both_mention"] == 1
        # 第 1 题 {xhs} vs {xhs, dianping} = 0.5；第 2 题 {xhs} vs {dianping} = 0
        assert row["domain_jaccard"] == 0.25 and row["small_sample"] is True


def test_manual_pick_prefers_questions_recently_asked_on_api_track(monkeypatch):
    """同等条件下，真人题单优先近 7 天 API 轨道问过的题（双轨校准需要同期同题）。"""
    import uuid as U

    import geo.platforms.api_answer as A
    from geo.platforms.qwen_web.skill import Observation
    from geo.queries.planning import plan_run
    from geo.storage.models import Query, QuerySet, QuerySetItem

    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    monkeypatch.setattr(
        A,
        "observe",
        lambda prompt, key, spec, gw=None: Observation(
            "complete",
            answer_text="可以看看别家。",
            turn_finished=True,
            text_complete=True,
            citations=[],
            citations_complete=True,
            observed_config={"new_conversation": True, "adapter": A.adapter_version(spec)},
        ),
    )
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    gw = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        build_recommendation(s, sub, gw)
        qs = s.query(QuerySet).filter_by(subject_id=sub.id).one()
        items = (
            s.query(QuerySetItem)
            .filter_by(query_set_id=qs.id, panel="fixed")
            .order_by(QuerySetItem.position)
            .all()
        )
        fam = {}
        for it in items:  # 每个问题族取排在最后的一题（按位置本来不会先被选中）
            from geo.storage.models import PromptRevision

            q = s.get(Query, s.get(PromptRevision, it.prompt_revision_id).query_id)
            fam[q.family_id] = it.prompt_revision_id
        chosen = list(fam.values())[-2:]
        _sf, conn, cfg = E.ensure_target(s, "deepseek_api")
        api_run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions=set(chosen))
        s.commit()
        E.run_all_surfaces(s, api_run, gw, sub)
        s.commit()
        man = M.create_run(s, sub, "doubao_manual", n=2)
        picked = {p.prompt_revision_id for p in s.query(PlannedSample).filter_by(run_id=man.id)}
        assert picked == {U.UUID(str(x)) for x in chosen}


def test_budget_block_keeps_manual_text_and_sources_for_retry(monkeypatch):
    from geo.model_gateway.usage import BudgetExceeded

    def block(*args):
        raise BudgetExceeded("no funds")

    with session_scope() as s:
        sub = get_or_create_subject(s, "Demo")
        build_recommendation(s, sub, JudgeGW())
        sheet = M.create_run(s, sub, "doubao_manual", n=1)
        pid = M.items(s, sheet)[0]["planned_id"]
        rid = sheet.id
    client = TestClient(app, raise_server_exceptions=False)
    route = f"/api/runs/{rid}/manual"
    monkeypatch.setattr(E, "_judge", block)
    payload = {
        "answer_text": "Demo 是一家测试店铺",
        "source_urls": "https://example.org/one",
        "sources_complete": True,
        "new_conversation": False,
    }
    response = client.post(f"{route}/{pid}", json=payload)
    assert response.status_code == 200 and response.json()["valid"] is False
    line = client.get(route).json()["items"][0]
    assert (
        line["error"] == "judge_failed:BudgetExceeded"
        and line["answer_text"] == payload["answer_text"]
    )
    assert (
        line["source_urls"] == [payload["source_urls"]]
        and line["sources_complete"]
        and not line["new_conversation"]
    )
    with session_scope() as s:
        assert E.sample_records(s, s.get(Run, rid))[0].mention is None
    monkeypatch.setattr(E, "_judge", lambda *args: {"mention": True, "label": "mention"})
    assert client.post(f"{route}/{pid}", json=payload).json()["valid"] is True
    assert client.get(route).json()["items"][0]["protocol_match"] == "deviated"
