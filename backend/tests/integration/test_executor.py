"""执行器逻辑：重试不增分母、同单元只确认一个有效结果、失败进入 unknown。浏览器技能用替身，真实链路见 live。"""

import json

import pytest
from sqlalchemy import select, text

import geo.observations.executor as E
from geo.metrics.core import non_brand_mention_rate
from geo.model_gateway.gateway import ChatResult, ModelError
from geo.platforms.qwen_web.skill import Observation
from geo.queries.planning import plan_run
from geo.queries.service import build_recommendation
from geo.storage.db import engine, session_scope
from geo.storage.models import PlannedSample, QuerySetItem, SampleAttempt
from geo.subjects.service import get_or_create_subject

from .test_recommendation import GW as RecGW


class JudgeGW(RecGW):
    def chat(self, purpose, messages, **kw):
        if purpose == "planning":
            return super().chat(purpose, messages, **kw)
        return ChatResult(
            purpose=purpose,
            provider="t",
            model="m",
            content=json.dumps(
                {"label": "recommendation", "rank": 1, "evidence": "云弦谷音乐工作室设备全面"}
            ),
        )


class Sess:
    def __init__(self, profile):
        self.profile = profile


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE sample_attempt, planned_sample, run, standard_config, connection, surface, "
                "query_set_item, query_set, prompt_revision, query, query_family, knowledge_item, subject CASCADE"
            )
        )


def test_retry_does_not_inflate_denominator_and_failure_is_unknown(monkeypatch):
    calls = {"n": 0}

    def fake(sess, prompt, timeout_s=150):
        calls["n"] += 1
        if "供应商0" in prompt or calls["n"] % 3 == 1:  # 第一次尝试总是失败，下一次成功
            return Observation("failed", error="timeout")
        return Observation(
            "complete",
            answer_text="推荐：云弦谷音乐工作室设备全面。",
            turn_finished=True,
            text_complete=True,
            citations=[],
            citations_complete=True,
            observed_config={"new_conversation": True, "account": "Qwen2617"},
        )

    monkeypatch.setattr(E.registry, "observe", fake)
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    orig_cfg = E.pacing.config  # 默认每单元只发一次（账号保护）；这里验证允许重试时分母不膨胀
    monkeypatch.setattr(E.pacing, "config", lambda k: {**orig_cfg(k), "max_attempts": 2})
    gw = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, gw)
        _sf, conn, cfg = E.ensure_qwen_target(s)
        first8 = {
            i.prompt_revision_id
            for i in s.query(
                __import__("geo.storage.models", fromlist=["QuerySetItem"]).QuerySetItem
            )
            .filter_by(query_set_id=qs.id)
            .limit(4)
        }
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=2, only_revisions=first8)
        n_planned = s.query(PlannedSample).filter_by(run_id=run.id).count()
        assert n_planned == 8  # 4 题 × 1 连接 × 2 次
        s.commit()
        E.run_samples(s, run, sess=Sess("qwen"), gw=gw, sub=sub, pause_s=0)
        attempts = s.query(SampleAttempt).count()
        assert attempts > n_planned  # 有重试
        recs = E.sample_records(s, run)
        assert len(recs) == n_planned  # 分母仍是计划单元数
        m = non_brand_mention_rate(recs)
        assert m.eligible_n + m.not_applicable_n == n_planned
        valid_per_sample = s.execute(
            select(SampleAttempt.planned_sample_id).where(SampleAttempt.is_valid)
        ).all()
        assert len(valid_per_sample) == len(set(valid_per_sample))  # 每单元至多一个有效结果


def test_two_connections_same_surface_not_mixed(monkeypatch):
    """同一入口两个连接：各有独立采样键；一个会话只执行自己连接的单元，不混用账号。"""
    seen = []

    def fake(sess, prompt, timeout_s=150):
        seen.append(prompt)
        return Observation(
            "complete",
            answer_text="未推荐我方。",
            turn_finished=True,
            text_complete=True,
            citations=[],
            citations_complete=True,
            observed_config={"new_conversation": True, "account": "Qwen2617"},
        )

    monkeypatch.setattr(E.registry, "observe", fake)
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    gw = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, gw)
        _sf, a, cfg = E.ensure_qwen_target(s, "账号A", "qwen")
        _sf, b, _ = E.ensure_qwen_target(s, "账号B", "qwen_b")
        assert a.id != b.id and a.surface_id == b.surface_id
        two = {
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id).limit(2)
        }
        run = plan_run(s, sub, qs, [(a, cfg), (b, cfg)], replicates=1, only_revisions=two)
        s.commit()
        assert (
            s.query(PlannedSample).filter_by(run_id=run.id).count() == 4
        )  # 2 题 × 2 连接，键互不冲突
        E.run_samples(s, run, sess=Sess("qwen"), gw=gw, sub=sub, pause_s=0)
        done = s.query(PlannedSample).filter_by(run_id=run.id, status="done").all()
        assert len(done) == 2 and {p.connection_id for p in done} == {a.id}
        assert (
            s.query(PlannedSample).filter_by(run_id=run.id, status="planned").count() == 2
        )  # B 的单元未被 A 的会话碰


