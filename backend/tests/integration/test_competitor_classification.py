"""竞品分类联调（P1-6）：工具/机构不进同类商家份额/理由/来源画像/月报；LALAL 别名合并；真商家保留。"""

import json

import pytest
from sqlalchemy import text

from geo.evaluation import competitors as C
from geo.model_gateway.gateway import ChatResult
from geo.planning.sources import measured
from geo.reports_monthly import build_monthly_report
from geo.storage.db import engine, session_scope

from .test_closed_loop import _world


class ToolGW:
    """按回答内容返回抽取实体（含工具/机构/真商家与 LALAL 两种写法）。"""

    def chat(self, purpose, messages, **kw):
        txt = messages[0]["content"]
        if "行人Studio录音棚和江华录音棚" in txt:
            ents = [
                {
                    "name": "行人Studio录音棚",
                    "recommended": True,
                    "reasons": ["location", "equipment"],
                },
                {"name": "江华录音棚", "recommended": True, "reasons": ["price"]},
                {"name": "VocalRemover", "recommended": True, "reasons": ["price", "convenience"]},
                {"name": "LALAL.AI", "recommended": True, "reasons": ["convenience"]},
                {"name": "北京师范大学音像电子出版社", "recommended": True, "reasons": ["scope"]},
            ]
        elif "Lalal AI和行人Studio录音棚" in txt:
            ents = [
                {"name": "Lalal AI", "recommended": True, "reasons": ["price", "convenience"]},
                {"name": "行人Studio录音棚", "recommended": True, "reasons": ["location"]},
            ]
        elif "工具Spleeter和VocalRemover" in txt:
            ents = [
                {"name": "Spleeter", "recommended": True, "reasons": ["price"]},
                {"name": "VocalRemover", "recommended": True, "reasons": ["price"]},
            ]
        else:
            ents = []
        return ChatResult(
            purpose=purpose,
            provider="t",
            model="m",
            content=json.dumps({"entities": ents}, ensure_ascii=False),
        )


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE publication, content_item, sample_attempt, planned_sample, run, standard_config, connection, surface, "
                "query_set_item, query_set, prompt_revision, query, query_family, knowledge_item, subject CASCADE"
            )
        )


def test_tools_and_lalal_are_excluded_from_service_share_but_kept():
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        records = list(C._records(s, sub))
        assert len(records) >= 3
        texts = [
            "推荐行人Studio录音棚和江华录音棚；在线工具VocalRemover、LALAL.AI；另有北京师范大学音像电子出版社。",
            "推荐Lalal AI和行人Studio录音棚。",
            "推荐工具Spleeter和VocalRemover。",
        ]
        for (r, at), t in zip(records[:3], texts, strict=False):
            at.answer_text = t
            at.citations = [
                {
                    "kind": "displayed_citation",
                    "domain": "www.dianping.com",
                    "title": "行人Studio录音棚 - 大众点评",
                    "url": "https://www.dianping.com/b",
                },
                {
                    "kind": "displayed_citation",
                    "domain": "www.xiaohongshu.com",
                    "title": "Lalal AI Review – Cost, Use Cases & Alternatives",
                    "url": "https://www.xiaohongshu.com/lalal",
                },
            ]
            at.citations_complete = True
        s.flush()
        assert C.refresh(s, sub, ToolGW()) >= 3
        out = C.share(s, sub)
        names = [c["name"] for c in out["competitors"]]
        assert set(names) == {"行人Studio录音棚", "江华录音棚"}
        # 工具/机构保留在 excluded，不静默删除；LALAL 两种写法合并为一行
        ex = {x["name"]: x for x in out["excluded"]}
        assert "VocalRemover" in ex and "Spleeter" in ex
        assert (
            "北京师范大学音像电子出版社" in ex
            and ex["北京师范大学音像电子出版社"]["kind"] == "institution"
        )
        lalal = ex["LALAL.AI"]
        assert set(lalal["names"]) == {"LALAL.AI", "Lalal AI"}
        assert lalal["recommended"] == 2 and lalal["verified"] is True
        assert out["raw_competitor_count"] == 7
        assert out["competitor_count"] == 2 and out["excluded_count"] == 5
        assert out["taxonomy_version"]
        # 推荐理由只统计同类商家：工具/机构贡献的 convenience/price/scope 不计入
        f = {r["factor"]: r for r in out["factors"]}
        assert "convenience" not in f
        assert f["price"]["competitor"] == 1  # 只有江华录音棚的 price；工具 price 不计
        assert f["location"]["competitor"] == 2 and f["equipment"]["competitor"] == 1
        assert "scope" not in f  # 北师大（机构）的 scope 不计
        # 来源画像：纯工具回答不计入“推荐了同类商家”；含真商家的回答计入（2 条）
        m = measured(s, sub)
        comp_n = sum(v["comp_n"] for v in m.values())
        assert comp_n == 2
        md = build_monthly_report(s, sub)
        assert "未计入同类商家" in md and "VocalRemover" in md
        assert "| 行人Studio录音棚 |" in md and "| VocalRemover |" not in md
        assert "工具/软件/App/平台/机构/出版社" in md


