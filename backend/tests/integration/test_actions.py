import pytest
from sqlalchemy import select, text

from geo.actions.service import actions_from_findings, upsert_action
from geo.seo.audit import Finding
from geo.storage.db import engine, session_scope
from geo.storage.models import Action
from geo.subjects.service import get_or_create_subject


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE action, sample_attempt, planned_sample, run, query_set_item, query_set, prompt_revision, "
                "query, query_family, knowledge_item, subject CASCADE"
            )
        )


def F(code, url, obs="x"):
    return Finding(code, "medium", url, obs, "why", {"k": 1})


def test_findings_become_actions_deduped_and_ranked():
    with session_scope() as s:
        sid = get_or_create_subject(s, "对象").id
        fs = [
            F("missing_title", "https://x.com/a"),
            F("missing_title", "https://x.com/b"),
            F("sitemap_xml_soft_404", "https://x.com/sitemap.xml"),
            F("unknown_code", "https://x.com/z"),
        ]
        r1 = actions_from_findings(s, sid, fs)
        assert r1 == {"created": 2, "updated": 0}  # 同类两页合并为一条；未知规则不生成模板行动
        r2 = actions_from_findings(s, sid, fs)  # 重跑诊断：不重复建任务
        assert r2 == {"created": 0, "updated": 2}
        acts = s.scalars(select(Action).order_by(Action.score.desc())).all()
        assert len(acts) == 2 and all(a.seen_count == 2 for a in acts)
        mt = next(a for a in acts if a.cluster == "missing_title")
        assert len(mt.evidence) == 2 and mt.effort["estimated"] is True  # 工时缺失用先验并标注
        assert acts[0].score >= acts[1].score


def test_done_action_not_rescored_by_rediscovery():
    with session_scope() as s:
        sid = get_or_create_subject(s, "对象").id
        kw = {
            "kind": "fix_meta",
            "target": "https://x.com/a",
            "cluster": "c",
            "title": "t",
            "observation": "o",
            "judgment": "j",
            "judgment_status": "hypothesis",
            "steps": ["s"],
            "done_criteria": "d",
            "evidence": [],
        }
        a, new = upsert_action(s, sid, B=0.5, G=0.5, C=0.5, U=0.5, **kw)
        assert new
        a.status, old_score = "done", a.score
        a2, new2 = upsert_action(s, sid, B=1, G=1, C=1, U=1, **kw)
        assert not new2 and a2.id == a.id and a2.score == old_score and a2.status == "done"


def test_findings_action_fingerprint_stable_when_page_count_changes():
    """同类发现页面数从 2 变 1，不应因 target 变化而重复建行动。"""
    with session_scope() as s:
        sid = get_or_create_subject(s, "对象").id
        r1 = actions_from_findings(
            s, sid, [F("missing_title", "https://x.com/a"), F("missing_title", "https://x.com/b")]
        )
        assert r1 == {"created": 1, "updated": 0}
        r2 = actions_from_findings(s, sid, [F("missing_title", "https://x.com/a")])
        assert r2 == {"created": 0, "updated": 1}
        acts = s.scalars(select(Action)).all()
        assert len(acts) == 1 and acts[0].target == "https://x.com"


def test_intent_dependent_findings_are_hypothesis_not_confirmed():
    """noindex/状态码是否符合预期取决于页面用途：未声明时必须先待验证，不能直接标已确认。"""
    with session_scope() as s:
        sid = get_or_create_subject(s, "对象").id
        actions_from_findings(
            s,
            sid,
            [
                Finding(
                    "unexpected_noindex",
                    "high",
                    "https://x.com/privacy",
                    "meta robots=noindex",
                    "页面被设为不索引，但预期可索引",
                    {"robots": "noindex"},
                    "确认是否有意",
                )
            ],
        )
        a = s.scalar(select(Action))
        assert a.judgment_status == "hypothesis" and "待验证" in a.judgment
