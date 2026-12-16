import json

import pytest
from sqlalchemy import select, text

from geo.model_gateway.gateway import ChatResult
from geo.queries.service import build_recommendation, families_count
from geo.storage.db import engine, session_scope
from geo.storage.models import PromptRevision, QuerySetItem
from geo.subjects.service import get_or_create_subject

AREAS = [
    "丰台",
    "西城",
    "东城",
    "朝阳",
    "海淀",
    "大兴",
    "通州",
    "石景山",
    "昌平",
    "顺义",
    "房山",
    "亦庄",
]
NEEDS = [
    "婚礼歌曲",
    "公司年会合唱",
    "孩子比赛伴奏",
    "播客录制",
    "有声书配音",
    "原创单曲",
    "翻唱视频",
    "广告配音",
    "乐队小样",
    "毕业纪念歌",
    "生日礼物歌",
    "戏曲唱段",
]


class GW:
    """确定性候选来源（只测落库/版本逻辑；真实生成见 live）。"""

    def __init__(self, tag="a"):
        self.tag = tag

    def chat(self, purpose, messages, **kw):
        c = []
        for i in range(22):
            c.append(
                {
                    "keyword": f"供应商{i}",
                    "prompt": f"{self.tag}想在{AREAS[i % 12]}录{NEEDS[(i * 5) % 12]}，{['哪家棚', '有推荐的工作室吗', '找谁比较好'][i // 12]}{i}？",
                    "intent": "供应商比较",
                    "region": "北京",
                    "reason": "r",
                    "factors": {"B": 0.8, "I": 0.8},
                }
            )
        for i in range(12):
            c.append(
                {
                    "keyword": f"场景{i}",
                    "prompt": f"我们{self.tag}{i}类客户在北京想找录音服务商有推荐吗{i}？",
                    "intent": "场景采购",
                    "region": "北京",
                    "reason": "r",
                    "factors": {"B": 0.7},
                }
            )
        for i in range(8):
            c.append(
                {
                    "keyword": f"知识{i}",
                    "prompt": f"{self.tag}{i}选购时如何核实资质和交付范围{i}？",
                    "intent": "知识/信源",
                    "region": None,
                    "reason": "r",
                    "factors": {},
                }
            )
        for i in range(8):
            c.append(
                {
                    "keyword": f"品牌{i}",
                    "prompt": f"云弦谷{self.tag}{i}的服务地区和业务范围是什么{i}？",
                    "intent": "品牌核验",
                    "region": None,
                    "reason": "r",
                    "factors": {},
                }
            )
        return ChatResult(
            purpose=purpose, provider="t", model="m", content=json.dumps({"candidates": c})
        )


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE query_set_item, query_set, prompt_revision, query, query_family, knowledge_item, subject CASCADE"
            )
        )


def test_initial_30_then_refresh_keeps_fixed_changes_exploration():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x", "北京")
        v1 = build_recommendation(s, sub, GW("a"))
        items1 = s.scalars(select(QuerySetItem).where(QuerySetItem.query_set_id == v1.id)).all()
        fixed1 = {i.prompt_revision_id for i in items1 if i.panel == "fixed"}
        expl1 = {i.prompt_revision_id for i in items1 if i.panel == "exploration"}
        assert len(fixed1) == 24 and len(expl1) == 6 and v1.version == 1
        revs = {r.id: r for r in s.scalars(select(PromptRevision))}
        assert (
            sum(1 for i in items1 if i.panel == "fixed" and revs[i.prompt_revision_id] and True)
            == 24
        )
        fc = families_count(s, v1)
        assert fc["items"] == 30 and 1 <= fc["families"] <= 30
        v2 = build_recommendation(s, sub, GW("b"))
        items2 = s.scalars(select(QuerySetItem).where(QuerySetItem.query_set_id == v2.id)).all()
        fixed2 = {i.prompt_revision_id for i in items2 if i.panel == "fixed"}
        expl2 = {i.prompt_revision_id for i in items2 if i.panel == "exploration"}
        assert v2.version == 2 and fixed2 == fixed1  # 固定面板不被悄悄替换
        assert len(expl2) == 6 and expl2 != expl1