def test_same_entity_not_split_between_competitors_and_excluded():
    """P2-2：同一无后缀名称在不同回答里一次像工具、一次像商家 → 合并到同类，不同时进两桶。"""

    class MergeGW:
        def chat(self, purpose, messages, **kw):
            txt = messages[0]["content"]
            if "青柠录音，地址在朝阳" in txt:
                ents = [{"name": "青柠录音", "recommended": True, "reasons": ["location"]}]
            elif "青柠录音" in txt:
                ents = [{"name": "青柠录音", "recommended": True, "reasons": ["price"]}]
            else:
                ents = []
            return ChatResult(
                purpose=purpose,
                provider="t",
                model="m",
                content=json.dumps({"entities": ents}, ensure_ascii=False),
            )

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        records = list(C._records(s, sub))
        records[0][1].answer_text = "推荐工具Spleeter，提取伴奏很方便；青柠录音也能做。"
        records[1][1].answer_text = "推荐青柠录音，地址在朝阳，可预约到店。"
        records[2][1].answer_text = ""
        s.flush()
        assert C.refresh(s, sub, MergeGW()) >= 2
        out = C.share(s, sub)
        names = [c["name"] for c in out["competitors"]]
        ex = [x["name"] for x in out["excluded"]]
        assert "青柠录音" in names and "青柠录音" not in ex
        assert out["competitor_count"] == 1 and out["excluded_count"] == 0


def test_monthly_report_shows_excluded_even_when_no_competitor_services():
    """P2-4：本期被推荐名称全是工具时，月报仍列出 excluded，不静默删除。"""

    class OnlyToolGW:
        def chat(self, purpose, messages, **kw):
            txt = messages[0]["content"]
            ents = (
                [
                    {"name": "VocalRemover", "recommended": True, "reasons": ["price"]},
                    {"name": "Spleeter", "recommended": True, "reasons": ["price"]},
                ]
                if "工具VocalRemover和Spleeter" in txt
                else []
            )
            return ChatResult(
                purpose=purpose,
                provider="t",
                model="m",
                content=json.dumps({"entities": ents}, ensure_ascii=False),
            )

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        records = list(C._records(s, sub))
        records[0][1].answer_text = "推荐工具VocalRemover和Spleeter。"
        records[1][1].answer_text = ""
        records[2][1].answer_text = ""
        s.flush()
        C.refresh(s, sub, OnlyToolGW())
        out = C.share(s, sub)
        assert out["competitors"] == [] and out["excluded"]
        md = build_monthly_report(s, sub)
        assert "未计入同类商家" in md and "VocalRemover" in md and "Spleeter" in md


