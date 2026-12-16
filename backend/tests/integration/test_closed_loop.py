"""闭环集成：真实采样记录 → 信源归因 → 周计划（含配对对照）→ 半自动发布登记与回读 → 自动复测 → 效果记忆。"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from geo.observations.executor import ensure_qwen_target
from geo.planning.attribution import attribution_report, family_stats
from geo.planning.loop import advance_retest, due_retests
from geo.planning.service import generate_plan, latest_plan
from geo.publish.manual import ManualPublishError, readback, recheck, register_manual_publication
from geo.queries.planning import plan_run
from geo.queries.service import build_recommendation
from geo.storage.db import engine, session_scope
from geo.storage.models import (
    Action,
    ChannelAccount,
    ContentItem,
    ContentPlan,
    ContentVersion,
    EffectRecord,
    PlannedSample,
    PromptRevision,
    Publication,
    Query,
    QueryFamily,
    QuerySet,
    QuerySetItem,
    Retest,
    Run,
    SampleAttempt,
)
from geo.subjects.service import get_or_create_subject
from tests.content_helpers import GATE_OK
from tests.media_helpers import give_media

from .test_recommendation import GW as RecGW


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE effect_record, retest, content_plan, publish_operation, publication, content_version, "
                "content_item, channel_account, action, sample_attempt, planned_sample, run, query_set_item, "
                "query_set, standard_config, connection, surface, prompt_revision, query, query_family, "
                "knowledge_item, subject CASCADE"
            )
        )


def _attempt(ps, cfg, mention, domains=(), complete=True, valid=True, citations_complete=True, n=1):
    now = datetime.now(UTC)
    return SampleAttempt(
        planned_sample_id=ps.id,
        attempt_no=n,
        acquisition_status="complete" if complete else "failed",
        turn_finished=complete,
        text_complete=complete,
        is_valid=valid,
        citations_complete=citations_complete,
        protocol_match="matched",
        requested_config=cfg.config,
        observed_config={},
        answer_text="回答",
        citations=[{"kind": "displayed_citation", "domain": d} for d in domains],
        judgment={"mention": mention, "recommended": False} if complete else None,
        started_at=now,
        ended_at=now,
    )


def _world(s, mention_fn=lambda i: False, domains_fn=lambda i: ("www.douyin.com",)):
    sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
    give_media(s, sub)
    qs = build_recommendation(s, sub, RecGW())
    _sf, conn, cfg = ensure_qwen_target(s)
    run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1)
    run.created_at = datetime.now(UTC) - timedelta(days=2)
    for i, ps in enumerate(
        s.scalars(select(PlannedSample).where(PlannedSample.run_id == run.id)).all()
    ):
        ps.status = "done"
        s.add(_attempt(ps, cfg, mention_fn(i), domains_fn(i)))
    run.status = "done"
    s.flush()
    return sub, run, cfg


def test_attribution_counts_only_judged_and_complete_citations():
    with session_scope() as s:
        sub, run, cfg = _world(s, domains_fn=lambda i: ("www.douyin.com", "baike.baidu.com"))
        ps = s.scalars(select(PlannedSample).where(PlannedSample.run_id == run.id)).first()
        # 同一单元再加一条失败尝试：不改变“有效结果”，失败不算未提及
        s.add(_attempt(ps, cfg, None, complete=False, valid=False, n=2))
        s.flush()
        fams = family_stats(s, sub)
        tot_known = sum(f.known_n for f in fams.values())
        assert tot_known == s.query(PlannedSample).count()
        rep = attribution_report(s, sub)
        assert rep["channels_overall"][0]["channel"] in ("douyin", "baike")
        assert all(f["p_mention"] < 0.5 for f in rep["families"])


def test_plan_creates_channel_actions_with_paired_controls_and_is_reproducible():
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        cp = generate_plan(s, sub, week="2026-12-07")
        assert cp.basis["account_missing"] is True  # 没登记副账号：建议计划
        # 渠道按平台来源覆盖最高的可发布渠道选（来源画像），不再固定默认渠道
        from geo.planning.service import publishable_channels

        pub = set(publishable_channels())
        top2 = [c for c in cp.basis["platform_coverage"] if c in pub][:2]
        assert {i["channel"] for i in cp.items} <= set(top2)
        treated = {i["family_id"] for i in cp.items}
        ctl = {c["family_id"] for c in cp.controls}
        assert treated and ctl and not treated & ctl
        acts = s.scalars(select(Action).where(Action.kind == "publish_content")).all()
        assert {str(a.id) for a in acts} >= {i["action_id"] for i in cp.items}
        assert all(a.cluster.startswith("topic:") for a in acts)
        items1 = [(i["family_id"], i["channel"]) for i in cp.items]
        cp2 = generate_plan(s, sub, week="2026-12-07")
        assert [(i["family_id"], i["channel"]) for i in cp2.items] == items1
        assert s.get(ContentPlan, cp.id).status == "superseded"
        assert latest_plan(s, sub.id).id == cp2.id


def _ready_content(s, action):
    it = ContentItem(
        subject_id=action.subject_id,
        action_id=action.id,
        kind="faq",
        brief={},
        current_version=1,
        status="ready",
    )
    s.add(it)
    s.flush()
    s.add(
        ContentVersion(
            item_id=it.id,
            version=1,
            title="选录音棚先看这三点",
            body_html="<p>第一看声学处理，第二看设备清单，第三看收费是否透明。</p>",
            meta_description="",
            claims=[],
            check_report=GATE_OK,
            content_origin="ai_generated",
        )
    )
    s.flush()
    return it


def _ok_page(url):
    return {
        "ok": True,
        "status_code": 200,
        "title": "选录音棚先看这三点 - 抖音",
        "text": "第一看声学处理，第二看设备清单",
    }


def _login_wall(url):
    return {"ok": True, "status_code": 200, "title": "抖音", "text": "请先登录后查看"}


def test_manual_publication_readback_schedules_retests_with_plan_control():
    with session_scope() as s:
        sub, run, _cfg = _world(s)
        s.add(
            ChannelAccount(
                subject_id=sub.id,
                channel_key="douyin",
                handle="副号",
                role="secondary",
                declaration_status="required",
            )
        )
        s.flush()
        cp = generate_plan(s, sub, week="2026-12-07")
        it0 = next(i for i in cp.items if i["channel"] == "douyin" and i["control_family_id"])
        act = s.get(Action, it0["action_id"])
        item = _ready_content(s, act)
        with pytest.raises(ManualPublishError):  # 链接不属于该渠道
            register_manual_publication(
                s, item, "douyin", "https://www.xiaohongshu.com/x", None, None, True
            )
        with pytest.raises(ManualPublishError):  # 平台要求标注 AI，未标注不登记
            register_manual_publication(
                s, item, "douyin", "https://www.douyin.com/note/1", None, None, False
            )
        pub = register_manual_publication(
            s,
            item,
            "douyin",
            "https://www.douyin.com/note/1",
            None,
            None,
            True,
            fetchers=(_login_wall,),
        )
        assert (
            pub.verification == "pending"
            and pub.remote_state == "pending"  # 未核对通过不算已发布
            and not s.scalars(select(Retest)).all()
        )  # 读不到 → 不安排复测
        pub = recheck(s, pub, fetchers=(_ok_page,))
        assert pub.verification == "passed" and pub.remote_state == "published"
        rts = s.scalars(select(Retest).where(Retest.publication_id == pub.id)).all()
        assert sorted(r.kind for r in rts) == ["d14", "d7"]
        ctl_fam = it0["control_family_id"]
        from geo.planning.loop import _family_revisions

        ctl_all = {str(x) for x in _family_revisions(s, run, ctl_fam)}
        ctl_used = set(rts[0].control_revision_ids)
        assert (
            ctl_used and ctl_used <= ctl_all and len(ctl_used) <= 6
        )  # 对照=计划里配对的问题族（最多 6 题）
        recheck(s, pub, fetchers=(_ok_page,))  # 幂等：不重复建复测
        assert s.query(Retest).count() == 2


def test_manual_publication_rejects_gate_and_unknown_declaration():
    """半自动登记与发布接口/Agent 同口径：gate 不过或声明未核实直接拒绝，不写 publication。"""
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        acct = ChannelAccount(
            subject_id=sub.id,
            channel_key="douyin",
            handle="副号",
            role="secondary",
            declaration_status="required",
        )
        s.add(acct)
        s.flush()
        cp = generate_plan(s, sub, week="2026-12-07")
        it0 = next(i for i in cp.items if i["channel"] == "douyin" and i["control_family_id"])
        item = _ready_content(s, s.get(Action, it0["action_id"]))
        ver = s.scalar(select(ContentVersion).where(ContentVersion.item_id == item.id))
        ver.check_report = {"final_ok": True, "editor_review": {"ok": False, "avg": 3.0}}
        s.flush()
        with pytest.raises(ManualPublishError, match="quality_gate_failed"):
            register_manual_publication(
                s,
                item,
                "douyin",
                "https://www.douyin.com/note/8",
                None,
                None,
                True,
                fetchers=(_ok_page,),
            )
        assert s.query(Publication).count() == 0
        ver.check_report = GATE_OK
        acct.declaration_status = "unknown"
        s.flush()
        with pytest.raises(ManualPublishError, match="declaration_unknown"):
            register_manual_publication(
                s,
                item,
                "douyin",
                "https://www.douyin.com/note/9",
                None,
                None,
                True,
                fetchers=(_ok_page,),
            )
        assert s.query(Publication).count() == 0


def test_manual_backfill_does_not_reject_cadence_and_uses_published_at():
    """P1-1：真实已发内容回填不被 min_gap/相似度误拒；节奏类只记录不排复测；published_at 进窗口。"""
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        acct = ChannelAccount(
            subject_id=sub.id,
            channel_key="douyin",
            handle="副号",
            role="secondary",
            declaration_status="required",
        )
        s.add(acct)
        s.flush()
        cp = generate_plan(s, sub, week="2026-12-07")
        it0 = next(i for i in cp.items if i["channel"] == "douyin" and i["control_family_id"])
        act = s.get(Action, it0["action_id"])
        item1 = _ready_content(s, act)
        item2 = _ready_content(s, act)
        v2 = s.scalar(select(ContentVersion).where(ContentVersion.item_id == item2.id))
        v2.title = "另一个主题：乐队排练怎么录"
        v2.body_html = "<p>乐队排练录音先定编制，再分轨录制，最后整体混音。</p>"
        s.flush()

        def ok2(url):
            return {
                "ok": True,
                "status_code": 200,
                "title": "另一个主题：乐队排练怎么录 - 抖音",
                "text": "乐队排练录音先定编制，再分轨录制",
            }

        now = datetime.now(UTC)
        with pytest.raises(ManualPublishError, match="不能晚于现在"):
            register_manual_publication(
                s,
                item1,
                "douyin",
                "https://www.douyin.com/note/10",
                None,
                None,
                True,
                fetchers=(_ok_page,),
                published_at=now + timedelta(hours=1),
            )
        # 两篇真实已发内容相隔 1 天补录：用 published_at 进入容量/节奏窗口，均不应被拒
        pub1 = register_manual_publication(
            s,
            item1,
            "douyin",
            "https://www.douyin.com/note/11",
            None,
            None,
            True,
            fetchers=(_ok_page,),
            published_at=now - timedelta(days=3),
        )
        pub2 = register_manual_publication(
            s,
            item2,
            "douyin",
            "https://www.douyin.com/note/12",
            None,
            None,
            True,
            fetchers=(ok2,),
            published_at=now,
        )
        assert pub1.verification == "passed" and pub2.verification == "passed"
        assert pub1.updated_at == now - timedelta(days=3)
        assert pub2.updated_at == now
        assert not pub2.declaration["guard_violations"]
        assert s.query(Retest).count() == 4  # 两篇回读通过且无违规 → 各 d7/d14

        # 未填发布时间：第二篇紧接着登记会命中 min_gap（软违规）→ 仍登记成功，但不排它的复测
        item3 = _ready_content(s, act)
        v3 = s.scalar(select(ContentVersion).where(ContentVersion.item_id == item3.id))
        v3.title = "第三个主题：播客怎么录"
        v3.body_html = "<p>播客录制先选麦，再控制环境噪声，最后剪辑降噪。</p>"
        s.flush()

        def ok3(url):
            return {
                "ok": True,
                "status_code": 200,
                "title": "第三个主题：播客怎么录 - 抖音",
                "text": "播客录制先选麦，再控制环境噪声",
            }

        pub3 = register_manual_publication(
            s,
            item3,
            "douyin",
            "https://www.douyin.com/note/13",
            None,
            None,
            True,
            fetchers=(ok3,),
        )
        assert pub3.verification == "passed"
        assert any(x.startswith("min_gap") for x in pub3.declaration["guard_violations"])
        assert s.query(Retest).count() == 4  # 有软违规的这篇不排新复测


def test_recheck_does_not_downgrade_passed_or_launder_legacy_guard_violations():
    """P2-7：已 passed 不因反爬降级；旧硬违规记录不能靠 recheck 变成 live。"""
    from geo.publish.manual import recheck

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        s.add(
            ChannelAccount(
                subject_id=sub.id,
                channel_key="douyin",
                handle="副号",
                role="secondary",
                declaration_status="required",
            )
        )
        s.flush()
        cp = generate_plan(s, sub, week="2026-12-07")
        it0 = next(i for i in cp.items if i["channel"] == "douyin" and i["control_family_id"])
        act = s.get(Action, it0["action_id"])
        item = _ready_content(s, act)
        pub = register_manual_publication(
            s,
            item,
            "douyin",
            "https://www.douyin.com/note/21",
            None,
            None,
            True,
            fetchers=(_ok_page,),
        )
        assert pub.verification == "passed" and s.query(Retest).count() == 2
        # 反爬/登录墙的复核失败不能把已通过的发布降级
        wall = lambda url: {
            "ok": True,
            "status_code": 200,
            "title": "登录",
            "text": "请先登录后查看",
        }
        recheck(s, pub, fetchers=(wall,))
        assert pub.verification == "passed" and pub.remote_state == "published"
        assert pub.declaration["last_recheck"]["kept"] == "passed"
        assert s.query(Retest).count() == 2

        # 旧数据：带硬违规的 pending 记录，recheck 页面能对上也不能变成 live/不排复测
        item2 = _ready_content(s, act)
        pub2 = Publication(
            item_id=item2.id,
            target_key="douyin",
            slug="m-legacy",
            remote_url="https://www.douyin.com/note/22",
            remote_state="pending",
            verification="failed",
            published_version=item2.current_version,
            declaration={
                "guard_violations": ["quality_gate_failed:editor_below_bar"],
                "published_title": "选录音棚先看这三点",
                "published_body_head": "第一看声学处理，第二看设备清单。",
                "cadence_only": False,
            },
        )
        s.add(pub2)
        s.flush()
        recheck(s, pub2, fetchers=(_ok_page,))
        assert pub2.remote_state == "pending" and pub2.declaration.get("blocked_by_guard") is True
        assert pub2.verification == "failed"  # 不写 passed+pending 的矛盾组合
        recheck(s, pub2, fetchers=(_ok_page,))  # 再次核对仍被拦，不会被早返回锁死
        assert pub2.remote_state == "pending" and pub2.declaration.get("blocked_by_guard") is True
        assert s.query(Retest).count() == 2

        # 旧库只带节奏软违规（无 cadence_only 标记）的 pending 行：可转 live，但不排复测
        item3 = _ready_content(s, act)
        pub3 = Publication(
            item_id=item3.id,
            target_key="douyin",
            slug="m-legacy-soft",
            remote_url="https://www.douyin.com/note/23",
            remote_state="pending",
            verification="pending",
            published_version=item3.current_version,
            declaration={
                "guard_violations": ["min_gap：距该渠道上次发布不足 24 小时"],
                "published_title": "选录音棚先看这三点",
                "published_body_head": "第一看声学处理，第二看设备清单。",
            },
        )
        s.add(pub3)
        s.flush()
        recheck(s, pub3, fetchers=(_ok_page,))
        assert pub3.remote_state == "published" and pub3.verification == "passed"
        assert pub3.declaration.get("cadence_only") is True
        assert s.query(Retest).count() == 2  # 软违规仍不排复测

        # 旧库已 passed 但带软违规、缺 cadence_only：recheck 补标记，live 过滤才能认出
        item4 = _ready_content(s, act)
        pub4 = Publication(
            item_id=item4.id,
            target_key="douyin",
            slug="m-legacy-soft-passed",
            remote_url="https://www.douyin.com/note/24",
            remote_state="published",
            verification="passed",
            published_version=item4.current_version,
            declaration={
                "guard_violations": ["min_gap：距该渠道上次发布不足 24 小时"],
                "published_title": "选录音棚先看这三点",
                "published_body_head": "第一看声学处理，第二看设备清单。",
            },
        )
        s.add(pub4)
        s.flush()
        recheck(s, pub4, fetchers=(_ok_page,))
        assert pub4.verification == "passed" and pub4.declaration.get("cadence_only") is True


def test_plan_stale_and_archive_after_question_rebuild():
    """问题重建换 family 后：旧计划提示 stale；重新生成空计划并归档旧行动/旧内容；不再引用孤儿族。"""
    from fastapi.testclient import TestClient

    from geo.api.app import app
    from geo.planning.service import plan_stale_reason

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        cp = generate_plan(s, sub, week="2026-12-07")
        act = s.get(Action, cp.items[0]["action_id"])
        item = _ready_content(s, act)
        s.flush()
        old_fid = cp.items[0]["family_id"]
        # 模拟 rebuild_fixed=True：新问题集用新 family（旧跑批仍挂在旧 family 上）
        fam = QueryFamily(subject_id=sub.id, label="重建后的新主题")
        s.add(fam)
        s.flush()
        q = Query(
            subject_id=sub.id,
            family_id=fam.id,
            keyword="重建后的新主题",
            intent="供应商比较",
            recommendation_eligible=True,
            region="北京",
        )
        s.add(q)
        s.flush()
        pr = PromptRevision(query_id=q.id, revision=1, prompt="北京重建后的新主题哪家好？")
        s.add(pr)
        s.flush()
        qs = QuerySet(subject_id=sub.id, version=99, note="rebuild test")
        s.add(qs)
        s.flush()
        s.add(QuerySetItem(query_set_id=qs.id, prompt_revision_id=pr.id, panel="fixed", position=0))
        s.flush()
        assert old_fid not in {str(fam.id)}
        stale = plan_stale_reason(s, sub, cp)
        assert stale and "问题集已重建" in stale and "重新生成计划" in stale
        old_action_id, old_item_id = str(act.id), str(item.id)
        old_plan_id = cp.id
        sub_id = str(sub.id)
    c = TestClient(app)
    # 旧计划页面会提示重新生成；旧内容暂不隐藏（计划还没重新生成）
    plan_resp = c.get(f"/api/subjects/{sub_id}/plan").json()
    assert plan_resp["stale"] and "问题集已重建" in plan_resp["stale"]
    assert plan_resp["plan"]["items"][0]["family_id"] == old_fid
    # 重新生成：当前问题集没有可判读样本 → 空计划 + 归档旧计划/旧发布行动/旧内容
    r = c.post(f"/api/subjects/{sub_id}/plan", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["items"] == [] and "no_current_data" in body["basis"]
    assert body["basis"]["unused_capacity"]["why"]
    rows = c.get(f"/api/subjects/{sub_id}/content").json()["items"]
    old_row = next(x for x in rows if x["id"] == old_item_id)
    assert old_row["archived"] is True and old_row["action_status"] == "superseded"
    assert old_row["publish_block"].startswith("plan_archived")
    # 归档内容不能再发布/出包（即使原稿 ready 且 gate 通过）
    r = c.post(f"/api/content/{old_item_id}/publish", json={"target": "test_cms"})
    assert r.status_code == 422 and "plan_archived" in r.text
    pkg = c.post(f"/api/content/{old_item_id}/package?channel_key=douyin").json()
    assert pkg["ok"] is False and pkg["issues"][0]["type"] == "plan_archived"
    r = c.patch(f"/api/actions/{old_action_id}", json={"status": "open"})
    assert r.status_code == 409
    with session_scope() as s:
        assert s.get(Action, uuid.UUID(old_action_id)).status == "superseded"
        assert s.get(ContentPlan, old_plan_id).status == "superseded"
        assert latest_plan(s, uuid.UUID(sub_id)).basis["no_current_data"]


def test_plan_recovers_after_baseline_on_new_questions():
    """重建后的当前问题集一旦有基线样本：计划只用新 family、旧行动归档、旧内容隐藏、stale 清除。"""
    from geo.observations.executor import ensure_qwen_target
    from geo.planning.service import plan_stale_reason
    from geo.queries.planning import plan_run

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        old_cp = generate_plan(s, sub, week="2026-12-07")
        old_act = s.get(Action, old_cp.items[0]["action_id"])
        old_item = _ready_content(s, old_act)
        s.flush()
        # 新问题集（重建后）与它的 1 条基线样本
        fam = QueryFamily(subject_id=sub.id, label="重建后的新主题")
        s.add(fam)
        s.flush()
        q = Query(
            subject_id=sub.id,
            family_id=fam.id,
            keyword="重建后的新主题",
            intent="供应商比较",
            recommendation_eligible=True,
            region="北京",
        )
        s.add(q)
        s.flush()
        pr = PromptRevision(query_id=q.id, revision=1, prompt="北京重建后的新主题哪家好？")
        s.add(pr)
        s.flush()
        qs = QuerySet(subject_id=sub.id, version=100, note="rebuild+baseline")
        s.add(qs)
        s.flush()
        s.add(QuerySetItem(query_set_id=qs.id, prompt_revision_id=pr.id, panel="fixed", position=0))
        s.flush()
        _sf, conn, cfg = ensure_qwen_target(s)
        run2 = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions={pr.id})
        run2.status = "done"
        for ps in s.scalars(select(PlannedSample).where(PlannedSample.run_id == run2.id)):
            ps.status = "done"
            s.add(_attempt(ps, cfg, False))
        s.flush()
        assert plan_stale_reason(s, sub, old_cp) and "问题集已重建" in plan_stale_reason(
            s, sub, old_cp
        )
        cp = generate_plan(s, sub, week="2026-12-14")
        assert cp.items and cp.items[0]["family_id"] == str(fam.id)
        assert cp.basis["stale_old_families_excluded"] >= 1
        assert s.get(ContentPlan, old_cp.id).status == "superseded"
        assert latest_plan(s, sub.id).id == cp.id
        assert plan_stale_reason(s, sub, cp) is None
        assert s.get(Action, old_act.id).status == "superseded"
        new_act = s.get(Action, cp.items[0]["action_id"])
        assert new_act.status == "open"
        old_item_id = str(old_item.id)
        sub_id = str(sub.id)
    from fastapi.testclient import TestClient

    from geo.api.app import app

    rows = TestClient(app).get(f"/api/subjects/{sub_id}/content").json()["items"]
    row = next(x for x in rows if x["id"] == old_item_id)
    assert row["archived"] is True


def test_archived_plan_controls_stay_held_for_retest_window():
    """旧计划归档后，其对照问题族仍在 21 天对照保护期，不能被新计划拿去发内容。"""
    from geo.planning.service import _held_controls

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        cp1 = generate_plan(s, sub, week="2026-12-07")
        held1 = {c["family_id"] for c in cp1.controls or []}
        assert held1  # 首周应产生配对对照
        cp2 = generate_plan(s, sub, week="2026-12-14")
        assert s.get(ContentPlan, cp1.id).status == "superseded"
        assert held1 <= _held_controls(s, sub, "2026-12-14")
        assert not (held1 & {i["family_id"] for i in cp2.items})


def test_same_week_regenerated_plan_keeps_old_controls_held():
    """复核 P1：同周按 stale 重生成计划时，旧计划（superseded）的对照仍受 21 天保护。"""
    from geo.planning.service import _held_controls

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        cp1 = generate_plan(s, sub, week="2026-12-14")
        held1 = {c["family_id"] for c in cp1.controls or []}
        assert held1
        # 计划已启动（发布了一件）→ 同周重生成必须继续保护旧对照
        it0 = next(i for i in cp1.items if i["channel"] == "douyin")
        item = _ready_content(s, s.get(Action, it0["action_id"]))
        s.add(
            Publication(
                item_id=item.id,
                target_key="douyin",
                slug="m-same-week",
                remote_state="published",
                verification="passed",
                remote_url="https://www.douyin.com/note/41",
                updated_at=datetime.now(UTC),
            )
        )
        s.flush()
        cp2 = generate_plan(s, sub, week="2026-12-14")
        assert s.get(ContentPlan, cp1.id).status == "superseded"
        assert held1 <= _held_controls(s, sub, "2026-12-14")
        assert not (held1 & {i["family_id"] for i in cp2.items})


def test_empty_plan_becomes_stale_and_weekly_review_rebuilds_after_baseline():
    """P1-2：先有 no_current_data 空计划，后补当前问题集基线 → stale 提示，周复盘自动重建。"""
    from geo.model_gateway.gateway import ChatResult
    from geo.observations.executor import ensure_qwen_target
    from geo.planning.service import current_question_data_ready, plan_stale_reason
    from geo.queries.planning import plan_run
    from geo.scheduler.runner import weekly_review

    class EmptyGW:
        def chat(self, purpose, messages, **kw):
            return ChatResult(purpose=purpose, provider="t", model="m", content='{"entities": []}')

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        old_cp = generate_plan(s, sub, week="2026-12-07")
        fam = QueryFamily(subject_id=sub.id, label="重建后的新主题")
        q = Query(
            subject_id=sub.id,
            family_id=fam.id,
            keyword="重建后的新主题",
            intent="供应商比较",
            recommendation_eligible=True,
            region="北京",
        )
        s.add(fam)
        s.flush()
        q.family_id = fam.id
        s.add(q)
        s.flush()
        pr = PromptRevision(query_id=q.id, revision=1, prompt="北京重建后的新主题哪家好？")
        s.add(pr)
        s.flush()
        qs = QuerySet(subject_id=sub.id, version=101, note="rebuild")
        s.add(qs)
        s.flush()
        s.add(QuerySetItem(query_set_id=qs.id, prompt_revision_id=pr.id, panel="fixed", position=0))
        s.flush()
        empty = generate_plan(s, sub, week="2026-12-14")
        assert empty.items == [] and empty.basis.get("no_current_data")
        assert current_question_data_ready(s, sub) is False
        assert plan_stale_reason(s, sub, empty) is None
        # 当前问题集补上基线
        _sf, conn, cfg = ensure_qwen_target(s)
        run2 = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions={pr.id})
        run2.status = "done"
        for ps in s.scalars(select(PlannedSample).where(PlannedSample.run_id == run2.id)):
            ps.status = "done"
            s.add(_attempt(ps, cfg, False))
        s.flush()
        assert current_question_data_ready(s, sub) is True
        stale = plan_stale_reason(s, sub, empty)
        assert stale and "当前问题集已有可判读样本" in stale
        out = weekly_review(s, sub, EmptyGW(), draft=False)
        assert out["plan"]["status"] == "created" and out["plan"]["items"] == 1
        new_plan = latest_plan(s, sub.id)
        assert new_plan.id != empty.id and new_plan.items[0]["family_id"] == str(fam.id)
        assert plan_stale_reason(s, sub, new_plan) is None
        assert s.get(ContentPlan, old_cp.id).status == "superseded"


def test_archive_only_superseded_plan_content_not_other_or_in_progress():
    """P1-3：归档只针对随旧计划 superseded 的发布行动；非计划/在途/无计划内容不误隐藏。"""
    from fastapi.testclient import TestClient

    from geo.api.app import app

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        cp = generate_plan(s, sub, week="2026-12-07")
        old_act = s.get(Action, cp.items[0]["action_id"])
        old_item = _ready_content(s, old_act)
        other = Action(
            subject_id=sub.id,
            fingerprint="other-overnight",
            kind="other",
            target="factor:reviews",
            cluster="recommend_factor_gap",
            title="补充口碑资料",
            observation="o",
            judgment="j",
            judgment_status="hypothesis",
            steps=[],
            done_criteria="d",
            evidence=[],
            factors={},
            score=1,
            status="open",
        )
        inprog = Action(
            subject_id=sub.id,
            fingerprint="inprog-overnight",
            kind="publish_content",
            target="douyin",
            cluster="topic:inprog",
            title="在途发布",
            observation="o",
            judgment="j",
            judgment_status="hypothesis",
            steps=[],
            done_criteria="d",
            evidence=[],
            factors={},
            score=1,
            status="in_progress",
        )
        gap = Action(
            subject_id=sub.id,
            fingerprint="gap-overnight",
            kind="publish_content",
            target="douyin",
            cluster="topic:gap",
            title="补内容缺口：某主题",
            observation="o",
            judgment="j",
            judgment_status="hypothesis",
            steps=[],
            done_criteria="d",
            evidence=[],
            factors={},
            score=1,
            status="open",
        )
        s.add_all([other, inprog, gap])
        s.flush()
        other_item = _ready_content(s, other)
        inprog_item = _ready_content(s, inprog)
        gap_item = _ready_content(s, gap)
        # 重建后空计划：仅旧计划 open 发布行动被 superseded；other/in_progress 不动
        fam = QueryFamily(subject_id=sub.id, label="新问题族")
        q = Query(
            subject_id=sub.id,
            family_id=fam.id,
            keyword="新问题族",
            intent="供应商比较",
            recommendation_eligible=True,
            region="北京",
        )
        s.add(fam)
        s.flush()
        q.family_id = fam.id
        s.add(q)
        s.flush()
        pr = PromptRevision(query_id=q.id, revision=1, prompt="北京新问题族哪家好？")
        s.add(pr)
        s.flush()
        qs = QuerySet(subject_id=sub.id, version=102, note="rebuild")
        s.add(qs)
        s.flush()
        s.add(QuerySetItem(query_set_id=qs.id, prompt_revision_id=pr.id, panel="fixed", position=0))
        s.flush()
        generate_plan(s, sub, week="2026-12-14")
        assert s.get(Action, old_act.id).status == "superseded"
        assert s.get(Action, other.id).status == "open"
        assert s.get(Action, inprog.id).status == "in_progress"
        assert s.get(Action, gap.id).status == "open"  # 独立内容缺口行动不归档（P1-4）
        ids = {
            "old": str(old_item.id),
            "other": str(other_item.id),
            "inprog": str(inprog_item.id),
            "gap": str(gap_item.id),
        }
        sub_id = str(sub.id)
    rows = {
        x["id"]: x for x in TestClient(app).get(f"/api/subjects/{sub_id}/content").json()["items"]
    }
    assert rows[ids["old"]]["archived"] is True
    assert rows[ids["old"]]["publish_block"].startswith("plan_archived")
    assert rows[ids["other"]]["archived"] is False
    assert rows[ids["other"]]["publish_block"] is None
    assert rows[ids["inprog"]]["archived"] is False
    assert rows[ids["inprog"]]["publish_block"] is None
    assert rows[ids["gap"]]["archived"] is False
    assert rows[ids["gap"]]["publish_block"] is None


def test_plan_stale_on_capacity_value_change():
    """P2-1：账号集合不变但产能值变化（周上限/预热/已发占用）也要提示 stale。"""
    from geo.planning.service import plan_stale_reason

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        acct = ChannelAccount(
            subject_id=sub.id,
            channel_key="douyin",
            handle="副号",
            role="secondary",
            weekly_cap=2,
            created_at=datetime.now(UTC) - timedelta(days=30),
            declaration_status="required",
        )
        s.add(acct)
        s.flush()
        cp = generate_plan(s, sub, week="2026-12-07")
        assert plan_stale_reason(s, sub, cp) is None
        # 执行本计划的一件发布后：剩余产能减少，但基础产能未变 → 不应误报 stale（复核 P2-1）
        it0 = next(i for i in cp.items if i["channel"] == "douyin")
        item = _ready_content(s, s.get(Action, it0["action_id"]))
        s.add(
            Publication(
                item_id=item.id,
                target_key="douyin",
                slug="m-planned",
                remote_state="published",
                verification="passed",
                remote_url="https://www.douyin.com/note/31",
                updated_at=datetime.now(UTC),
            )
        )
        s.flush()
        assert plan_stale_reason(s, sub, cp) is None
        acct.weekly_cap = 4
        s.flush()
        reason = plan_stale_reason(s, sub, cp)
        assert reason and "产能有变化" in reason


def test_live_filter_excludes_legacy_passed_with_hard_guard_violations():
    """P2-7 兜底：修复前“passed+硬违规”旧记录不算 live；新软违规（cadence_only）仍算真实发布。"""
    from geo.publish.guard import live_publication_filters

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        it = ContentItem(subject_id=sub.id, action_id=None, status="published")
        s.add(it)
        s.flush()
        for key, target, decl, ver in (
            ("hard", "baijiahao", {"guard_violations": ["quality_gate_failed:x"]}, "passed"),
            ("soft", "sohu", {"guard_violations": ["min_gap:x"], "cadence_only": True}, "passed"),
            ("plain", "weixin", {}, "passed"),
        ):
            s.add(
                Publication(
                    item_id=it.id,
                    target_key=target,
                    slug=f"m-{key}",
                    remote_state="published",
                    verification=ver,
                    remote_url=f"https://baijiahao.baidu.com/s?id={key}",
                    declaration=decl,
                )
            )
        s.flush()
        live = s.query(Publication).filter(*live_publication_filters()).all()
        assert {p.slug for p in live} == {"m-soft", "m-plain"}


def test_due_retest_runs_compares_and_records_effect_only_primary_horizon_learns():
    from geo.learning.memory import learned_L

    with session_scope() as s:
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
        item = _ready_content(s, act)
        pub = register_manual_publication(
            s,
            item,
            "douyin",
            "https://www.douyin.com/note/2",
            None,
            None,
            False,
            fetchers=(_ok_page,),
        )
        assert pub.verification == "passed"
        for rt in s.scalars(select(Retest)):
            rt.due_at = datetime.now(UTC) - timedelta(minutes=1)  # 全部到期
        s.flush()
        treated = None

        def fake_sample(s2, r, gw, sub2):  # 复测：处理组全部被提及，对照组仍未提及
            nonlocal treated
            rt = s2.scalar(select(Retest).where(Retest.run_id == r.id))
            treated = set(rt.prompt_revision_ids)
            for ps in s2.scalars(select(PlannedSample).where(PlannedSample.run_id == r.id)):
                ps.status = "done"
                s2.add(_attempt(ps, cfg, str(ps.prompt_revision_id) in treated))
            r.status = "done"
            s2.flush()

        for rt in due_retests(s):
            assert advance_retest(s, rt, gw=None, sample=fake_sample) == "done"
        recs = s.scalars(select(EffectRecord)).all()
        assert sorted(r.horizon_days for r in recs) == [7, 14]
        d7 = next(r for r in recs if r.horizon_days == 7)
        assert d7.channel == "douyin" and d7.improved == d7.room_to_improve > 0
        assert d7.control_room > 0 and d7.control_improved == 0
        assert s.get(Run, s.get(Retest, d7.retest_id).run_id).purpose == "retest"
        lr = learned_L(s, "local_consumer", "publish_content", act.cluster, "douyin")
        # 只计主观察期（7 天）那一条：样本数等于 d7 的有改善空间问题数，而不是三条之和
        assert lr["L_estimated"] or lr["room_to_improve"] == d7.room_to_improve


def test_readback_matching_rules():
    ok = readback("u", "选录音棚先看这三点", "<p>第一看声学处理</p>", fetchers=(_ok_page,))
    assert ok["result"] == "passed" and ok["title_found"]
    wrong = readback(
        "u",
        "完全不同的标题",
        "<p>毫不相干的正文内容</p>",
        fetchers=(lambda u: {"ok": True, "status_code": 200, "title": "x", "text": "别的文章"},),
    )
    assert wrong["result"] == "failed"
    down = readback(
        "u",
        "t",
        "b",
        fetchers=(lambda u: {"ok": False, "status_code": None, "error": "ConnectError"},),
    )
    assert down["result"] == "pending"


def test_only_real_channel_publications_contaminate_controls_and_legacy_clusters_match():
    from geo.planning.service import _published_recently
    from geo.storage.models import Publication

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        fams = family_stats(s, sub)
        f = next(iter(fams.values()))
        legacy = Action(
            subject_id=sub.id,
            fingerprint="legacy1",
            kind="update_page",
            target="x",
            cluster=f.label,
            title="t",
            observation="o",
            judgment="j",
            judgment_status="hypothesis",
            steps=[],
            done_criteria="d",
            evidence=[],
            factors={},
            score=1,
            effort={},
        )
        s.add(legacy)
        s.flush()
        item = _ready_content(s, legacy)
        s.add(
            Publication(
                item_id=item.id,
                target_key="test_cms",
                slug="a",
                remote_state="published",
                verification="passed",
            )
        )
        s.flush()
        m = {x.label: x.family_id for x in fams.values()}
        assert _published_recently(s, sub, 30, m) == {}  # 测试 CMS 不算
        s.add(
            Publication(
                item_id=item.id,
                target_key="douyin",
                slug="b",
                remote_state="published",
                verification="passed",
            )
        )
        s.flush()
        assert set(_published_recently(s, sub, 30, m)) == {f.family_id}  # 旧版按名称关联


def test_test_cms_publication_does_not_schedule_retests():
    from geo.planning.loop import schedule_retests
    from geo.storage.models import Publication

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        cp = generate_plan(s, sub, week="2026-12-07")
        act = s.get(Action, cp.items[0]["action_id"])
        item = _ready_content(s, act)
        pub = Publication(
            item_id=item.id,
            target_key="test_cms",
            slug="t",
            remote_state="published",
            verification="passed",
            verified_at=datetime.now(UTC),
        )
        s.add(pub)
        s.flush()
        assert schedule_retests(s, pub) == []


def test_trends_use_fixed_panel_only_and_flag_small_samples():
    from fastapi.testclient import TestClient

    from geo.api.app import app

    with session_scope() as s:
        sub, run, _cfg = _world(s, mention_fn=lambda i: i % 2 == 0)
        run.status = "done"
        sid = str(sub.id)
        fixed = s.query(PlannedSample).filter_by(run_id=run.id, panel="fixed").count()
    with TestClient(app) as c:
        d = c.get(f"/api/subjects/{sid}/trends").json()
    assert len(d["points"]) == 1
    p = d["points"][0]
    mention = next(m for m in p["metrics"] if m["name"] == "non_brand_mention_rate")
    assert mention["known_n"] <= fixed and "too_few" in mention
    assert mention["known_n"] + mention["unknown_n"] <= fixed  # 探索位不进趋势
    # 一条线只画一个平台；未知平台参数回落到样本最多的平台
    assert d["surface"] and [x["key"] for x in d["surfaces"]] == [d["surface"]]
    with TestClient(app) as c:
        d2 = c.get(f"/api/subjects/{sid}/trends?surface=nope").json()
    assert d2["surface"] == d["surface"] and len(d2["points"]) == 1


def test_guard_account_selection_explicit_paused_and_unknown_channel():
    """Mac 第 3 轮：同渠道主副账号并存可指定；暂停账号说出真实原因；未知渠道 422；列表带 role。"""
    from fastapi.testclient import TestClient

    from geo.api.app import app

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        cp = generate_plan(s, sub, week="2026-12-07")
        act = s.get(Action, cp.items[0]["action_id"])
        it = _ready_content(s, act)
        main = ChannelAccount(
            subject_id=sub.id,
            channel_key="douyin",
            handle="主号",
            role="main",
            declaration_status="required",
        )
        sec = ChannelAccount(
            subject_id=sub.id,
            channel_key="douyin",
            handle="副号",
            role="secondary",
            declaration_status="required",
            status="paused",
        )
        s.add_all([main, sec])
        s.flush()
        sid, cid, main_id, sec_id = sub.id, it.id, main.id, sec.id
    c = TestClient(app)
    r = c.get(f"/api/content/{cid}/guard", params={"channel_key": "douyin"}).json()
    assert r["account"]["handle"] == "副号" and any(
        x.startswith("account_paused") for x in r["reasons"]
    )
    r = c.get(
        f"/api/content/{cid}/guard", params={"channel_key": "douyin", "account_id": str(main_id)}
    ).json()
    assert r["account"]["role"] == "main" and any(
        x.startswith("main_account") for x in r["reasons"]
    )
    assert c.get(f"/api/content/{cid}/guard", params={"channel_key": "nope"}).status_code == 422
    other = uuid.uuid4()
    assert (
        c.get(
            f"/api/content/{cid}/guard", params={"channel_key": "douyin", "account_id": str(other)}
        ).status_code
        == 422
    )
    rows = c.get(f"/api/subjects/{sid}/channel-accounts").json()
    assert {(x["handle"], x["role"]) for x in rows} == {("主号", "main"), ("副号", "secondary")}
    # 登记发布时指定主账号：拒绝
    r = c.post(
        f"/api/content/{cid}/manual-publication",
        json={
            "channel_key": "douyin",
            "url": "https://www.douyin.com/note/1",
            "ai_label_applied": True,
            "account_id": str(main_id),
        },
    )
    assert r.status_code == 422 and "主账号" in r.json()["detail"]
    assert sec_id


def test_refused_fixed_question_counts_unknown_and_is_replaced_on_refresh():
    from geo.metrics.core import _unknown_reason
    from geo.observations.executor import sample_records
    from geo.queries.service import refused_prompts

    with session_scope() as s:
        sub, run, _cfg = _world(s)
        ps = s.scalars(
            select(PlannedSample).where(
                PlannedSample.run_id == run.id, PlannedSample.panel == "fixed"
            )
        ).first()
        at = s.scalar(select(SampleAttempt).where(SampleAttempt.planned_sample_id == ps.id))
        at.answer_text = "你好，我无法回答这个问题，我们换一个话题聊聊吧。"
        s.flush()
        rec = next(r for r in sample_records(s, run) if r.planned_id == str(ps.id))
        assert _unknown_reason(rec) == "platform_refused"  # 不算“没提到”
        bad = s.get(PromptRevision, ps.prompt_revision_id).prompt
        assert refused_prompts(s, sub.id) == [bad]
        qs2 = build_recommendation(s, sub, RecGW("z"))
        fixed2 = (
            s.execute(
                select(PromptRevision.prompt)
                .join(QuerySetItem, QuerySetItem.prompt_revision_id == PromptRevision.id)
                .where(QuerySetItem.query_set_id == qs2.id, QuerySetItem.panel == "fixed")
            )
            .scalars()
            .all()
        )
        assert bad not in fixed2 and len(fixed2) == 24 and "被平台拒答" in qs2.note


def test_api_track_d0_baseline_then_retests_on_api_with_three_replicates(monkeypatch):
    """API 轨道可用：回读通过 → d0 基线（API、每题 3 次）→ 调度先采基线 → d7/d14 也在 API、3 次；
    基线已引用本次发布链接时标“基线已受影响”。"""
    from geo.observations.retest import run_surface_keys
    from geo.planning.loop import pending_baselines, process_due_retests

    monkeypatch.setenv("GEO_RETEST_API_BASELINE", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    with session_scope() as s:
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
        item = _ready_content(s, act)
        url = "https://www.douyin.com/note/3"
        pub = register_manual_publication(
            s, item, "douyin", url, None, None, False, fetchers=(_ok_page,)
        )
        assert pub.verification == "passed"
        rts = s.scalars(select(Retest)).all()
        base = s.get(Run, rts[0].baseline_run_id)
        assert {rt.baseline_run_id for rt in rts} == {base.id}
        assert base.purpose == "retest_base" and base.replicates == 3
        assert run_surface_keys(s, base) == ["deepseek_api"]
        assert pending_baselines(s) == [base]
        for rt in rts:
            rt.due_at = datetime.now(UTC) - timedelta(minutes=1)
        s.flush()
        assert advance_retest(s, rts[0], gw=None, sample=lambda *a: None) == "running"  # 先等基线

        def fake_sample(s2, r, gw, sub2):
            treated = {str(x) for x in rts[0].prompt_revision_ids}
            for ps in s2.scalars(select(PlannedSample).where(PlannedSample.run_id == r.id)):
                ps.status = "done"
                at = _attempt(
                    ps, cfg, r.purpose == "retest" and str(ps.prompt_revision_id) in treated
                )
                if r.purpose == "retest_base":
                    at.citations = [
                        {"kind": "displayed_citation", "domain": "douyin.com", "url": url + "/"}
                    ]
                s2.add(at)
            r.status = "done"
            s2.flush()

        process_due_retests(s, gw=object(), limit=5, sample=fake_sample)
        assert base.status == "done"
        process_due_retests(s, gw=object(), limit=5, sample=fake_sample)
        for rt in rts:
            s.refresh(rt)
            assert rt.status == "done"
            run = s.get(Run, rt.run_id)
            assert run.replicates == 3 and run_surface_keys(s, run) == ["deepseek_api"]
            assert rt.comparison["surfaces"] == ["deepseek_api"]
            assert rt.comparison["baseline_contaminated"] is True


def test_weekly_review_builds_actions_and_plan_once(monkeypatch):
    """周复盘：补抽竞品（这里桩掉）→ 来源/理由缺口行动 → 本周没有计划才生成；再跑一次不重复生成。"""
    import geo.content.generate as G
    import geo.evaluation.competitors as C
    import geo.publish.package as P
    from geo.scheduler.runner import weekly_review
    from geo.storage.models import ContentPlan

    def refresh(s, sub, gw, max_new=40, *, checkpoint):
        assert checkpoint is True and max_new == 40
        return 0

    monkeypatch.setattr(C, "refresh", refresh)

    def fake_draft(s, gw, act, sub):  # 起草（桩）：建内容任务并标“通过检查”
        it = ContentItem(subject_id=sub.id, action_id=act.id, kind="faq", brief={}, status="ready")
        s.add(it)
        s.flush()
        return it

    packed = []
    monkeypatch.setattr(G, "draft_content", fake_draft)
    monkeypatch.setattr(
        P, "save_package", lambda s, gw, item, ch: packed.append(ch) or {"ok": True}
    )
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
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
        r1 = weekly_review(s, sub, gw=None)
        assert r1["plan"]["status"] == "created" and r1["plan"]["items"] >= 1
        assert "created" in r1["source_actions"] and "created" in r1["factor_actions"]
        d1 = r1["drafts"]
        assert d1 and len(d1) <= 3 and all(d["status"] == "ready" for d in d1)
        assert all(d.get("package_ok") for d in d1) and len(packed) == len(
            d1
        )  # 图文包已生成（不发布）
        r2 = weekly_review(s, sub, gw=None)
        assert r2["plan"]["status"] == "exists"
        assert all(d["status"] == "exists" for d in r2["drafts"])  # 不重复起草
        assert s.query(ContentPlan).filter_by(subject_id=sub.id, status="active").count() == 1


def test_standard_schedules_idempotent(monkeypatch):
    from fastapi.testclient import TestClient

    from geo.api.app import app
    from geo.storage.models import Schedule

    monkeypatch.setenv("GEO_RETEST_API_BASELINE", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        sid = str(sub.id)
    c = TestClient(app)
    r1 = c.post(f"/api/subjects/{sid}/schedules/standard").json()
    assert {x["kind"] for x in r1["created"]} == {"monitor", "review", "audit"}
    r2 = c.post(f"/api/subjects/{sid}/schedules/standard").json()
    assert r2["created"] == [] and len(r2["skipped"]) == 3
    with session_scope() as s:
        mon = s.query(Schedule).filter_by(kind="monitor").one()
        assert mon.params["surfaces"] == ["deepseek_api"] and mon.params["rotate"] is True
        assert mon.interval_minutes == 1440
    assert (
        c.post(
            f"/api/subjects/{sid}/schedules", json={"kind": "review", "interval_minutes": 60}
        ).status_code
        == 422
    )


def test_weekly_review_skips_drafting_without_secondary_accounts(monkeypatch):
    import geo.evaluation.competitors as C
    from geo.scheduler.runner import weekly_review

    def refresh(s, sub, gw, max_new=40, *, checkpoint):
        assert checkpoint is True and max_new == 40
        return 0

    monkeypatch.setattr(C, "refresh", refresh)
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        r = weekly_review(s, sub, gw=None)
        assert r["plan"]["status"] == "created"
        assert isinstance(r["drafts"], str) and r["drafts"].startswith("skipped")
        assert s.query(ContentItem).filter_by(subject_id=sub.id).count() == 0


def test_baseline_budget_exhausted_resumes_next_day(monkeypatch):
    from geo.model_gateway.usage import BudgetExceeded
    from geo.observations.retest import start_baseline_run
    from geo.planning.loop import pending_baselines, process_due_retests

    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    with session_scope() as s:
        sub, run, _cfg = _world(s)
        revs = [str(p.prompt_revision_id) for p in s.query(PlannedSample).filter_by(run_id=run.id)][
            :2
        ]
        base = start_baseline_run(s, sub, revs)
        s.commit()

        def broke(s2, r, gw, sub2):
            r.status = "partial"  # run_all_surfaces 收口后再抛出
            s2.commit()
            raise BudgetExceeded("daily budget")

        process_due_retests(s, gw=object(), sample=broke)
        s.refresh(base)
        assert base.status == "planned" and base.snapshot.get("retry_after")
        assert pending_baselines(s) == []  # 今天不再重试
        later = datetime.now(UTC) + timedelta(days=2)
        assert pending_baselines(s, now=later) == [base]


def test_api_monitor_not_created_or_run_without_key(monkeypatch):
    """回归场景 O3/P6：缺 Key 时 API 监测计划不能建出来显示“启用”；已有的计划如实标不可用、到点跳过。"""
    from fastapi.testclient import TestClient

    from geo.api.app import app
    from geo.scheduler.runner import dispatch
    from geo.storage.models import Schedule, ScheduleFire

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        sid = str(sub.id)
    c = TestClient(app)
    body = {
        "kind": "monitor",
        "interval_minutes": 1440,
        "surfaces": ["deepseek_api"],
        "rotate": True,
    }
    r = c.post(f"/api/subjects/{sid}/schedules", json=body)
    assert r.status_code == 422 and "平台不可用" in r.text
    # 有 Key 时建好，之后 Key 被删：列表标不可用；标准节奏说明“已有但不可用”；到点跳过不建运行
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    assert c.post(f"/api/subjects/{sid}/schedules", json=body).status_code == 200
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    rows = c.get(f"/api/subjects/{sid}/schedules").json()
    assert rows[0]["unavailable"] and "DEEPSEEK_API_KEY" in rows[0]["unavailable"][0]["reason"]
    std = c.post(f"/api/subjects/{sid}/schedules/standard").json()
    mon = next(x for x in std["skipped"] if x["kind"] == "monitor")
    assert "已有同类计划" in mon["reason"] and "Key 未配置" in mon["reason"]
    with session_scope() as s:
        sc = s.query(Schedule).filter_by(kind="monitor").one()
        n_runs = s.query(Run).count()
        out = dispatch(sc, ScheduleFire(schedule_id=sc.id))
        assert out["skipped"] is True and out["unavailable"][0]["surface"] == "deepseek_api"
        assert s.query(Run).count() == n_runs


def test_publish_api_prechecks_target_and_gate_synchronously():
    """回归 P0/P1：发布接口对只读/未启用目标、没过门槛的内容同步 422，不建任务；任务键带目标。"""
    from fastapi.testclient import TestClient

    from geo.api import product as P
    from geo.api.app import app

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        it = ContentItem(subject_id=sub.id, action_id=None, status="ready", current_version=1)
        s.add(it)
        s.flush()
        ver = ContentVersion(
            item_id=it.id,
            version=1,
            title="t",
            body_html="<p>x</p>",
            check_report={"final_ok": True, "editor_review": {"ok": False, "avg": 3.17}},
            content_origin="ai_generated",
        )
        s.add(ver)
        cid = str(it.id)
    c = TestClient(app)
    r = c.post(f"/api/content/{cid}/publish", json={"target": "test_cms"})
    assert r.status_code == 422 and "quality_gate_failed" in r.text
    for tgt in ("subject_official", "baijiahao_agent"):
        r = c.post(f"/api/content/{cid}/publish", json={"target": tgt})
        assert r.status_code == 422 and "已拒绝写入" in r.text
    assert not [k for k in P._jobs if k.startswith(f"publish:{cid}")]
    rows = c.get(f"/api/subjects/{sub.id}/content").json()["items"]
    assert rows[0]["publish_block"].startswith("quality_gate_failed")


def test_todo_lists_only_human_tasks_from_real_state(monkeypatch):
    """“需要人做的事”：缺 Key、账号受限、没有副账号、可发布内容待人发布并登记链接；发布登记后该项消失。"""
    from geo.ops.todo import todos
    from geo.platforms import pacing
    from geo.storage.models import Publication

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        keys = {t["key"]: t for t in todos(s, sub)["items"]}
        assert keys["key:deepseek_api"]["level"] == "blocker"
        assert keys["no_accounts"]["who"] == "负责人"
        assert "no_runs" not in keys and not any(k.startswith("publish:") for k in keys)
        pacing.hold("qwen", "平台提示：账号存在违规行为")
        try:
            assert todos(s, sub)["items"][0]["key"] in ("hold:qwen", "key:deepseek_api")
            assert "hold:qwen" in {t["key"] for t in todos(s, sub)["items"]}
        finally:
            pacing.release_hold("qwen", "test")
        act = s.scalars(select(Action)).first() or None
        it = ContentItem(
            subject_id=sub.id,
            action_id=act.id if act else None,
            status="ready",
            current_version=1,
            brief={},
        )
        s.add(it)
        s.flush()
        s.add(
            ContentVersion(
                item_id=it.id,
                version=1,
                title="选录音棚先看这三点",
                body_html="<p>x</p>",
                meta_description="",
                claims=[],
                check_report=GATE_OK,
                content_origin="ai_generated",
            )
        )
        bad = ContentItem(subject_id=sub.id, status="ready", current_version=1, brief={})
        s.add(bad)
        s.flush()
        s.add(
            ContentVersion(
                item_id=bad.id,
                version=1,
                title="门槛没过",
                body_html="<p>x</p>",
                meta_description="",
                claims=[],
                check_report={},
                content_origin="ai_generated",
            )
        )
        s.flush()
        keys = {t["key"] for t in todos(s, sub)["items"]}
        assert f"publish:{it.id}" in keys and f"publish:{bad.id}" not in keys
        s.add(
            Publication(
                item_id=it.id,
                target_key="baijiahao",
                slug="x",
                remote_state="published",
                verification="passed",
                remote_url="https://baijiahao.baidu.com/s?id=1",
            )
        )
        s.flush()
        assert f"publish:{it.id}" not in {t["key"] for t in todos(s, sub)["items"]}
        # 旧计划已归档（行动 superseded）的稿子不催发布，也不算“旧稿没审稿”
        old_act = Action(
            subject_id=sub.id,
            fingerprint=f"old-{uuid.uuid4().hex[:20]}",
            kind="publish_content",
            target="baijiahao",
            cluster="publish",
            title="旧计划行动",
            observation="o",
            judgment="j",
            done_criteria="d",
            status="superseded",
        )
        s.add(old_act)
        s.flush()
        arch = ContentItem(
            subject_id=sub.id, action_id=old_act.id, status="ready", current_version=1, brief={}
        )
        s.add(arch)
        s.flush()
        s.add(
            ContentVersion(
                item_id=arch.id,
                version=1,
                title="旧计划稿",
                body_html="<p>x</p>",
                meta_description="",
                claims=[],
                check_report=GATE_OK,
                content_origin="ai_generated",
            )
        )
        s.flush()
        assert f"publish:{arch.id}" not in {t["key"] for t in todos(s, sub)["items"]}


def test_todo_flags_missing_baseline_for_current_question_set(monkeypatch):
    """问题集重建后当前问题集没有可判读样本 → “给当前问题集做一次基线采样”（卡住闭环）；有样本就不出现。"""
    from geo.ops.todo import todos

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr("geo.planning.service.current_question_data_ready", lambda s, sub: False)
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        t = {x["key"]: x for x in todos(s, sub)["items"]}["no_current_baseline"]
        assert t["level"] == "blocker" and "白天" in t["why"]
        monkeypatch.setattr("geo.planning.service.current_question_data_ready", lambda s, sub: True)
        assert "no_current_baseline" not in {x["key"] for x in todos(s, sub)["items"]}
        assert "standard_schedule" not in {
            x["key"] for x in todos(s, sub)["items"]
        }  # 没 Key 不提示
        # API 可用、但没有启用中的 API 监测计划 → 提示开标准节奏；建好后消失
        from geo.storage.models import Schedule

        monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
        assert "standard_schedule" in {x["key"] for x in todos(s, sub)["items"]}
        s.add(
            Schedule(
                subject_id=sub.id,
                kind="monitor",
                interval_minutes=1440,
                params={"surfaces": ["deepseek_api"], "n_queries": 8, "replicates": 1},
                enabled=True,
                next_at=datetime.now(UTC),
            )
        )
        s.flush()
        assert "standard_schedule" not in {x["key"] for x in todos(s, sub)["items"]}


def test_publication_trace_finds_post_in_later_ai_sources():
    """发布后追踪：发布之后的有效样本里，展示来源出现这篇（手机版链接也算）→ 已被 AI 引用；
    发布之前的样本不算；引用没抓全的回答单列为无法判断。测试目标不追踪。"""
    from geo.learning.trace import trace
    from geo.storage.models import Publication

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        it = ContentItem(subject_id=sub.id, status="published", current_version=1, brief={})
        s.add(it)
        s.flush()
        s.add(
            ContentVersion(
                item_id=it.id,
                version=1,
                title="选录音棚先看这三点",
                body_html="<p>x</p>",
                meta_description="",
                claims=[],
                check_report=GATE_OK,
                content_origin="ai_generated",
            )
        )
        now = datetime.now(UTC)
        pub = Publication(
            item_id=it.id,
            target_key="baijiahao",
            slug="x",
            remote_state="published",
            verification="passed",
            published_version=1,
            verified_at=now - timedelta(hours=1),
            remote_url="https://baijiahao.baidu.com/s?id=1790000000001&wfr=spider",
        )
        s.add(pub)
        ats = s.query(SampleAttempt).filter_by(is_valid=True).order_by(SampleAttempt.id).all()
        assert len(ats) >= 3
        before = ats[0]  # 发布前的样本：即使引用了也不算
        before.started_at = now - timedelta(days=1)
        before.citations = [
            {"url": "http://baijiahao.baidu.com/s?id=1790000000001", "kind": "displayed_citation"}
        ]
        for a in ats[1:]:
            a.started_at = now
            a.citations_complete = True
            a.citations = [{"url": "https://www.douyin.com/note/1", "kind": "displayed_citation"}]
        ats[1].citations = [
            {
                "url": "https://baijiahao.baidu.com/s?wfr=spider&id=1790000000001&for=pc",
                "kind": "displayed_citation",
            }
        ]
        ats[2].citations_complete = False
        s.flush()
        tr = trace(s, pub)
        assert tr["cited"] and tr["answers_cited"] == 1 and tr["match"] == "id"
        assert tr["checked_incomplete"] == 1 and tr["checked_complete"] == len(ats) - 2
        test_pub = Publication(
            item_id=it.id,
            target_key="test_cms",
            slug="y",
            remote_state="published",
            remote_url="http://127.0.0.1:8100/a/y",
        )
        s.add(test_pub)
        s.flush()
        assert trace(s, test_pub)["skipped"] == "not_a_live_publication"


def test_retrieval_track_finds_own_links_counts_failures_as_unknown_and_respects_caps(monkeypatch):
    """检索轨道：候选里出现我方发布（手机版链接也算同一篇）和官网 → 记录排名；429 按返回退避一次；
    失败的查询记 unknown 不算没搜到；只有成功且有结果才记一次计费；每日次数上限到了就停；Key 没配就跳过。"""
    import httpx

    from geo.model_gateway import usage
    from geo.retrieval import search as R
    from geo.storage.models import ModelUsage, Publication

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("GEO_RETRIEVAL_BACKOFF", "0")
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert (
            req.url.path == "/v1/tools/search" and req.headers["Authorization"] == "Bearer test-key"
        )
        assert len(body["query"]) <= 128 and "localization" not in body  # 不伪造定位
        calls.append(body["query"])
        n = len(calls)
        if n == 1:
            res = [
                {
                    "url": f"https://mp.weixin.qq.com/s/a{i}",
                    "title": "t",
                    "authority": 1,
                    "rerank_score": 1.2,
                }
                for i in range(2)
            ]
            res.append(
                {
                    "url": "https://baijiahao.baidu.com/s?id=1790000000001&wfr=spider&for=pc",
                    "title": "我们的",
                }
            )
            res.append({"url": "https://studio.example/services", "title": "官网"})
            return httpx.Response(200, json={"results": res})
        if n == 2:
            return httpx.Response(429, json={"error": {"message": "rate limit"}})
        if n == 3:
            return httpx.Response(
                200, json={"results": [{"url": "https://www.zhihu.com/question/1/answer/2"}]}
            )
        if n == 4:
            return httpx.Response(500, json={"error": {"message": "boom"}})
        return httpx.Response(200, json={"results": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with engine().begin() as c:  # 用量账本不随对象清空：只清本用例用到的检索记账
        c.execute(text("DELETE FROM model_usage WHERE purpose = 'retrieval'"))
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        it = ContentItem(subject_id=sub.id, status="published", current_version=1, brief={})
        s.add(it)
        s.flush()
        pub = Publication(
            item_id=it.id,
            target_key="baijiahao",
            slug="x",
            remote_state="published",
            verification="passed",
            remote_url="https://baijiahao.baidu.com/s?id=1790000000001",
        )
        s.add(pub)
        s.flush()
        out = R.check_subject(s, sub, client=client, limit=4)
        assert out["families"] == {"eligible_n": 4, "known_n": 3, "unknown_n": 1, "positive_n": 1}
        assert out["own_rate"] == round(1 / 3, 3)
        first = out["by_family"][0]
        assert first["best_own_rank"] == 3 and {o["kind"] for o in first["own"]} == {
            "publication",
            "website",
        }
        assert out["publications"][str(pub.id)] == {"families": 1, "best_rank": 3}
        assert any(x["site"] == "wechat" and x["channel"] == "wechat" for x in out["top_sites"])
        assert [r["status"] for r in out["by_family"]].count("failed") == 1
        # 计费：只记成功且有结果的（第 1、3 次）；429 重试和 500、空结果不记
        billed = s.query(ModelUsage).filter_by(purpose="retrieval").count()
        assert billed == 2 and len(calls) == 5
        # 每日次数上限
        monkeypatch.setattr(usage, "limits", lambda: {"daily_search_calls": 2})
        out2 = R.check_subject(s, sub, client=client, limit=4)
        assert "上限" in out2["stopped"] and len(calls) == 5
        monkeypatch.setattr(usage, "limits", dict)
        # 每周一次
        monkeypatch.setenv("GEO_RETRIEVAL_WEEKLY", "1")
        assert R.weekly(s, sub, client=client)["status"] == "skipped"
        monkeypatch.delenv("DEEPSEEK_API_KEY")
        assert R.check_subject(s, sub, client=client)["status"] == "skipped"


def test_todo_surfaces_failed_schedules_legacy_drafts_and_stuck_publications(monkeypatch):
    """以前静默的问题进清单：定时任务上次失败（缺 Key → 负责人、卡住闭环）、旧稿无编辑审稿、发布没创建成功。
    Key 后来配好了：上次“缺 Key”的失败不再催（下次到点会正常跑）。"""
    from geo.ops.todo import todos
    from geo.storage.models import Publication, Schedule, ScheduleFire

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        sc = Schedule(
            subject_id=sub.id,
            kind="monitor",
            interval_minutes=1440,
            params={},
            enabled=True,
            next_at=datetime.now(UTC),
        )
        s.add(sc)
        s.flush()
        s.add(
            ScheduleFire(
                schedule_id=sc.id, scheduled_at=datetime.now(UTC) - timedelta(days=2), status="done"
            )
        )
        s.add(
            ScheduleFire(
                schedule_id=sc.id,
                scheduled_at=datetime.now(UTC) - timedelta(days=1),
                status="failed",
                result={"error": "SurfaceNotReady: 未配置 DEEPSEEK_API_KEY"},
            )
        )
        old = ContentItem(subject_id=sub.id, status="ready", current_version=1, brief={})
        s.add(old)
        s.flush()
        s.add(
            ContentVersion(
                item_id=old.id,
                version=1,
                title="旧稿",
                body_html="<p>x</p>",
                meta_description="",
                claims=[],
                check_report={"final_ok": True},
                content_origin="ai_generated",
            )
        )
        s.add(
            Publication(
                item_id=old.id, target_key="baijiahao_agent", slug="o", remote_state="not_created"
            )
        )
        s.flush()
        items = {t["key"]: t for t in todos(s, sub)["items"]}
        f = items[f"schedule_failed:{sc.id}"]
        assert f["level"] == "blocker" and f["who"] == "负责人" and "DEEPSEEK_API_KEY" in f["why"]
        assert items["legacy_drafts"]["title"].startswith("1 篇旧稿")
        assert any(k.startswith("not_created:") for k in items)
        monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
        assert f"schedule_failed:{sc.id}" not in {t["key"] for t in todos(s, sub)["items"]}
        monkeypatch.delenv("DEEPSEEK_API_KEY")
        sc.enabled = False  # 停用后不再提示
        s.flush()
        assert f"schedule_failed:{sc.id}" not in {t["key"] for t in todos(s, sub)["items"]}


def test_daily_digest_push_rules_and_secret_hygiene(monkeypatch):
    """每日待办推送：没配置不发；没到点不发；一天只检查一次；内容没变 3 天内不重发；失败如实记录；
    Webhook 地址（含密钥）不出现在返回、状态和作业列表里；钉钉加签。"""
    from datetime import datetime as dt

    import httpx

    from geo.jobs.product_jobs import all_jobs
    from geo.ops import notify as N

    with engine().begin() as c:
        c.execute(text("DELETE FROM product_job WHERE key LIKE 'state:%'"))
    monkeypatch.delenv("GEO_NOTIFY_WEBHOOK", raising=False)
    sent = []
    fail = {"on": False}

    def handler(req):
        sent.append((str(req.url), json.loads(req.content)))
        if fail["on"]:
            return httpx.Response(200, json={"errcode": 93000, "errmsg": "invalid webhook url"})
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    tz = datetime.now().astimezone().tzinfo
    day = lambda d, h=10: dt(2026, 12, d, h, 0, tzinfo=tz)
    with session_scope() as s:
        _world(s)
        assert N.maybe_send(s, day(15), client)["reason"] == "not_configured"
        secret_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=SECRET-KEY-123"
        monkeypatch.setenv("GEO_NOTIFY_WEBHOOK", secret_url)
        assert N.maybe_send(s, day(15, 7), client)["reason"] == "not_yet"
        r = N.maybe_send(s, day(15), client)
        assert r["status"] == "sent" and r["kind"] == "wecom" and r["n"] > 0
        body = sent[-1][1]
        assert body["msgtype"] == "markdown" and "需要人做的事" in body["markdown"]["content"]
        assert "登记至少一个可用的副账号" in body["markdown"]["content"]
        assert N.maybe_send(s, day(15, 18), client)["reason"] == "checked_today"
        assert N.maybe_send(s, day(16), client)["reason"] == "unchanged"
        assert N.maybe_send(s, day(18), client)["status"] == "sent"  # 3 天后同样内容再提醒一次
        fail["on"] = True
        r = N.maybe_send(s, day(22), client)
        assert r["status"] == "failed" and "93000" in r["error"]
        state = N.last_state(s)
        blob = json.dumps(state, ensure_ascii=False) + json.dumps(r, ensure_ascii=False)
        assert "SECRET-KEY-123" not in blob and "qyapi" not in blob
    assert not [k for k in all_jobs() if k.startswith("state:")]
    # 钉钉：markdown + 加签（timestamp、sign 追加到地址上）
    monkeypatch.setenv("GEO_NOTIFY_WEBHOOK", "https://oapi.dingtalk.com/robot/send?access_token=T")
    monkeypatch.setenv("GEO_NOTIFY_SECRET", "SEC")
    fail["on"] = False
    assert N.send("GEO 测试", client)["ok"]
    url, body = sent[-1]
    assert "timestamp=" in url and "sign=" in url and body["msgtype"] == "markdown"
    monkeypatch.setenv("GEO_NOTIFY_WEBHOOK", "https://open.feishu.cn/open-apis/bot/v2/hook/x")
    assert N.send("**GEO** 测试", client)["ok"] and sent[-1][1] == {
        "msg_type": "text",
        "content": {"text": "GEO 测试"},
    }
    monkeypatch.setenv("GEO_NOTIFY_WEBHOOK", "https://evil.example.com/hook")
    assert not N.send("x", client)["ok"]  # 只发到三家机器人地址


def test_recent_runs_excludes_retest_purposes_from_routine_stats():
    """2026-12-15 实跑发现：d0/复测 run 不应进来源归因与排期统计（只用于效果对比）。"""
    from geo.planning.attribution import recent_runs

    with session_scope() as s:
        sub, run, _cfg = _world(s)
        mb = Run(
            subject_id=sub.id,
            query_set_id=run.query_set_id,
            purpose="retest_base",
            replicates=3,
            snapshot=run.snapshot,
            status="done",
            data_origin="live",
        )
        rt = Run(
            subject_id=sub.id,
            query_set_id=run.query_set_id,
            purpose="retest",
            replicates=3,
            snapshot=run.snapshot,
            status="done",
            data_origin="live",
        )
        s.add_all([mb, rt])
        s.flush()
        ids = {r.id for r in recent_runs(s, sub)}
        assert run.id in ids
        assert mb.id not in ids and rt.id not in ids
