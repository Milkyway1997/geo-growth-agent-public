from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from geo.actions.service import upsert_action
from geo.learning.memory import MIN_N, learned_L, memory_summary
from geo.storage.db import engine, session_scope
from geo.storage.models import Action, EffectRecord, Retest
from geo.subjects.service import get_or_create_subject


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE effect_record, retest, action, publication, content_version, content_item, subject CASCADE"
            )
        )


def _mk_record(s, sub, act, room, imp, worsened=0, ch=None, btype="local_consumer"):
    rt = Retest(
        subject_id=sub.id,
        action_id=act.id,
        kind="immediate",
        status="done",
        due_at=datetime.now(UTC),
    )
    s.add(rt)
    s.flush()
    s.add(
        EffectRecord(
            retest_id=rt.id,
            subject_id=sub.id,
            business_type=btype,
            action_kind=act.kind,
            cluster=act.cluster,
            channel=ch,
            paired_known=room,
            room_to_improve=room,
            improved=imp,
            worsened=worsened,
            unknown_pairs=0,
        )
    )


def _act(s, sub, kind="other", cluster="content_gap", target="x"):
    a, _ = upsert_action(
        s,
        sub.id,
        kind=kind,
        target=target,
        cluster=cluster,
        title="t",
        observation="o",
        judgment="j",
        judgment_status="hypothesis",
        steps=[],
        done_criteria="d",
        evidence=[],
        B=0.6,
        G=0.6,
        C=0.6,
        U=0.6,
    )
    return a


def test_prior_when_no_history_and_estimated_flag():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x.com", "北京")
        a = _act(s, sub)
        assert (
            a.factors["L"] == 0.5
            and a.factors["L_estimated"] is True
            and a.factors["L_source"] == "prior"
        )


def test_learns_only_with_enough_samples_and_backs_off_levels():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x.com", "北京")
        a0 = _act(s, sub, cluster="content_gap", target="a")
        _mk_record(s, sub, a0, room=MIN_N - 1, imp=4)  # 不足 → 仍是先验
        s.flush()
        assert learned_L(s, "local_consumer", "other", "content_gap", None)["source"] == "prior"
        _mk_record(s, sub, a0, room=6, imp=1, ch="test_cms")  # 合计 room=10, imp=5
        s.flush()
        r = learned_L(s, "local_consumer", "other", "content_gap", "test_cms")
        # 渠道层 room=6≥5 先命中：(1+1)/(6+2)=0.25
        assert (
            r["source"] == "type+kind+cluster+channel"
            and r["L"] == 0.5
            and r["L_estimated"] is False
        )
        r2 = learned_L(s, "local_consumer", "other", "content_gap", "other_channel")
        assert r2["source"] == "type+kind+cluster" and r2["L"] == round(
            0.5 + 0.5 * ((5 + 1) / (10 + 2) - 0.25), 3
        )
        # 其他对象类型回退到不分类型的层级
        r3 = learned_L(s, "b2b_service", "other", "content_gap", None)
        assert r3["source"] == "kind+cluster"
        # 新行动按学到的 L 打分，并说明依据
        b = _act(s, sub, cluster="content_gap", target="b")
        assert (
            b.factors["L_estimated"] is False
            and b.factors["L_source"] == "type+kind+cluster"
            and b.factors["L"] == round(0.5 + 0.5 * (0.5 - 0.25), 3)
        )
        assert b.factors["L_basis"]["room_to_improve"] == 10
        summ = memory_summary(s, sub.id)
        assert summ["total_records"] == 2 and any(g["enough"] for g in summ["groups"])
        assert s.query(Action).count() == 2


def test_paired_outcomes_counts_only_pairs_known_on_both_sides(monkeypatch):
    import uuid
    from types import SimpleNamespace as NS

    from geo.learning import memory as M
    from geo.observations import executor as E

    pr = {k: uuid.uuid4() for k in "abcde"}
    plan = {}

    def rec(letter, mention, brand=False):
        pid = str(uuid.uuid4())
        plan[pid] = pr[letter]
        return NS(
            planned_id=pid,
            intent_group="brand" if brand else "recommendation",
            mention=mention,
            surface_key="qwen_web",
        )

    base = [
        rec("a", False),
        rec("b", True),
        rec("c", None),
        rec("d", False),
        rec("e", False, brand=True),
    ]
    ret = [
        rec("a", True),
        rec("b", False),
        rec("c", True),
        rec("d", None),
        rec("e", True, brand=True),
    ]
    seq = iter([base, ret])
    monkeypatch.setattr(E, "sample_records", lambda s, run: next(seq))
    from geo.observations import retest as RT

    monkeypatch.setattr(RT, "run_surface_keys", lambda s, run: ["qwen_web"])

    class FakeS:
        def get(self, model, key):
            return (
                NS(prompt_revision_id=plan[str(key)]) if model.__name__ == "PlannedSample" else NS()
            )

    rt = NS(
        prompt_revision_ids=list(pr.values()), control_revision_ids=[], baseline_run_id=1, run_id=2
    )
    out = M.paired_outcomes(FakeS(), rt)
    # a: 未提及→提及（改善）；b: 提及→未提及（变差）；c、d 一侧未判读不计；e 是品牌题被排除（未配对→unknown）
    assert out == {
        "paired_known": 2,
        "room_to_improve": 1,
        "improved": 1,
        "worsened": 1,
        "unknown_pairs": 3,
        "control_room": 0,
        "control_improved": 0,
        "control_worsened": 0,
    }


def test_controlled_L_subtracts_measured_control_rate():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x.com", "北京")
        a0 = _act(s, sub, cluster="content_gap", target="a")
        for _ in range(
            2
        ):  # 处理组：10 个有改善空间的问题改善 8 个；对照组 10 个改善 7 个（自然漂移很大）
            rt = Retest(
                subject_id=sub.id,
                action_id=a0.id,
                kind="immediate",
                status="done",
                due_at=datetime.now(UTC),
            )
            s.add(rt)
            s.flush()
            s.add(
                EffectRecord(
                    retest_id=rt.id,
                    subject_id=sub.id,
                    business_type="local_consumer",
                    action_kind=a0.kind,
                    cluster=a0.cluster,
                    paired_known=5,
                    room_to_improve=5,
                    improved=4,
                    worsened=0,
                    unknown_pairs=0,
                    control_room=5,
                    control_improved=3,
                )
            )
        s.flush()
        r = learned_L(s, "local_consumer", "other", "content_gap", None)
        # 处理：(8+1)/(10+2)=0.75；对照：(6+1)/(10+2)=0.5833 → L=0.5+0.5*(0.75-0.5833)=0.5833
        assert (
            r["control"] == "measured"
            and r["treated_rate"] == 0.75
            and r["control_rate"] == 0.583
            and r["L"] == 0.583
        )
