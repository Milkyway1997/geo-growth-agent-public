"""平台来源画像：实测按平台分开、先验收缩、缺席渠道→行动、计划按覆盖选渠道。"""

from sqlalchemy import select

from geo.planning.service import generate_plan
from geo.planning.sources import actions_from_profile, presence, priors, profile
from geo.storage.db import session_scope
from geo.storage.models import Action, ChannelListing

from .test_closed_loop import _world, clean  # noqa: F401  （clean 是 autouse fixture）


def _surface(p, key):
    return next(x for x in p["surfaces"] if x["surface"] == key)


def test_profile_separates_platforms_and_shrinks_to_prior():
    priors.cache_clear()
    with session_scope() as s:
        sub, _run, _cfg = _world(s, domains_fn=lambda i: ("www.douyin.com", "m.dianping.com"))
        p = profile(s, sub)
        qw = _surface(p, "qwen_web")
        assert qw["answers_measured"] > 0 and qw["answers_prior"] == 0
        top = [r["channel"] for r in qw["channels"][:2]]
        assert set(top) == {"douyin", "dianping"}
        # 透明口径：实际出现的回答数/总数、95% 区间、估计值里行业先验占比（回归场景）
        r0 = qw["channels"][0]
        assert r0["observed"][0] == r0["observed"][1] == qw["answers_measured"]
        assert r0["ci95"][0] <= r0["share"] <= r0["ci95"][1] and 0 <= r0["prior_part"] < 0.5
        unseen = [r for r in qw["channels"] if r["observed"][0] == 0]
        assert all(r["prior_part"] == 1.0 for r in unseen)  # 没出现过的渠道：估计全部来自先验
        # 千问实测里不出现 DeepSeek 的数据：DeepSeek 只有 可选先验
        ds = _surface(p, "deepseek_web")
        assert ds["answers_measured"] == 0 and ds["estimated"]
        if ds["answers_prior"]:
            assert {r["channel"] for r in ds["channels"][:4]} & {
                "map360",
                "dianhua",
                "weibo",
                "news",
            }
        # 只用登记过的事实判断在不在：未登记 = unknown
        g = {x["channel"]: x for x in p["gaps"]}
        assert g["douyin"]["status"] == "unknown"


def test_registered_listing_closes_gap_and_actions_are_deduplicated():
    priors.cache_clear()
    with session_scope() as s:
        sub, _run, _cfg = _world(s, domains_fn=lambda i: ("m.dianping.com", "www.douyin.com"))
        before = {g["channel"]: g["gap"] for g in profile(s, sub)["gaps"]}
        s.add(
            ChannelListing(
                subject_id=sub.id, channel_key="dianping", status="present", source="manual"
            )
        )
        s.flush()
        assert presence(s, sub)["dianping"]["listing"] == "present"
        after = {g["channel"]: g for g in profile(s, sub)["gaps"]}
        assert after["dianping"]["status"] == "present"
        assert after["dianping"]["gap"] < before["dianping"]
        r1 = actions_from_profile(s, sub)
        r2 = actions_from_profile(s, sub)
        assert r1["created"] >= 1 and r2["created"] == 0
        acts = s.scalars(select(Action).where(Action.cluster == "platform_source_gap")).all()
        assert acts and all(a.target != "dianping" for a in acts)  # 已在的渠道不出“补缺”行动
        assert all(a.judgment_status == "hypothesis" for a in acts)


def test_suggested_plan_uses_platform_coverage_when_no_accounts():
    priors.cache_clear()
    with session_scope() as s:
        sub, _run, _cfg = _world(s, domains_fn=lambda i: ("www.douyin.com",))
        cp = generate_plan(s, sub, week="2026-12-07")
        assert cp.basis["account_missing"] is True
        cov = cp.basis["platform_coverage"]
        assert cov and "douyin" in cov
        assert "douyin" in {i["channel"] for i in cp.items}


