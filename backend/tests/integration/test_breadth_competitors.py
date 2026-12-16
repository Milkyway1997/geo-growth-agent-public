"""信源覆盖度（只计可核对的存在）与竞品份额（名称逐字出自回答、我方排除、未核实标注、按平台分母）。"""

import json

import pytest
from sqlalchemy import text

import geo.observations.executor as E
from geo.evaluation import competitors as C
from geo.model_gateway.gateway import ChatResult
from geo.planning.sources import source_breadth
from geo.queries.planning import plan_run
from geo.queries.service import build_recommendation
from geo.storage.db import engine, session_scope
from geo.storage.models import ChannelListing, QuerySetItem
from geo.subjects.service import get_or_create_subject

from .test_executor import JudgeGW, Sess

ANS = "推荐云弦谷音乐工作室和行人Studio录音棚，另外可以在小红书搜一下。"


class EntGW(JudgeGW):
    def chat(self, purpose, messages, **kw):
        if purpose == "extraction" and "点名的" in messages[0]["content"]:
            return ChatResult(
                purpose=purpose,
                provider="t",
                model="m",
                content=json.dumps(
                    {
                        "entities": [
                            {
                                "name": "云弦谷音乐工作室",
                                "recommended": True,
                                "reasons": ["location"],
                            },
                            {
                                "name": "行人Studio录音棚",
                                "recommended": True,
                                "reasons": ["equipment", "reviews", "made_up"],
                            },
                            {"name": "小红书", "recommended": False},
                            {"name": "编造的录音棚", "recommended": True},
                        ]
                    }
                ),
            )
        return super().chat(purpose, messages, **kw)


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE publication, content_item, sample_attempt, planned_sample, run, standard_config, connection, surface, "
                "channel_listing, query_set_item, query_set, prompt_revision, query, query_family, "
                "knowledge_item, subject CASCADE"
            )
        )


def test_breadth_and_competitor_share(monkeypatch):
    from geo.platforms.qwen_web.skill import Observation

    def fake(sess, prompt, timeout_s=150):
        return Observation(
            "complete",
            answer_text=ANS,
            turn_finished=True,
            text_complete=True,
            citations=[
                {
                    "domain": "www.xiaohongshu.com",
                    "title": "云弦谷音乐工作室录歌体验",
                    "url": "https://www.xiaohongshu.com/a",
                    "kind": "displayed_citation",
                },
                {
                    "domain": "www.dianping.com",
                    "title": "行人Studio录音棚",
                    "url": "https://www.dianping.com/b",
                    "kind": "displayed_citation",
                },
            ],
            citations_complete=True,
            observed_config={"new_conversation": True, "account": "qwen"},
        )

    monkeypatch.setattr(E.registry, "observe", fake)
    monkeypatch.setattr(E.time, "sleep", lambda *_: None)
    gw = EntGW()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        qs = build_recommendation(s, sub, gw)
        _sf, conn, cfg = E.ensure_qwen_target(s, "qwen", "qwen")
        revs = {
            i.prompt_revision_id
            for i in s.query(QuerySetItem).filter_by(query_set_id=qs.id, panel="fixed").limit(2)
        }
        run = plan_run(s, sub, qs, [(conn, cfg)], replicates=1, only_revisions=revs)
        s.commit()
        E.run_samples(s, run, sess=Sess("qwen"), gw=gw, sub=sub, pause_s=0)
        s.add(
            ChannelListing(subject_id=sub.id, channel_key="amap", status="present", source="manual")
        )
        s.add(
            ChannelListing(
                subject_id=sub.id, channel_key="baidu_map", status="unknown", source="manual"
            )
        )
        from geo.storage.models import ContentItem, Publication

        for i, (ch, ver) in enumerate((("douyin", "passed"), ("weibo", "failed"))):
            it = ContentItem(subject_id=sub.id, action_id=None, status="published")
            s.add(it)
            s.flush()
            s.add(
                Publication(
                    item_id=it.id,
                    target_key=ch,
                    slug=f"p{i}",
                    remote_state="published",
                    verification=ver,
                )
            )
        s.commit()
        b = source_breadth(s, sub)
        chans = {r["channel"]: r["evidence"] for r in b["channels"]}
        # 回读核对通过的发布算（verification=passed），回读失败的不算
        assert chans.get("douyin") == ["published"] and "weibo" not in chans
        import geo.planning.sources as SP

        # AI 已引用本对象在小红书的页面：画像里也算“已在”，缺口降权（不再排进前列）
        p = SP.profile(s, sub)
        assert "xiaohongshu" in p["coverage"]
        assert all(g["status"] == "present" for g in p["gaps"] if g["channel"] == "xiaohongshu")
        monkeypatch.setattr(SP, "source_breadth", lambda s_, sub_: {"channels": []})
        before = [g for g in SP.profile(s, sub)["gaps"] if g["channel"] == "xiaohongshu"]
        assert before and before[0]["status"] != "present"  # 没有这条证据时它是缺口
        monkeypatch.undo()
        # 高德登记“已在”算；百度地图“未知”不算；小红书来源标题是本对象页面算；点评页面是别家的不算
        assert chans.get("amap") == ["listing"] and "baidu_map" not in chans
        assert chans.get("xiaohongshu") == ["ai_cited_page"] and "dianping" not in chans
        pending = C.share(s, sub)
        assert pending["pending"] >= 1 and pending["competitors"] == []
        assert C.refresh(s, sub, gw) >= 1
        out = C.share(s, sub)
        names = [c["name"] for c in out["competitors"]]
        assert names == ["行人Studio录音棚"]  # 我方排除、平台名排除、回答里没有的名称排除
        # 推荐理由：竞品 equipment/reviews（清单外的 made_up 丢弃），我方 location；口碑给“真实评价”建议而不是写进内容
        f = {r["factor"]: r for r in out["factors"]}
        assert set(f) == {"equipment", "reviews", "location"}
        assert f["equipment"]["competitor"] >= 1 and f["location"]["own"] >= 1
        assert "不刷评" in f["reviews"]["advice"]
        from geo.evaluation.competitors import writable_factors

        assert all(r["factor"] != "reviews" for r in writable_factors(s, sub))
        # 推荐理由缺口 → 行动：阈值 3 次；把阈值降到 1 验证生成与去重
        monkeypatch.setattr(C, "FACTOR_GAP_MIN", 1)
        r1, r2 = C.actions_from_factors(s, sub), C.actions_from_factors(s, sub)
        assert r1["created"] >= 1 and r2["created"] == 0
        from geo.storage.models import Action

        titles = [
            a.title
            for a in s.query(Action).filter_by(subject_id=sub.id, cluster="recommend_factor_gap")
        ]
        assert any("真实" in t and "评价" in t for t in titles)  # 口碑 → 邀请真实评价
        assert out["competitors"][0]["verified"] is True  # 出现在来源标题里
        sk = next(iter(out["surfaces"]))
        assert out["surfaces"][sk]["own_share"] == 1.0