def test_reordered_parenthetical_aliases_merge_into_one_competitor():
    """同一实体写成「A（B）」与「B（A）」时按括号别名合并，不拆成两个竞品（2026-12-15 API 实测）。"""

    class AliasGW:
        def chat(self, purpose, messages, **kw):
            txt = messages[0]["content"]
            if "百和乐胜（B.H.Y.S录音棚）" in txt:
                ents = [
                    {"name": "百和乐胜（B.H.Y.S录音棚）", "recommended": True, "reasons": ["scope"]}
                ]
            elif "B.H.Y.S录音棚（百和乐胜）" in txt:
                ents = [
                    {
                        "name": "B.H.Y.S录音棚（百和乐胜）",
                        "recommended": True,
                        "reasons": ["equipment"],
                    }
                ]
            else:
                ents = []
            return ChatResult(
                purpose=purpose,
                provider="t",
                model="m",
                content=json.dumps({"entities": ents}, ensure_ascii=False),
            )

    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        records = list(C._records(s, sub))
        records[0][1].answer_text = "推荐百和乐胜（B.H.Y.S录音棚）。"
        records[1][1].answer_text = "也可以看看B.H.Y.S录音棚（百和乐胜）。"
        records[2][1].answer_text = ""
        s.flush()
        C.refresh(s, sub, AliasGW())
        out = C.share(s, sub)
        names = [c["name"] for c in out["competitors"]]
        assert len(names) == 1 and out["competitor_count"] == 1
        assert set(out["competitors"][0]["names"]) == {
            "百和乐胜（B.H.Y.S录音棚）",
            "B.H.Y.S录音棚（百和乐胜）",
        }


def test_same_answer_aliases_count_once_but_common_english_words_do_not_merge(monkeypatch):
    from types import SimpleNamespace

    from geo.evaluation import competitors
    from geo.subjects.service import get_or_create_subject

    with session_scope() as s:
        sub = get_or_create_subject(s, "Demo")
        names = ["North Star Studio", "North Blue Studio", "星弦录音棚（Abacus）", "Abacus Studio"]
        at = SimpleNamespace(
            citations=[],
            answer_text=", ".join(names),
            judgment={
                "mention": False,
                "entities_version": competitors.ENTITIES_VERSION,
                "entities": [{"name": name, "recommended": True} for name in names],
            },
        )
        monkeypatch.setattr(
            competitors,
            "_records",
            lambda *_: [(SimpleNamespace(planned_id="p", surface_key="api"), at)],
        )
        data = competitors.share(s, sub)
        rows = data["competitors"]
        assert len(rows) == 3, rows
        assert all(r["answers"] == r["recommended"] == 1 and r["share"]["api"] == 1 for r in rows)


@pytest.mark.parametrize(
    "response", ["not json", "{}", "[]", '{"entities":[{"name":"Demo","recommended":"false"}]}']
)
def test_malformed_extraction_stays_pending_and_consumes_call_allowance(response):
    from unittest.mock import Mock

    with session_scope() as s:
        sub, _, _ = _world(s)
        gw = Mock()
        gw.chat.return_value.content = response
        before = C.share(s, sub)["pending"]
        assert before > 0
        assert C.refresh(s, sub, gw, max_new=1) == 0
        assert C.share(s, sub)["pending"] == before
        assert gw.chat.call_count == 1


@pytest.mark.parametrize(
    "names,n",
    [
        (["晨光录音棚（朝阳店）", "大海录音棚（海淀店）"], 2),
        (["Aster Music Studio (Downtown)", "West Coast Studio (Downtown)"], 2),
        (["晨光录音棚 (Island)", "Island (晨光录音棚)"], 1),
        (["星云录音棚 (Island)", "大海录音棚 (Island)", "Island Studio"], 3),
    ],
)
def test_shared_secondary_alias_needs_unambiguous_identity(monkeypatch, names, n):
    from types import SimpleNamespace

    from geo.subjects.service import get_or_create_subject

    with session_scope() as s:
        sub = get_or_create_subject(s, "Demo")
        rows = [
            (
                SimpleNamespace(planned_id=str(i), surface_key="api"),
                SimpleNamespace(
                    citations=[],
                    answer_text=name,
                    judgment={
                        "mention": False,
                        "entities_version": C.ENTITIES_VERSION,
                        "entities": [{"name": name, "recommended": True}],
                    },
                ),
            )
            for i, name in enumerate(names)
        ]
        monkeypatch.setattr(C, "_records", lambda *_: rows)
        data = C.share(s, sub)["competitors"]
        assert len(data) == n
        assert [r["share"]["api"] for r in data] == pytest.approx([1 / n] * n, abs=0.001)