def test_competitor_cited_channels_raise_gap_and_platform_weights_split():
    """v2：推荐竞品的回答引用的渠道（我们不在）缺口加权；同一平台多轨道分摊该平台权重。"""
    from geo.evaluation.competitors import ENTITIES_VERSION
    from geo.storage.models import SampleAttempt

    priors.cache_clear()
    with session_scope() as s:
        sub, _run, _cfg = _world(s, domains_fn=lambda i: ("m.dianping.com", "www.douyin.com"))
        before = {g["channel"]: g for g in profile(s, sub)["gaps"]}
        assert before["dianping"]["competitor_with"] == 0
        for at in s.scalars(select(SampleAttempt)).all():
            at.judgment = {
                **(at.judgment or {}),
                "entities_version": ENTITIES_VERSION,
                "entities": [
                    {
                        "name": "博雅录音棚",
                        "key": "博雅",
                        "recommended": True,
                        "reasons": ["reviews"],
                    },
                    {"name": "云弦谷音乐工作室", "key": "云弦谷", "recommended": True},  # 我方不算
                ],
            }
        s.flush()
        p = profile(s, sub)
        after = {g["channel"]: g for g in p["gaps"]}
        n = _surface(p, "qwen_web")["answers_measured"]
        assert after["dianping"]["competitor_with"] == n
        assert after["dianping"]["gap"] > before["dianping"]["gap"]
        assert _surface(p, "qwen_web")["competitor_answers"] == n
        # 平台权重：每个有数据的平台合计相同；DeepSeek 网页先验与 API 轨道（若有）分摊同一份
        w: dict[str, float] = {}
        for x in p["surfaces"]:
            if "weight" in x:
                w[x["platform"]] = w.get(x["platform"], 0) + x["weight"]
        assert w and max(w.values()) - min(w.values()) < 0.01
        # 计划输入（planner-v2）：竞品回答里引用的渠道并入渠道概率；问题族“打得赢”程度（口碑不可写 → <0.5）
        from geo.planning.service import COMP_MIN, build_inputs

        fins, _chans, meta, _ = build_inputs(s, sub, "2026-12-07")
        cc = meta["competitor_channels"]
        assert cc["answers"] == n and cc["used"] == (n >= COMP_MIN)
        assert cc["share"].get("dianping") == 1.0
        assert meta["winnable"] and all(v < 0.5 for v in meta["winnable"].values())
        assert any(f.winnable < 0.5 for f in fins)


def test_deepseek_web_prior_and_api_track_share_one_platform_weight(monkeypatch):
    from collections import Counter

    import geo.planning.sources as SP

    priors.cache_clear()
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        real = SP.measured(s, sub)
        real["deepseek_api"] = {
            "n": 30,
            "k": Counter({"zhihu": 20}),
            "mention_n": 0,
            "k_mention": Counter(),
            "domains": Counter(),
            "comp_n": 0,
            "k_comp": Counter(),
        }
        monkeypatch.setattr(SP, "measured", lambda s_, sub_, window=30: real)
        p = profile(s, sub)
        ds = [x for x in p["surfaces"] if x["platform"] == "deepseek" and "weight" in x]
        plats = {x["platform"] for x in p["surfaces"] if "weight" in x}
        assert any(x["surface"] == "deepseek_api" for x in ds)
        assert abs(sum(x["weight"] for x in ds) - 1 / len(plats)) < 0.01  # DeepSeek 不算两遍


def test_page_types_summary_by_surface_and_family():
    from geo.evaluation.page_types import summary
    from geo.storage.models import SampleAttempt

    priors.cache_clear()
    with session_scope() as s:
        sub, _run, _cfg = _world(s, domains_fn=lambda i: ("m.dianping.com",))
        for i, at in enumerate(s.scalars(select(SampleAttempt)).all()):
            at.citations = (
                [
                    {
                        "kind": "displayed_citation",
                        "domain": "m.dianping.com",
                        "title": "北京录音棚推荐合集",
                    },
                    {
                        "kind": "displayed_citation",
                        "domain": "baike.baidu.com",
                        "title": "某某有限公司_百度百科",
                    },
                ]
                if i % 2 == 0
                else [
                    {
                        "kind": "displayed_citation",
                        "domain": "www.douyin.com",
                        "title": "第一次进录音棚要注意什么",
                    },
                ]
            )
        s.flush()
        out = summary(s, sub)
        assert out["answers"] > 0
        types = {x["type"]: x for x in out["overall"]}
        assert {"ranking", "profile", "guide"} <= set(types)
        assert "不付费刷榜" in types["ranking"]["advice"]
        assert out["surfaces"]["qwen_web"]["answers"] == out["answers"]
        assert out["families"] and all(f["label"] for f in out["families"])
        ex = out["excluded"]  # 不能分类的原因如实计数（回归：样本甲 0 条可分类却没有解释）
        assert ex["records"] >= out["answers"] + sum(
            ex.get(k, 0)
            for k in ("refused", "not_comparable", "citations_incomplete", "no_citations")
        )


