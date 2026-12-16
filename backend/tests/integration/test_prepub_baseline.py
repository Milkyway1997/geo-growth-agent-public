"""发布前基线：内容可发布时先在 API 轨道采基线，发布后复测用它配对，d7 可进入效果记忆；
基线的 API 配置已变时复测标 blocked（不每轮重试、不写效果记录）。"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from geo.learning.history import timeline
from geo.observations.retest import api_config_current, is_pre_publication, run_surface_keys
from geo.planning.loop import (
    _baseline,
    due_retests,
    ensure_prepub_baselines,
    prepub_baseline_state,
    process_due_retests,
)
from geo.planning.service import generate_plan
from geo.publish.manual import register_manual_publication
from geo.queries.planning import plan_run
from geo.storage.db import session_scope
from geo.storage.models import (
    Action,
    ChannelAccount,
    Connection,
    EffectRecord,
    PlannedSample,
    QuerySet,
    Retest,
    Run,
    SampleAttempt,
    StandardConfig,
)

from .test_closed_loop import _attempt, _ok_page, _ready_content, _world, clean  # noqa: F401


def _setup(s, monkeypatch):
    monkeypatch.setenv("GEO_RETEST_API_BASELINE", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    sub, _run, cfg = _world(s)
    s.add(
        ChannelAccount(
            subject_id=sub.id,
            channel_key="douyin",
            handle="副号",
            role="secondary",
            declaration_status="not_required",
        )
    )
    s.flush()
    cp = generate_plan(s, sub, week="2026-12-07")
    it0 = next(i for i in cp.items if i["channel"] == "douyin" and i["control_family_id"])
    act = s.get(Action, it0["action_id"])
    return sub, cfg, act


def _sampler(treated: set[str], cfg, mention_after=True):
    def sample(s2, r, gw, sub2):
        for ps in s2.scalars(select(PlannedSample).where(PlannedSample.run_id == r.id)):
            ps.status = "done"
            hit = mention_after and r.purpose == "retest" and str(ps.prompt_revision_id) in treated
            s2.add(_attempt(ps, cfg, hit))
        r.status = "done"
        s2.flush()

    return sample


def _backdate(s, run: Run, at: datetime) -> None:
    run.created_at = at - timedelta(hours=1)
    for a in s.scalars(
        select(SampleAttempt)
        .join(PlannedSample, PlannedSample.id == SampleAttempt.planned_sample_id)
        .where(PlannedSample.run_id == run.id)
    ):
        a.started_at = a.ended_at = at
    s.flush()


def test_ready_content_gets_pre_publication_baseline_and_d7_enters_learning(monkeypatch):
    with session_scope() as s:
        sub, cfg, act = _setup(s, monkeypatch)
        item = _ready_content(s, act)
        assert prepub_baseline_state(s, act) is None
        assert ensure_prepub_baselines(s) == 1
        assert ensure_prepub_baselines(s) == 0  # 已有（还在采）就不重复建
        pre = s.scalar(select(Run).where(Run.purpose == "retest_base"))
        assert is_pre_publication(pre) and pre.snapshot["action_id"] == str(act.id)
        assert pre.replicates == 3 and run_surface_keys(s, pre) == ["deepseek_api"]
        assert prepub_baseline_state(s, act) == "sampling"

        treated: set[str] = set()
        process_due_retests(s, gw=object(), limit=1, sample=_sampler(treated, cfg))
        s.refresh(pre)
        assert pre.status == "done" and prepub_baseline_state(s, act) == "ready"

        # 一周前采完基线、随后发布；今天是 d7。
        published = datetime.now(UTC) - timedelta(days=7)
        _backdate(s, pre, published - timedelta(hours=1))
        pub = register_manual_publication(
            s,
            item,
            "douyin",
            "https://www.douyin.com/note/7",
            None,
            None,
            False,
            fetchers=(_ok_page,),
            published_at=published,
        )
        assert pub.verification == "passed"
        rts = s.scalars(select(Retest).order_by(Retest.due_at)).all()
        assert {rt.baseline_run_id for rt in rts} == {pre.id}
        # 有发布前基线：不再补发布后 d0
        assert s.query(Run).filter(Run.purpose == "retest_base").count() == 1

        treated.update(str(x) for x in rts[0].prompt_revision_ids)
        process_due_retests(s, gw=object(), limit=5, sample=_sampler(treated, cfg))
        d7 = rts[0]
        s.refresh(d7)
        assert d7.kind == "d7" and d7.status == "done"
        assert "post_publication_reference" not in d7.comparison["learning_exclusions"]
        assert d7.comparison["learning_eligible"] is True, d7.comparison["learning_exclusions"]
        row = next(r for r in timeline(s, sub.id) if r["retest_id"] == str(d7.id))
        assert row["learning_eligible"] is True and row["baseline_phase"] == "pre_publication"

        # Old queued comparisons also pass the final admission checks.
        from geo.observations.retest import _learning_exclusions

        after = s.get(Run, d7.run_id)
        from geo.storage.models import PublishOperation

        click = PublishOperation(
            publication_id=pub.id,
            kind="agent",
            phase="committing",
            target_version=1,
            expected_outcome={"mode": "submit"},
        )
        s.add(click)
        s.flush()
        assert "unconfirmed_submit_time" in _learning_exclusions(s, d7, pre, after, d7.comparison)
        click.expected_outcome = {"mode": "draft"}
        s.flush()
        assert not _learning_exclusions(s, d7, pre, after, d7.comparison)
        snapshot = dict(pre.snapshot)
        for change, reason in [
            ({"action_id": "other"}, "prepub_action_mismatch"),
            ({"prepub_item": None}, "prepub_content_mismatch"),
            (
                {"prepub_item": {**snapshot["prepub_item"], "version": 999}},
                "prepub_content_mismatch",
            ),
        ]:
            pre.snapshot = {**snapshot, **change}
            assert reason in _learning_exclusions(s, d7, pre, after, d7.comparison)
        pre.snapshot = snapshot
        pre.created_at = published - timedelta(days=7, seconds=1)
        assert "stale_prepub_baseline" in _learning_exclusions(s, d7, pre, after, d7.comparison)


def test_changed_api_config_blocks_retest_once_and_old_api_runs_are_not_picked(monkeypatch):
    with session_scope() as s:
        sub, cfg, act = _setup(s, monkeypatch)
        item = _ready_content(s, act)
        monkeypatch.setenv("GEO_RETEST_API_BASELINE", "0")  # 不采发布前基线：走发布后 d0
        assert ensure_prepub_baselines(s) == 0
        monkeypatch.setenv("GEO_RETEST_API_BASELINE", "1")
        published = datetime.now(UTC) - timedelta(days=1)
        pub = register_manual_publication(
            s,
            item,
            "douyin",
            "https://www.douyin.com/note/8",
            None,
            None,
            False,
            fetchers=(_ok_page,),
            published_at=published,
        )
        rts = s.scalars(select(Retest).order_by(Retest.due_at)).all()
        d0 = s.get(Run, rts[0].baseline_run_id)
        assert d0.purpose == "retest_base" and d0.snapshot["phase"] == "post_publication"
        assert pub.verification == "passed"
        process_due_retests(s, gw=object(), limit=1, sample=_sampler(set(), cfg))
        s.refresh(d0)
        assert d0.status == "done" and api_config_current(s, d0) is True

        # 适配器升级：基线用的是旧配置（模拟 api-answer-0.1 采的数据）
        cur = s.get(
            StandardConfig,
            s.scalar(select(PlannedSample.standard_config_id).where(PlannedSample.run_id == d0.id)),
        )
        old = StandardConfig(
            surface_id=cur.surface_id,
            revision=0,
            config={**cur.config, "adapter": "api-answer-0.1:deepseek_web"},
        )
        s.add(old)
        s.flush()
        for ps in s.scalars(select(PlannedSample).where(PlannedSample.run_id == d0.id)):
            ps.standard_config_id = old.id
        s.flush()
        assert api_config_current(s, d0) is False

        d7 = rts[0]
        d7.due_at = datetime.now(UTC) - timedelta(minutes=1)
        s.flush()
        assert d7 in due_retests(s)
        process_due_retests(s, gw=object(), limit=5, sample=_sampler(set(), cfg))
        s.refresh(d7)
        assert d7.status == "blocked" and d7.run_id is None
        assert d7.comparison["blocked"] == "api_config_changed"
        assert d7.comparison["learning_eligible"] is False
        assert s.scalar(select(EffectRecord).where(EffectRecord.retest_id == d7.id)) is None
        assert d7 not in due_retests(s)  # 不再每轮重试
        row = next(r for r in timeline(s, sub.id) if r["retest_id"] == str(d7.id))
        assert row["status"] == "blocked" and row["blocked"] == "api_config_changed"
        assert row["baseline_phase"] == "post_publication"

        # 旧配置的常规 API run 不再被选作新发布的基线（否则复测必被拒）
        conn = s.get(
            Connection,
            s.scalar(select(PlannedSample.connection_id).where(PlannedSample.run_id == d0.id)),
        )
        api_run = plan_run(s, sub, s.get(QuerySet, d0.query_set_id), [(conn, old)], replicates=1)
        for ps in s.scalars(select(PlannedSample).where(PlannedSample.run_id == api_run.id)):
            ps.status = "done"
            s.add(_attempt(ps, old, False))
        api_run.status = "done"
        s.flush()
        fam = act.cluster.removeprefix("topic:")
        chosen, _panel = _baseline(s, sub.id, datetime.now(UTC), fam, act)
        assert chosen is not None and chosen.id != api_run.id


def test_todo_warns_when_retests_pending_but_auto_retest_is_off(monkeypatch):
    from geo.ops.todo import todos

    with session_scope() as s:
        sub, _cfg, act = _setup(s, monkeypatch)
        item = _ready_content(s, act)
        register_manual_publication(
            s,
            item,
            "douyin",
            "https://www.douyin.com/note/9",
            None,
            None,
            False,
            fetchers=(_ok_page,),
        )
        assert s.query(Retest).count() == 2
        monkeypatch.setenv("GEO_AUTO_RETEST", "0")
        keys = {x["key"] for x in todos(s, sub)["items"]}
        assert "auto_retest_off" in keys
        monkeypatch.setenv("GEO_AUTO_RETEST", "1")
        assert "auto_retest_off" not in {x["key"] for x in todos(s, sub)["items"]}


def test_deferred_prepub_does_not_block_and_other_actions_prepub_is_not_reused(monkeypatch):
    with session_scope() as s:
        sub, cfg, act = _setup(s, monkeypatch)
        _ready_content(s, act)
        assert ensure_prepub_baselines(s) == 1
        pre = s.scalar(select(Run).where(Run.purpose == "retest_base"))
        # 当日额度用尽：次日续采 → 不算“几分钟内采完”，Agent 发布不等它
        pre.snapshot = {
            **pre.snapshot,
            "retry_after": (datetime.now(UTC) + timedelta(hours=6)).isoformat(),
        }
        s.flush()
        assert prepub_baseline_state(s, act) == "deferred"
        # 采完后，别的行动不能拿它当基线（即便问题族重合）
        pre.snapshot = {k: v for k, v in pre.snapshot.items() if k != "retry_after"}
        process_due_retests(s, gw=object(), limit=1, sample=_sampler(set(), cfg))
        s.refresh(pre)
        assert pre.status == "done"
        other = s.scalars(
            select(Action).where(Action.kind == "publish_content", Action.id != act.id)
        ).first()
        fam = act.cluster.removeprefix("topic:")
        chosen, _ = _baseline(s, sub.id, datetime.now(UTC), fam, other)
        assert chosen is None or chosen.id != pre.id
        chosen, _ = _baseline(s, sub.id, datetime.now(UTC), fam, act)
        assert chosen.id == pre.id


def test_stale_api_run_still_seeds_a_current_prepub_baseline(monkeypatch):
    """对象只有旧配置的 API 数据时：仍以它为题目来源，按当前配置采发布前基线（不能因此不排复测）。"""
    with session_scope() as s:
        sub, cfg, act = _setup(s, monkeypatch)
        consumer = s.scalar(select(Run).where(Run.purpose != "retest_base"))
        _ready_content(s, act)
        assert ensure_prepub_baselines(s) == 1
        pre = s.scalar(select(Run).where(Run.purpose == "retest_base"))
        process_due_retests(s, gw=object(), limit=1, sample=_sampler(set(), cfg))
        s.refresh(pre)
        # 把这个基线变成“常规 API run、旧配置”，并去掉消费端 run，模拟只有 0.1 时代 API 数据的对象
        cur = s.get(
            StandardConfig,
            s.scalar(
                select(PlannedSample.standard_config_id).where(PlannedSample.run_id == pre.id)
            ),
        )
        old = StandardConfig(
            surface_id=cur.surface_id,
            revision=0,
            config={**cur.config, "adapter": "api-answer-0.1:answer_api_deepseek"},
        )
        s.add(old)
        s.flush()
        for ps in s.scalars(select(PlannedSample).where(PlannedSample.run_id == pre.id)):
            ps.standard_config_id = old.id
        pre.purpose, pre.snapshot = (
            "operations",
            {k: v for k, v in pre.snapshot.items() if k not in ("phase", "action_id")},
        )
        consumer.status = "failed"
        s.flush()
        fam = act.cluster.removeprefix("topic:")
        chosen, panel = _baseline(s, sub.id, datetime.now(UTC), fam, act)
        assert chosen.id == pre.id and panel  # 只剩它：作为题目来源
        assert ensure_prepub_baselines(s) == 1  # 按当前配置另采发布前基线
        fresh = s.scalar(
            select(Run).where(Run.purpose == "retest_base").order_by(Run.created_at.desc())
        )
        assert is_pre_publication(fresh) and api_config_current(s, fresh) is True


def test_no_prepub_baseline_without_a_secondary_account_on_that_channel(monkeypatch):
    with session_scope() as s:
        _sub, _cfg, act = _setup(s, monkeypatch)
        _ready_content(s, act)
        acc = s.scalar(select(ChannelAccount))
        acc.status = "paused"
        s.flush()
        assert ensure_prepub_baselines(s) == 0  # 这条发不出去、也不会被跟踪：不花采样
        acc.status = "login_required"
        s.flush()
        assert ensure_prepub_baselines(s) == 1  # 真人登录后仍会发


def test_judge_upgrade_between_baseline_and_retest_rejudges_stored_baseline_answers(monkeypatch):
    """基线用旧判读（judge-v1），复测用当前判读：对比前重判基线原文，两侧同版本才能配对。"""
    from geo.evaluation.judge import JUDGE_VERSION

    with session_scope() as s:
        _sub, cfg, act = _setup(s, monkeypatch)
        item = _ready_content(s, act)
        ensure_prepub_baselines(s)
        pre = s.scalar(select(Run).where(Run.purpose == "retest_base"))
        process_due_retests(s, gw=object(), limit=1, sample=_sampler(set(), cfg))
        old_attempts = s.scalars(
            select(SampleAttempt)
            .join(PlannedSample, PlannedSample.id == SampleAttempt.planned_sample_id)
            .where(PlannedSample.run_id == pre.id)
        ).all()
        saved = {}
        for a in old_attempts:  # 旧判读：把单独的域名也算作提及（v2 不算）
            a.answer_text = "可以看看 studio.example 上的介绍。"
            saved[a.id] = {
                "mention": True,
                "recommended": False,
                "judge_version": "judge-v1",
                "entities_version": "synthetic-v1",
                "note": "preserve",
            }
            a.judgment = dict(saved[a.id])
        published = datetime.now(UTC) - timedelta(days=7)
        _backdate(s, pre, published - timedelta(hours=1))
        register_manual_publication(
            s,
            item,
            "douyin",
            "https://www.douyin.com/note/10",
            None,
            None,
            False,
            fetchers=(_ok_page,),
            published_at=published,
        )
        d7 = s.scalars(select(Retest).order_by(Retest.due_at)).first()
        treated = {str(x) for x in d7.prompt_revision_ids}

        def current(s2, r, gw, sub2):
            for ps in s2.scalars(select(PlannedSample).where(PlannedSample.run_id == r.id)):
                ps.status = "done"
                at = _attempt(ps, cfg, str(ps.prompt_revision_id) in treated)
                if at.judgment["mention"]:
                    at.answer_text = sub2.name + "提供预约。"
                at.judgment = {**at.judgment, "judge_version": JUDGE_VERSION}
                s2.add(at)
            r.status = "done"
            s2.flush()

        process_due_retests(s, gw=object(), limit=5, sample=current)  # 原文没有名称：不调模型
        s.refresh(d7)
        assert d7.status == "done"
        assert d7.comparison["rejudged"]["rejudged"] == len(old_attempts)
        assert d7.comparison["rejudged"]["mention_changed"] == len(old_attempts)
        assert d7.comparison["rejudged"]["judge_version"] == JUDGE_VERSION
        assert d7.comparison["rejudged"]["model_calls"] == 0
        assert d7.comparison["rejudged"]["current_changed"] == 0
        assert d7.comparison["paired"]["improved"] > 0
        for a in old_attempts:
            s.refresh(a)
            assert a.judgment == saved[a.id]
        assert d7.comparison["paired"]["paired_known"] > 0
        assert d7.comparison["learning_eligible"] is True, d7.comparison["learning_exclusions"]

        from geo.observations.retest import compare

        prior = d7.comparison
        assert compare(s, d7)["paired"] == prior["paired"]
        assert d7.comparison["rejudged"] == prior["rejudged"]
        _sub.profile = {**_sub.profile, "aliases": ["可以看看"]}
        with pytest.raises(ValueError, match="paired_aliases_changed"):
            compare(s, d7)
        assert d7.comparison == prior


def test_unrelated_channel_does_not_queue_a_prepublication_panel(monkeypatch):
    from geo.api.product import _prepub_wait

    with session_scope() as s:
        _, _, act = _setup(s, monkeypatch)
        item = _ready_content(s, act)
        assert not _prepub_wait(s, item, "other")
        assert not s.scalar(select(Run.id).where(Run.purpose == "retest_base"))


def test_public_disclosure_requires_matching_work_and_can_be_rechecked(monkeypatch):
    from geo.publish.manual import recheck

    def labeled(url):
        page = _ok_page(url)
        return {**page, "text": page["text"] + "\n作者声明：作品含AI生成内容"}

    with session_scope() as s:
        _, _, act = _setup(s, monkeypatch)
        item = _ready_content(s, act)
        s.scalar(select(ChannelAccount)).declaration_status = "required"
        s.flush()
        pub = register_manual_publication(
            s,
            item,
            "douyin",
            "https://www.douyin.com/note/1",
            None,
            None,
            True,
            fetchers=(_ok_page,),
        )
        assert pub.verification == "passed"
        assert pub.declaration["platform_label_visible"] is False
        assert recheck(s, pub, fetchers=(labeled,)).declaration["platform_label_visible"] is True
