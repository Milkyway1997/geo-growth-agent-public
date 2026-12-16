"""起草内容：AI 推荐同类商家时常给的理由方面（我方资料里有事实的）写进起草提示，并记在 brief 里。"""

import json
from typing import ClassVar

from sqlalchemy import select

from geo.content.generate import draft_content
from geo.model_gateway.gateway import ChatResult
from geo.storage.db import session_scope
from geo.storage.models import Action, ContentVersion, KnowledgeItem
from geo.subjects.service import get_or_create_subject

from .test_closed_loop import clean  # noqa: F401


class WriteGW:
    extra = ""
    claims: ClassVar[list] = []

    def __init__(self):
        self.msgs = []

    def chat(self, purpose, messages, **kw):
        self.msgs.append(messages)
        body = (
            "<h2>录歌前怎么准备</h2><p>"
            + "提前熟悉歌词，保持嗓子状态。" * 30
            + '</p><img data-asset="A1" alt="录音棚">'
            + self.extra
        )
        return ChatResult(
            purpose=purpose,
            provider="t",
            model="m",
            content=json.dumps(
                {
                    "title": "录歌前怎么准备",
                    "meta_description": "d",
                    "added_value": "v",
                    "cover": "",
                    "body_html": body,
                    "claims": self.claims,
                },
                ensure_ascii=False,
            ),
        )


def test_draft_prompt_includes_writable_recommend_factors(monkeypatch):
    import geo.evaluation.competitors as C

    monkeypatch.setattr(
        C,
        "writable_factors",
        lambda s, sub, top=4: [
            {"factor": "equipment", "name": "设备/环境", "competitor": 3, "our_facts": 2}
        ],
    )
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        s.add(
            KnowledgeItem(
                subject_id=sub.id,
                category="product",
                title="录音设备",
                content="录音棚配备专业话筒与隔音声学处理。",
                source_type="website",
            )
        )
        a = Action(
            subject_id=sub.id,
            fingerprint="draft-f",
            kind="publish_content",
            target="xiaohongshu",
            cluster="topic:x",
            title="在小红书发布：录歌前怎么准备",
            observation="o",
            judgment="j",
            judgment_status="hypothesis",
            steps=[],
            done_criteria="d",
            evidence=[{"query": "北京录歌前要准备什么"}],
            factors={},
            score=1,
        )
        s.add(a)
        s.flush()
        gw = WriteGW()
        item = draft_content(s, gw, a, sub)
        user = gw.msgs[0][1]["content"]
        assert "常给的理由方面" in user and "设备/环境" in user
        assert item.brief.get("recommend_factors") == ["设备/环境"]


def test_draft_appends_channel_cta_and_address_when_model_omits(monkeypatch):
    """渠道 CTA 回归：模型只写地址不写联系路径；生成阶段必须确定性补齐渠道 CTA。"""
    import geo.evaluation.competitors as C

    monkeypatch.setattr(C, "writable_factors", lambda s, sub, top=4: [])
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        s.add(
            KnowledgeItem(
                subject_id=sub.id,
                category="region",
                title="地址",
                content="北京市丰台区样本街8号，示例学校东门左侧。",
                source_type="website",
            )
        )
        a = Action(
            subject_id=sub.id,
            fingerprint="draft-cta",
            kind="publish_content",
            target="douyin",
            cluster="topic:x",
            title="在抖音图文发布：丰台录歌怎么选",
            observation="o",
            judgment="j",
            judgment_status="hypothesis",
            steps=[],
            done_criteria="d",
            evidence=[{"query": "丰台录歌怎么选"}],
            factors={},
            score=1,
        )
        s.add(a)
        s.flush()
        item = draft_content(s, WriteGW(), a, sub)
        ver = s.scalar(
            select(ContentVersion).where(
                ContentVersion.item_id == item.id, ContentVersion.version == item.current_version
            )
        )
        assert "评论区留言或私信" in ver.body_html
        assert "样本街8号" in ver.body_html
        assert "高德地图" not in ver.body_html and "美团" not in ver.body_html
        assert "人工智能生成" not in ver.body_html and "事实依据为本机构" not in ver.body_html


class ReviewGW(WriteGW):
    """写作返回同一稿；语义核对无问题；编辑审稿按给定分数。"""

    def __init__(self, scores):
        super().__init__()
        self.scores = scores

    def chat(self, purpose, messages, **kw):
        txt = messages[-1]["content"]
        if "内容平台编辑" in txt:
            self.msgs.append(messages)
            return ChatResult(
                purpose=purpose,
                provider="t",
                model="m",
                content=json.dumps({"scores": self.scores, "problems": ["要点太空泛"]}),
            )
        if "事实核对员" in txt:
            self.msgs.append(messages)
            return ChatResult(
                purpose=purpose, provider="t", model="m", content='{"unsupported":[]}'
            )
        return super().chat(purpose, messages, **kw)