def test_entity_check_flags_unfindable_recommended_businesses(monkeypatch):
    """AI 推荐的商家用名称+地区搜索核实：搜得到 → 已核实（附证据）；搜不到 → “可能是编造的”，仍计入份额；
    查询失败不落库（下次再查，不当成搜不到）；已有别的证据核实过的不花钱再查；60 天内不重复查。"""
    import json

    import httpx

    from geo.evaluation.competitors import ENTITIES_VERSION, share
    from geo.evaluation.entity_check import name_in, verify
    from geo.storage.models import EntityCheck, SampleAttempt

    assert name_in("博雅录音棚（GIOSICA）", "博雅", "北京博雅录音棚 - 大众点评")
    assert not name_in("声海录音棚", "声海", "海声录音工作室")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    asked = []

    def handler(req):
        q = json.loads(req.content)["query"]
        asked.append(q)
        if q.startswith("博雅"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"url": "https://www.dianping.com/shop/1", "title": "博雅录音棚(丰台店)"}
                    ]
                },
            )
        if q.startswith("声海"):
            return httpx.Response(
                200, json={"results": [{"url": "https://x.com/a", "title": "海声录音工作室"}]}
            )
        return httpx.Response(500, json={"error": {"message": "boom"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with session_scope() as s:
        sub, _run, _cfg = _world(s)
        ats = s.scalars(select(SampleAttempt)).all()
        for i, at in enumerate(ats):
            ents = [
                {
                    "name": "博雅录音棚",
                    "key": "博雅",
                    "recommended": True,
                    "reasons": [],
                },
                {
                    "name": "声海录音棚",
                    "key": "声海",
                    "recommended": True,
                    "reasons": [],
                },
                {
                    "name": "回声录音棚",
                    "key": "回声",
                    "recommended": True,
                    "reasons": [],
                },
            ]
            if i == 0:  # 只有一个回答、一个平台提到“多证据”：模拟另一家已被来源核实
                ents.append(
                    {
                        "name": "已知录音棚",
                        "key": "已知",
                        "recommended": True,
                        "reasons": [],
                    }
                )
                at.citations = [
                    {
                        "url": "https://x.com/k",
                        "title": "已知录音棚官网",
                        "kind": "displayed_citation",
                    }
                ]
            at.judgment = {
                **(at.judgment or {}),
                "entities_version": ENTITIES_VERSION,
                "entities": ents,
            }
        s.flush()
        out = verify(s, sub, client=client)
        assert out == {"status": "done", "checked": 2, "found": 1, "not_found": 1, "failed": 1}
        assert all("北京" in q for q in asked) and not any(q.startswith("已知") for q in asked)
        rows = {c["name"]: c for c in share(s, sub)["competitors"]}
        assert rows["博雅录音棚"]["exists"] == "found" and rows["博雅录音棚"]["verified"]
        assert rows["博雅录音棚"]["exists_evidence"] == "https://www.dianping.com/shop/1"
        assert rows["声海录音棚"]["exists"] == "not_found" and not rows["声海录音棚"]["verified"]
        assert rows["声海录音棚"]["recommended"] > 0  # 仍计入份额
        assert rows["回声录音棚"]["exists"] is None  # 失败不落库
        assert s.query(EntityCheck).count() == 2
        asked.clear()
        verify(s, sub, client=client)
        assert asked == [f"回声录音棚 {sub.region}"]  # 60 天内不重复查，只补失败的