def test_refresh_rebuilds_fixed_panel_when_previous_version_has_none():
    """上一版固定面板为空（候选生成曾失败）时，刷新必须重建 24+6，而不是永远只有 6 条探索位。"""
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x", "北京")
        qs1 = build_recommendation(s, sub, GW())
        assert families_count(s, qs1)["items"] == 30
        s.query(QuerySetItem).filter_by(query_set_id=qs1.id, panel="fixed").delete()
        s.flush()
        qs2 = build_recommendation(s, sub, GW("b"))
        counts = families_count(s, qs2)
        assert counts["items"] == 30, counts
        fixed = s.query(QuerySetItem).filter_by(query_set_id=qs2.id, panel="fixed").count()
        exploration = (
            s.query(QuerySetItem).filter_by(query_set_id=qs2.id, panel="exploration").count()
        )
        assert fixed == 24 and exploration == 6


class ThinGW:
    """仿 回归场景 B：示例咖啡资料很少；首轮不给品牌核验题，且多题预设了资料里没有的业务细节。
    补缺口那轮（提示里带“本次只补充”）才给品牌题，且只写“示例”。"""

    def __init__(self):
        self.calls = []

    def chat(self, purpose, messages, **kw):
        p = messages[-1]["content"] if messages else ""
        self.calls.append(purpose)
        c = []
        if purpose != "planning":
            return ChatResult(purpose=purpose, provider="t", model="m", content='{"families": []}')
        if "知识/信源类 0 条" in p:  # 补缺口那轮（只补品牌）
            for i in range(8):
                c.append(
                    {
                        "keyword": f"品牌{i}",
                        "prompt": f"示例在丰台样本街{i}号附近的位置怎么走{i}？",
                        "intent": "品牌核验",
                        "reason": "r",
                        "factors": {},
                    }
                )
        else:
            for i in range(10):
                c.append(
                    {
                        "keyword": f"店{i}",
                        "prompt": f"丰台样本街附近第{i}家安静的咖啡店推荐{i}？",
                        "intent": "区域发现",
                        "region": "北京",
                        "reason": "r",
                        "factors": {"B": 0.9},
                    }
                )
            for i in range(10):
                c.append(
                    {
                        "keyword": f"外{i}",
                        "prompt": f"丰台能点外卖的咖啡店第{i}家有停车位吗推荐{i}？",
                        "intent": "场景采购",
                        "region": "北京",
                        "reason": "r",
                        "factors": {"B": 0.95},
                    }
                )
            for i in range(8):
                c.append(
                    {
                        "keyword": f"知{i}",
                        "prompt": f"挑选社区咖啡店时第{i}个要看什么{i}？",
                        "intent": "知识/信源",
                        "reason": "r",
                        "factors": {},
                    }
                )
        return ChatResult(
            purpose=purpose,
            provider="t",
            model="m",
            content=json.dumps({"candidates": c}, ensure_ascii=False),
        )


def test_thin_facts_brand_shortfall_round_grounded_fixed_and_hypothesis_labels():
    from geo.subjects.service import add_knowledge

    with session_scope() as s:
        sub = get_or_create_subject(s, "示例咖啡", None, "北京")
        add_knowledge(s, sub.id, "contact", "地址", "北京市丰台区样本街8号", "staff_import")
        gw = ThinGW()
        qs = build_recommendation(s, sub, gw)
        rows = s.execute(
            select(QuerySetItem.panel, PromptRevision.prompt, PromptRevision.reason)
            .join(PromptRevision, PromptRevision.id == QuerySetItem.prompt_revision_id)
            .where(QuerySetItem.query_set_id == qs.id)
        ).all()
        fixed = [r for r in rows if r.panel == "fixed"]
        expl = [r for r in rows if r.panel == "exploration"]
        # 品牌题只写“示例”也认；补缺口那轮生效
        assert sum(1 for r in fixed if "示例" in r.prompt) == 4  # 品牌核验配额 4（v3）
        # 固定面板不含资料里没有的“外卖/停车”
        assert not any("外卖" in r.prompt or "停车" in r.prompt for r in fixed)
        # 推荐类只有 10 条有依据：少 6 条（配额 16），如实写在 note，不凑数
        assert len(fixed) == 10 + 4 + 4 and "缺口" in qs.note and "资料少" in qs.note
        assert expl and all(r.reason.startswith("假设：") for r in expl)