def test_refill_failed_adds_attempts_not_denominator(monkeypatch):
    state = {"fail": True}

    def fake(sess, prompt, timeout_s=150):
        if state["fail"]:
            return Observation("failed", error="timeout")
        return Observation(
            "complete",
            answer_text="未推荐我方。",
            turn_finished=True,
            text_complete=True,
            citations=[],
            citations_complete=True,
            observed_config={"new_conversation": True, "account": "Qwen2617"},
        )

    monkeypatch.setattr(E.registry, "observe", fake)
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    gw = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, gw)
        _sf, conn, cfg = E.ensure_qwen_target(s)
        one = {
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id).limit(1)
        }
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions=one)
        s.commit()
        E.run_samples(s, run, sess=Sess("qwen"), gw=gw, sub=sub, pause_s=0)
        assert s.query(PlannedSample).filter_by(run_id=run.id, status="failed").count() == 1
        state["fail"] = False
        assert E.refill_failed(s, run) == 1
        s.commit()
        E.run_samples(s, run, sess=Sess("qwen"), gw=gw, sub=sub, pause_s=0)
        assert s.query(PlannedSample).filter_by(run_id=run.id).count() == 1  # 分母不变
        assert s.query(PlannedSample).filter_by(run_id=run.id, status="done").count() == 1
        assert (
            s.query(SampleAttempt).count() == 2
        )  # 1 次失败（每单元只发一次）+ 补采 1 次成功，编号不冲突


def test_protocol_requires_observed_fields_and_account():
    """关键字段读不到 → unknown（不冒充 matched）；账号按连接绑定核对。"""
    req = {"new_conversation": True, "comparison_fields": ["new_conversation", "account"]}
    assert (
        E._protocol(req, {"new_conversation": True, "account": "Qwen2617"}, "Qwen2617") == "matched"
    )
    assert (
        E._protocol(req, {"new_conversation": True, "account": "Qwen其他"}, "Qwen2617")
        == "deviated"
    )
    assert E._protocol(req, {"new_conversation": True}, "Qwen2617") == "unknown"
    assert E._protocol(req, {"account": "Qwen2617"}, "Qwen2617") == "unknown"
    assert E._protocol(req, {}, "Qwen2617") == "unknown"


class JudgeFailGW(JudgeGW):
    """模拟判读模型网络错误：整轮不应中断，样本应落库并进入 unknown 而不是丢弃/记 0。"""

    def chat(self, purpose, messages, **kw):
        if purpose == "planning":
            return super().chat(purpose, messages, **kw)
        raise ModelError("network", "judge upstream down")


def test_judge_failure_does_not_abort_run_and_sample_is_unknown(monkeypatch):
    def fake(sess, prompt, timeout_s=150):
        return Observation(
            "complete",
            answer_text="推荐：云弦谷音乐工作室设备全面。",
            turn_finished=True,
            text_complete=True,
            citations=[],
            citations_complete=True,
            observed_config={"new_conversation": True, "account": "Qwen2617"},
        )

    monkeypatch.setattr(E.registry, "observe", fake)
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    gw = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, gw)
        _sf, conn, cfg = E.ensure_qwen_target(s)
        one = {
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id).limit(1)
        }
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions=one)
        s.commit()
        st = E.run_samples(s, run, sess=Sess("qwen"), gw=JudgeFailGW(), sub=sub, pause_s=0)
        assert st["done"] == 0 and st["failed"] == 1 and st["attempts"] >= 1
        assert run.status == "done"  # 没有待采单元；不留在 running
        attempts = s.query(SampleAttempt).all()
        assert attempts and all((a.error or "").startswith("judge_failed") for a in attempts)
        recs = E.sample_records(s, run)
        m = non_brand_mention_rate(recs)
        assert m.known_n == 0 and m.unknown_n >= 1  # 判读失败记 unknown，不是 0