def _action(s, sub, fp):
    a = Action(
        subject_id=sub.id,
        fingerprint=fp,
        kind="publish_content",
        target="xiaohongshu",
        cluster="topic:x",
        title="在小红书发布：录歌前怎么准备",
        observation="o",
        judgment="j",
        judgment_status="hypothesis",
        steps=[],
        done_criteria="d",
        evidence=[{"query": "北京录歌前要准备什么"}],
        factors={},
        score=1,
    )
    s.add(a)
    s.flush()
    return a


def test_editor_below_bar_is_not_ready():
    # 回归场景 M P0：编辑平均 3.0、两项 2 分的稿子仍 ready → 现在改一次后仍不达标就待修改，不进入发布
    weak = {"professional": 2, "useful": 2, "structure": 3, "style": 3, "images": 4, "ad_tone": 4}
    good = {k: 4 for k in weak}
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        item = draft_content(s, ReviewGW(weak), _action(s, sub, "gate-weak"), sub)
        ver = s.scalars(select(ContentVersion).where(ContentVersion.item_id == item.id)).one()
        assert item.status == "needs_revision"
        assert ver.check_report["final_ok"] is False and ver.check_report["hard_ok"] is True
        assert any(
            r.startswith("editor_below_bar") for r in ver.check_report["quality_gate"]["reasons"]
        )
        # 素材库没有图、而小红书要求 ≥2 张：编辑审稿通过也不算可发布（回归：示例 0 图仍 ready）
        item2 = draft_content(s, ReviewGW(good), _action(s, sub, "gate-nomedia"), sub)
        ver2 = s.scalars(select(ContentVersion).where(ContentVersion.item_id == item2.id)).one()
        assert item2.status == "needs_revision"
        assert ver2.check_report["quality_gate"]["reasons"] == ["no_media_for_channel:2"]
        _media(s, sub)
        item3 = draft_content(s, ReviewGW(good), _action(s, sub, "gate-good"), sub)
        assert item3.status == "ready"


def test_check_corpus_covers_all_verified_facts():
    # 回归场景 M P0：写作只拿到相关的十几条资料，写对了别的已核实资料（设备型号）不算无依据
    from geo.content.generate import check_draft

    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        dev = KnowledgeItem(
            subject_id=sub.id,
            category="product",
            title="设备",
            content="人声话筒 Neumann U87、话放 AMS Neve 1073SPX。",
            source_type="website",
        )
        s.add(dev)
        s.flush()
        d = {
            "body_html": "<p>人声用 U87 和 Neve 1073SPX 录制。</p>" * 20,
            "claims": [],
            "added_value": "x",
        }
        assert [i for i in check_draft(d, [])["issues"] if i["type"] == "number_not_in_facts"]
        r = check_draft(d, [], corpus_facts=[dev])
        assert not [i for i in r["issues"] if i["type"] == "number_not_in_facts"]


def _media(s, sub):
    from geo.storage.models import MediaAsset

    s.add(
        MediaAsset(
            subject_id=sub.id,
            source="owner_upload",
            file_path=f"{sub.id}/a.jpg",
            content_type="image/jpeg",
            bytes=10,
            sha256="a" * 64,
            use="space",
            caption="录音棚全景",
            status="active",
        )
    )
    s.flush()


class ClaimGW(ReviewGW):
    """写作稿总带一条出处不成立的主张；语义核对第一次报一句无依据的话，之后无问题。"""

    extra = "<p>云弦谷音乐工作室提供上门录音服务。</p>"
    claims: ClassVar[list] = [{"text": "上门录音", "knowledge_id": "nope", "quote": "上门录音"}]

    def __init__(self, scores):
        super().__init__(scores)
        self.sem = 0

    def chat(self, purpose, messages, **kw):
        if "事实核对员" in messages[-1]["content"]:
            self.sem += 1
            if self.sem == 1:
                body = {
                    "unsupported": [
                        {
                            "sentence": "云弦谷音乐工作室提供上门录音服务。",
                            "about": "subject",
                            "why": "无",
                        }
                    ]
                }
                return ChatResult(
                    purpose=purpose,
                    provider="t",
                    model="m",
                    content=json.dumps(body, ensure_ascii=False),
                )
        return super().chat(purpose, messages, **kw)


def test_unverifiable_claims_do_not_flip_back_after_semantic_rewrite():
    # 样本甲：round2 主张问题已放过、round3 改写后又因同样的主张判不通过 → 最终待修改（抖动）
    good = {k: 4 for k in ("professional", "useful", "structure", "style", "images", "ad_tone")}
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        _media(s, sub)
        item = draft_content(s, ClaimGW(good), _action(s, sub, "claims-jitter"), sub)
        ver = s.scalars(select(ContentVersion).where(ContentVersion.item_id == item.id)).one()
        rounds = ver.check_report["rounds"]
        i = next(k for k, r in enumerate(rounds) if r.get("claims_unverified_dropped"))
        later = [r for r in rounds[i + 1 :] if "issues" in r]
        assert later and not [
            x for r in later for x in r["issues"] if x["type"].startswith("claim_")
        ]
        assert item.status == "ready" and ver.claims == []
        assert ver.check_report["claims_dropped"] >= 1