def test_refresh_tops_up_partial_fixed_panel_without_replacing_existing():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x", "北京")
        qs1 = build_recommendation(s, sub, GW("a"))
        brand_items = (
            s.execute(
                select(QuerySetItem)
                .join(PromptRevision, PromptRevision.id == QuerySetItem.prompt_revision_id)
                .where(
                    QuerySetItem.query_set_id == qs1.id,
                    QuerySetItem.panel == "fixed",
                    PromptRevision.prompt.like("云弦谷%"),
                )
            )
            .scalars()
            .all()
        )
        for it in brand_items[:4]:
            s.delete(it)  # 模拟上一版品牌位缺 4 条
        s.flush()
        before = {
            i.prompt_revision_id
            for i in s.scalars(
                select(QuerySetItem).where(
                    QuerySetItem.query_set_id == qs1.id, QuerySetItem.panel == "fixed"
                )
            )
        }
        qs2 = build_recommendation(s, sub, GW("b"))
        after = {
            i.prompt_revision_id
            for i in s.scalars(
                select(QuerySetItem).where(
                    QuerySetItem.query_set_id == qs2.id, QuerySetItem.panel == "fixed"
                )
            )
        }
        assert before <= after and len(after) == 24 and "补齐固定位 4 条" in qs2.note


class ScenarioGW(GW):
    """同一批候选 + 两条“竞品场景”题；记录出题提示词。"""

    def __init__(self):
        super().__init__("s")
        self.prompts = []

    def chat(self, purpose, messages, **kw):
        self.prompts.append(messages[-1]["content"])
        r = super().chat(purpose, messages, **kw)
        body = json.loads(r.content)
        body["candidates"] += [
            {
                "keyword": "经验",
                "prompt": "想找录音师经验丰富的棚录首原创，丰台哪家合适？",
                "intent": "能力匹配",
                "region": "北京",
                "reason": "竞品场景：专业能力/团队经验，看我方是否被推荐",
                "factors": {"B": 0.8},
            },
            {
                "keyword": "设备",
                "prompt": "想找设备好一点的录音棚录人声，西城附近哪家合适？",
                "intent": "能力匹配",
                "region": "北京",
                "reason": "竞品场景：设备/环境，看我方是否被推荐",
                "factors": {"B": 0.8},
            },
        ]
        return ChatResult(
            purpose=purpose, provider="t", model="m", content=json.dumps(body, ensure_ascii=False)
        )


def test_competitor_scenarios_go_to_exploration_only(monkeypatch):
    import geo.evaluation.competitors as C

    monkeypatch.setattr(
        C,
        "scenario_factors",
        lambda s, sub, top=3: [
            {"factor": "expertise", "name": "专业能力/团队经验", "competitor": 19, "own": 0},
            {"factor": "equipment", "name": "设备/环境", "competitor": 7, "own": 1},
        ],
    )
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://x", "北京")
        gw = ScenarioGW()
        v = build_recommendation(s, sub, gw)
        assert any("专业能力/团队经验、设备/环境" in p for p in gw.prompts)  # 出题提示里带竞品理由
        items = s.scalars(select(QuerySetItem).where(QuerySetItem.query_set_id == v.id)).all()
        revs = {r.id: r for r in s.scalars(select(PromptRevision))}
        expl = [revs[i.prompt_revision_id].prompt for i in items if i.panel == "exploration"]
        fixed = [revs[i.prompt_revision_id].prompt for i in items if i.panel == "fixed"]
        scen = [p for p in expl if "经验丰富" in p or "设备好一点" in p]
        assert len(scen) == 2 and len(expl) == 6  # 竞品场景题进探索位，其余探索位照常
        assert not [p for p in fixed if "经验丰富" in p or "设备好一点" in p]  # 不进固定面板
        rep = sub.profile["last_recommend_report"]
        assert rep["competitor_scenarios"] == ["专业能力/团队经验", "设备/环境"]
        assert "竞品场景探索题 2 条" in v.note