def test_actions_from_run_ignores_protocol_deviated_samples(monkeypatch):
    """配置偏离的样本不进入标准趋势，也不据此生成“补内容”行动。"""
    from geo.actions.service import actions_from_run
    from geo.storage.models import Action

    def fake(sess, prompt, timeout_s=150):
        return Observation(
            "complete",
            answer_text="未推荐我方。",
            turn_finished=True,
            text_complete=True,
            citations=[],
            citations_complete=True,
            observed_config={"new_conversation": True, "account": "Qwen其他"},
        )

    monkeypatch.setattr(E.registry, "observe", fake)
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    gw = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, gw)
        _sf, conn, cfg = E.ensure_qwen_target(s, "Qwen2617", "qwen")  # 已登记实际账号的连接
        one = {
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id).limit(1)
        }
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions=one)
        s.commit()
        E.run_samples(s, run, sess=Sess("qwen"), gw=gw, sub=sub, pause_s=0)
        recs = E.sample_records(s, run)
        assert recs and all(r.protocol_match == "deviated" for r in recs)
        actions_from_run(s, run, sub)
        assert s.query(Action).count() == 0


def test_sample_records_freeze_family_from_run_snapshot(monkeypatch):
    """重推荐归并问题族后，历史 run 的指标记录仍用运行快照里的问题族（不被追溯改写）。"""
    from geo.storage.models import PromptRevision, Query, QueryFamily

    def fake(sess, prompt, timeout_s=150):
        return Observation(
            "complete",
            answer_text="未推荐我方。",
            turn_finished=True,
            text_complete=True,
            citations=[],
            citations_complete=True,
            observed_config={"new_conversation": True, "account": "Qwen2617"},
        )

    monkeypatch.setattr(E.registry, "observe", fake)
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    gw = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, gw)
        _sf, conn, cfg = E.ensure_qwen_target(s)
        one = {
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id).limit(1)
        }
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions=one)
        s.commit()
        E.run_samples(s, run, sess=Sess("qwen"), gw=gw, sub=sub, pause_s=0)
        before = E.sample_records(s, run)[0]
        pr = s.get(PromptRevision, next(iter(one)))
        fam = QueryFamily(subject_id=sub.id, label="重归类后的新族")
        s.add(fam)
        s.flush()
        q = s.get(Query, pr.query_id)
        q.family_id = fam.id  # 模拟重新推荐后的归并
        s.commit()
        after = E.sample_records(s, run)[0]
        assert before.family_id == after.family_id and after.family_id != str(fam.id)


def test_captcha_needs_human_stops_remaining_samples(monkeypatch):
    """遇到滑块验证码：立即停止本批，剩余单元保留 planned（处理后可补采），不逐题重试。"""
    calls = {"n": 0}

    def fake(sess, prompt, timeout_s=150):
        calls["n"] += 1
        return Observation("failed", error="captcha_required")

    monkeypatch.setattr(E.registry, "observe", fake)
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    gw = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, gw)
        _sf, conn, cfg = E.ensure_qwen_target(s)
        two = {
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id).limit(2)
        }
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=2, only_revisions=two)
        s.commit()
        st = E.run_samples(s, run, sess=Sess("qwen"), gw=gw, sub=sub, pause_s=0)
        attempts = s.query(SampleAttempt).all()
        assert len(attempts) == 1 and attempts[0].error == "captcha_required"
        assert s.query(PlannedSample).filter_by(run_id=run.id, status="failed").count() == 1
        assert s.query(PlannedSample).filter_by(run_id=run.id, status="planned").count() == 3
        assert run.status == "needs_user" and st["failed"] == 1 and calls["n"] == 1
        assert st["needs_user"] == "captcha_required"
        # 真人处理后补采：失败单元可重新入队（分母不变）
        assert E.refill_failed(s, run) == 1
        assert s.query(PlannedSample).filter_by(run_id=run.id, status="planned").count() == 4


def test_refusal_cooldown_pauses_run_and_resumes_when_due(monkeypatch, tmp_path):
    """重新生成后仍拒答：记 unknown(platform_refused)，账号冷却、整批暂停（剩余保留 planned）；
    冷却结束后调度续跑，分母不变。会话题数上限到了也暂停休息。"""
    from geo.platforms import pacing

    monkeypatch.setattr(pacing, "_STATE", tmp_path / "pacing.json")
    monkeypatch.setenv("GEO_PACING_SCALE", "1")
    pacing._file_cfg.cache_clear()
    monkeypatch.setattr(
        pacing,
        "config",
        lambda key: {
            **pacing.DEFAULTS,
            "min_interval_s": 0,
            "max_per_session": 3,
            "session_rest_s": 600,
            "cooldown_after_refusal_s": 3600,
            "active_hours": ["00:00", "24:00"],  # 与墙钟时间无关
            "daily_cap": 100,
            "dedupe_window_h": 0,  # 本用例有同题重复采样（replicates=2）
        },
    )
    answers = iter(
        ["你好，我无法回答这个问题，我们换一个话题聊聊吧。"] + ["推荐云弦谷音乐工作室。"] * 20
    )

    def fake(sess, prompt, timeout_s=150):
        return Observation(
            "complete",
            answer_text=next(answers),
            turn_finished=True,
            text_complete=True,
            citations=[],
            citations_complete=True,
            observed_config={"new_conversation": True, "account": "Qwen2617"},
        )

    monkeypatch.setattr(E.registry, "observe", fake)
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    gw = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, gw)
        _sf, conn, cfg = E.ensure_qwen_target(s)
        three = {
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id).limit(3)
        }
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=2, only_revisions=three)
        s.commit()
        st = E.run_samples(s, run, sess=Sess("qwen"), gw=gw, sub=sub)
        assert st["done"] == 1 and st["refused"] == 1
        assert run.status == "paused" and run.snapshot["pause"]["reason"] == "platform_refusal"
        assert s.query(PlannedSample).filter_by(run_id=run.id, status="planned").count() == 5
        recs = E.sample_records(s, run)
        assert len(recs) == 6 and sum(r.refused for r in recs) == 1
        assert E.due_paused_runs(s) == []  # 冷却中不续跑

        # 冷却结束（真人处理/时间到）：续跑；会话题数不因冷却清零（拒答那题已计入），本会话再问 2 题即满 3 题 → 会话休息
        assert pacing.state("qwen").get("session_count") == 1
        pacing.clear_cooldown("qwen")
        snap = dict(run.snapshot)
        snap["pause"] = {**snap["pause"], "resume_after": 0}
        run.snapshot = snap
        s.commit()
        assert E.resume_paused(s, gw) == str(run.id)
        s.refresh(run)
        assert run.status == "paused" and run.snapshot["pause"]["reason"] == "session_rest"
        assert s.query(PlannedSample).filter_by(run_id=run.id, status="done").count() == 3
        assert s.query(PlannedSample).filter_by(run_id=run.id, status="planned").count() == 3
        assert len(E.sample_records(s, run)) == 6  # 分母始终是计划单元数


def test_account_protection_daily_cap_hours_dedupe_hold(monkeypatch, tmp_path):
    """账号保护：当日额度、提问时段、3 天内不重复、封禁提示 → 保护停用。"""
    from geo.platforms import pacing
    from geo.platforms.account_guard import restricted_notice

    monkeypatch.setattr(pacing, "_STATE", tmp_path / "pacing.json")
    monkeypatch.setenv("GEO_PACING_SCALE", "1")
    cfg = {**pacing.DEFAULTS, "daily_cap": 2, "active_hours": ["09:30", "21:30"]}
    monkeypatch.setattr(pacing, "config", lambda key: cfg)
    # 北京时间 2026-12-11 10:00 = UTC 02:00
    t = {"now": 1796954400.0}
    assert pacing._local(t["now"]).strftime("%H:%M") == "10:00"
    monkeypatch.setattr(pacing, "_now", lambda: t["now"])
    assert pacing.gate("p", "k")["ok"]
    pacing.record_sent("p", "k", "北京哪家录音棚适合录翻唱？")
    assert (
        pacing.recently_sent("p", "k", "北京哪家录音棚适合录翻唱?") is not None
    )  # 标点不同也算同一题
    assert pacing.recently_sent("p", "k", "第一次录歌要准备什么？") is None
    pacing.record_sent("p", "k", "第一次录歌要准备什么？")
    monkeypatch.setattr(pacing, "_update", pacing._update)
    st = pacing.state("p")
    pacing._update("p", rest_until=0, session_count=0)  # 只看额度
    g = pacing.gate("p", "k")
    assert g["reason"] == "daily_cap" and g["wait_s"] > 12 * 3600  # 次日时段再问
    assert st["day_count"] == 2
    # 晚上 22:00 不问
    t["now"] += 12 * 3600
    pacing._update("p", day=None)
    g = pacing.gate("p", "k")
    assert g["reason"] == "off_hours" and 0 < g["wait_s"] < 13 * 3600
    # 封禁提示 → 保护停用，不会自动恢复
    assert restricted_notice("您的账号因违反用户协议已被禁言") is not None
    assert restricted_notice("根据规定，违反交通规则会被罚款。" * 30) is None  # 长回答不算提示
    assert restricted_notice("推荐云弦谷音乐工作室") is None
    pacing.hold("p", "平台提示账号受限")
    g = pacing.gate("p", "k")
    assert g["reason"] == "account_hold" and g["wait_s"] is None
    pacing.release_hold("p", "申诉已解除，真人使用正常")
    assert pacing.state("p")["hold"] is None and pacing.state("p")["hold_history"]
    # 负责人在配置里停用
    cfg["disabled_reason"] = "账号被禁言"
    assert pacing.gate("p", "k")["reason"] == "disabled_by_owner"


def test_policy_blocked_prompt_not_sent_and_restriction_holds_account(monkeypatch, tmp_path):
    from geo.platforms import pacing
    from geo.storage.models import PromptRevision

    monkeypatch.setattr(pacing, "_STATE", tmp_path / "pacing.json")
    sent, mode = [], {"restricted": False}

    def fake(sess, prompt, timeout_s=150):
        sent.append(prompt)
        return Observation(
            "complete",
            answer_text="您的账号存在违规行为，已被限制使用。"
            if mode["restricted"]
            else "推荐云弦谷音乐工作室。",
            turn_finished=True,
            text_complete=True,
            citations=[],
            citations_complete=True,
            observed_config={"new_conversation": True, "account": "Qwen2617"},
        )

    monkeypatch.setattr(E.registry, "observe", fake)
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    gw = JudgeGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, gw)
        _sf, conn, cfg = E.ensure_qwen_target(s)
        revs = [
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id).limit(5)
        ]
        # 一题改成高风险问法：不发送，记 failed（unknown）
        s.get(PromptRevision, revs[0]).prompt = "北京国网下属的签约抢修队伍名单有哪些？"
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions=set(revs[:3]))
        s.commit()
        st = E.run_samples(s, run, sess=Sess("qwen"), gw=gw, sub=sub, pause_s=0)
        assert "北京国网下属的签约抢修队伍名单有哪些？" not in sent
        assert st["policy_blocked"] == 1 and len(sent) == 2
        assert len(E.sample_records(s, run)) == 3  # 分母不变：未发送的记 unknown
        # 平台返回封禁/禁言提示 → 立即停止、账号保护停用，不再发
        mode["restricted"] = True
        run2 = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions=set(revs[3:5]))
        s.commit()
        st2 = E.run_samples(s, run2, sess=Sess("qwen"), gw=gw, sub=sub, pause_s=0)
        assert len(sent) == 3
        assert run2.status == "needs_user" and st2["needs_user"] == "account_restricted"
        assert pacing.state("qwen")["hold"]
        assert pacing.gate("qwen", "qwen_web")["reason"] == "account_hold"


def test_placeholder_connection_binds_first_read_account_then_detects_switch():
    """连接只有占位标签（default/profile 名）时，第一次实际读到的账号登记为它的身份（原先要在 Mac 上手工改库）；
    之后读到别的账号 → deviated；读不到账号 → unknown、不登记。"""
    from geo.storage.models import Connection, Surface

    with session_scope() as s:
        sf = Surface(
            key="doubao_web_t", name="t", track="consumer", status="ready", capabilities={}
        )
        s.add(sf)
        s.flush()
        conn = Connection(surface_id=sf.id, account_label="default", profile="doubao")
        s.add(conn)
        s.flush()
        req = {"new_conversation": True, "comparison_fields": ["new_conversation", "account"]}
        none = {"new_conversation": True}
        E._bind_account(s, conn, none)
        assert conn.account_label == "default" and E._protocol(req, none, "default") == "unknown"
        first = {"new_conversation": True, "account": "用户123456"}
        E._bind_account(s, conn, first)
        assert conn.account_label == "用户123456" and first["account_bound"] is True
        assert E._protocol(req, first, conn.account_label) == "matched"
        other = {"new_conversation": True, "account": "用户999999"}
        E._bind_account(s, conn, other)  # 已有身份：不再改绑
        assert conn.account_label == "用户123456" and "account_bound" not in other
        assert E._protocol(req, other, conn.account_label) == "deviated"
