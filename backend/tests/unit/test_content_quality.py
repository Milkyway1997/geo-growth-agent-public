"""content-gen-v3：不写价格/联系方式、长文结构、配图短号解析、编辑审稿判定。"""

import json
import uuid
from types import SimpleNamespace

from geo.content import quality as Q
from geo.model_gateway.gateway import ChatResult


def test_price_and_contact_rules():
    issues = Q.hard_issues(
        "翻唱怎么录",
        "<p>录音实况拍摄 起步价 999 元/首，翻唱MV 1999。电话 13000000000</p>",
        long_form=False,
        n_assets=0,
        price_nums={"1999"},
    )
    kinds = {i["type"] for i in issues}
    assert kinds == {"price_mention", "contact_info"}
    assert "1999" in next(i for i in issues if i["type"] == "price_mention")["value"]
    ok = Q.hard_issues(
        "怎么选",
        "<p>基础版包含 2 次修改，费用按需求咨询确认，约 1.5–2 小时。</p>",
        long_form=False,
        n_assets=0,
    )
    assert ok == []


def test_ai_self_statement_forbidden_but_on_platform_cta_allowed():
    bad = Q.hard_issues(
        "录歌指南",
        "<p>本文含人工智能生成内容，事实依据为本机构提供的资料。</p>",
        long_form=False,
        n_assets=0,
    )
    assert {i["type"] for i in bad} >= {"ai_self_statement"}
    good = Q.hard_issues(
        "录歌指南",
        "<p>想了解档期，欢迎在评论区留言或私信；到店前请先私信确认。地址：北京市丰台区样本街8号。</p>",
        long_form=False,
        n_assets=0,
    )
    assert good == []


def test_ensure_cta_appends_or_only_address():
    from geo.content.cta import ensure_cta

    cta = "想了解档期或预约到店，欢迎在评论区留言或私信；到店前请先私信确认。地址：北京市丰台区样本街8号。"
    assert ensure_cta("正文", cta).endswith(cta)
    part = ensure_cta("正文结尾：欢迎私信。", cta)
    assert "地址：北京市丰台区样本街8号" in part and "到店前请先私信确认" not in part
    ext = "想了解档期或到店信息，可在高德地图或美团搜索“云弦谷录音棚”，也可在本账号留言咨询。地址：北京市丰台区样本街8号。"
    assert "高德地图" in ensure_cta("正文", ext)


def test_similar_images_detect_same_scene_crops(tmp_path):
    from PIL import Image

    from geo.content.media import similar_images

    base = Image.new("RGB", (800, 600))
    for x in range(800):
        for y in range(600):
            base.putpixel((x, y), ((x * 3) % 256, (y * 2) % 256, ((x + y) * 5) % 256))
    p1, p2, p3 = tmp_path / "a.jpg", tmp_path / "b.jpg", tmp_path / "c.jpg"
    base.save(p1)
    base.resize((1120, 840)).save(p2)  # 同一张图不同分辨率
    flipped = Image.new("RGB", (800, 600))
    for x in range(800):
        for y in range(600):
            flipped.putpixel(
                (x, y), ((255 - x * 3) % 256, (255 - y * 2) % 256, ((x - y) * 7) % 256)
            )
    flipped.save(p3)
    assert similar_images(p1, p2) is True
    assert similar_images(p1, p3) is False


def test_long_form_structure_and_images():
    body = "<h2>怎么选</h2><p>看声学。</p>"
    kinds = {i["type"] for i in Q.hard_issues("t", body, long_form=True, n_assets=5)}
    assert {"structure_thin", "no_checklist", "no_faq", "too_few_images"} <= kinds
    good = (
        "<h2>怎么选</h2><p>看声学。</p><img data-asset='A1' alt='录音室'><h2>流程</h2><ul><li>预约</li></ul>"
        "<h2>常见问题</h2><p>问：要带什么？答：歌词。</p><img data-asset='A2' alt='话筒'>"
    )
    assert Q.hard_issues("t", good, long_form=True, n_assets=5) == []
    assert Q.hard_issues("t", "<p>短</p>", long_form=False, n_assets=0) == []  # 没素材不强求图


def test_drop_price_contact_paragraphs():
    body, removed = Q.drop_price_contact(
        "<p>流程清晰。</p><li>翻唱MV 1999</li><p>起步价 999 元</p>", {"1999"}
    )
    assert body == "<p>流程清晰。</p>" and len(removed) == 2


def _asset(use="space", cap="录音室实拍"):
    return SimpleNamespace(id=uuid.uuid4(), use=use, caption=cap)


def test_media_block_and_resolve_images_drop_unknown_and_logo():
    logo, a1, a2 = (
        _asset("logo", "标识"),
        _asset("space", "录音室"),
        _asset("equipment", "U87 话筒"),
    )
    txt, alias = Q.media_block([logo, a1, a2])
    assert "标识" not in txt and set(alias) == {"A1", "A2"}
    d = {
        "body_html": '<p>x</p><img data-asset="A2" alt="话筒特写"><img data-asset="A9"><img data-asset="A2">',
        "cover": "A1",
    }
    out, plan = Q.resolve_images(d, alias)
    assert out["body_html"].count("<img") == 1 and str(a2.id) in out["body_html"]
    assert plan[0] == {"asset_id": str(a1.id), "slot": "cover", "caption": "录音室"}
    assert plan[1]["slot"] == "inline" and plan[1]["caption"] == "话筒特写"
    again, plan2 = Q.resolve_images(out, alias)  # 已解析的真实 id 再解析仍保留
    assert again["body_html"] == out["body_html"] and len(plan2) == 2


class GW:
    def __init__(self, scores):
        self.scores = scores

    def chat(self, purpose, messages, **kw):
        return ChatResult(
            purpose=purpose,
            provider="t",
            model="m",
            content=json.dumps({"scores": self.scores, "problems": ["开头太像广告"]}),
        )


def test_editor_review_threshold():
    good = Q.editor_review(
        GW({"professional": 4, "useful": 4, "structure": 4, "style": 4, "images": 4, "ad_tone": 4}),
        "n",
        "百家号",
        "s",
        "t",
        "<p>x</p>",
    )
    assert good["ok"] is True
    weak = Q.editor_review(
        GW({"professional": 4, "useful": 2, "structure": 5, "style": 5, "images": 5, "ad_tone": 5}),
        "n",
        "百家号",
        "s",
        "t",
        "<p>x</p>",
    )
    assert weak["ok"] is False and weak["problems"] == ["开头太像广告"]


def test_editor_prompt_short_form_anchor():
    captured = {}

    class CapGW:
        def chat(self, purpose, messages, **kw):
            captured["prompt"] = messages[0]["content"]
            return ChatResult(
                purpose=purpose,
                provider="t",
                model="m",
                content=json.dumps(
                    {
                        "scores": {
                            "professional": 4,
                            "useful": 4,
                            "structure": 4,
                            "style": 4,
                            "images": 4,
                            "ad_tone": 4,
                        },
                        "problems": [],
                    }
                ),
            )

    r = Q.editor_review(
        CapGW(), "云弦谷", "抖音图文", "短图文", "标题", "<p>正文</p>", short_form=True
    )
    assert r["ok"] is True and r["avg"] == 4.0
    assert "短图文" in captured["prompt"] and "不要求 FAQ" in captured["prompt"]


def test_format_tokens_not_facts_but_durations_are():
    from geo.content.generate import check_draft, drop_sentences

    r = check_draft(
        {
            "body_html": "<p>准备MP3或WAV伴奏，4K拍摄，3个工作日交付</p>",
            "claims": [],
            "added_value": "x",
        },
        [],
        "云弦谷",
        min_chars=0,
    )
    assert [i["value"] for i in r["issues"]] == ["3"]  # 格式词不算，编造的时长要拦
    body = "<p>声学很重要。此外，专业录音师会实时指导，这能缓解紧张。下一句。</p><p>Q: 能休息吗？A: 当然，可随时暂停。</p>"
    out, removed = drop_sentences(body, ["专业录音师会实时指导", "可随时暂停"])
    assert (
        out == "<p>声学很重要。下一句。</p>" and len(removed) == 2
    )  # 整句删、问答成对删，不留残句


def test_refusal_rate_denominator_is_complete_answers_only():
    from types import SimpleNamespace as N

    from geo.api.product import _refusal_by_surface

    recs = [
        N(surface_key="qwen_web", acquisition_status="complete", text_complete=True, refused=True),
        N(surface_key="qwen_web", acquisition_status="complete", text_complete=True, refused=False),
        N(surface_key="qwen_web", acquisition_status="failed", text_complete=False, refused=False),
        N(
            surface_key="doubao_web",
            acquisition_status="failed",
            text_complete=False,
            refused=False,
        ),
    ]
    r = _refusal_by_surface(recs)
    assert r["qwen_web"] == {"answered": 2, "refused": 1, "rate": 0.5}
    assert r["doubao_web"]["rate"] is None  # 没拿到回答：N/A，不是 0


def test_metrics_split_by_surface_not_pooled():
    from geo.api.product import _metrics_by_surface
    from geo.metrics.core import SampleRecord

    def rec(i, sk, mention):
        return SampleRecord(
            planned_id=f"p{sk}{i}",
            family_id=f"f{i}",
            query_id=f"q{i}",
            surface_key=sk,
            panel="fixed",
            intent_group="recommendation",
            recommendation_eligible=True,
            mention=mention,
            recommended=mention,
        )

    recs = [rec(i, "qwen_web", i < 3) for i in range(4)] + [
        rec(i, "deepseek_web", False) for i in range(4)
    ]
    by = _metrics_by_surface(recs)
    rate = {sk: v["metrics"][0]["rate"] for sk, v in by.items()}
    assert rate == {"deepseek_web": 0.0, "qwen_web": 0.75}  # 合并会是 0.375，掩盖平台差异
    assert by["qwen_web"]["planned_count"] == 4


def test_price_numbers_not_model_numbers():
    # 回归场景 M：M 149 Tube 的 149 被当成价格；型号里的数字不算，名称后接价格仍算
    assert not Q.price_num_in("149", "棚里有 Neumann M 149 Tube 话筒")
    assert not Q.price_num_in("87", "人声用 U87 录制")
    assert not Q.price_num_in("1073", "话放是 AMS Neve 1073SPX")
    assert Q.price_num_in("1999", "翻唱MV 1999，含拍摄")
    assert Q.price_num_in("149", "人声录制 149 一小时")
    iss = Q.hard_issues(
        "t", "<p>Neumann M 149 Tube 话筒</p>", long_form=False, n_assets=0, price_nums={"149"}
    )
    assert not [i for i in iss if i["type"] == "price_mention"]


def test_promo_wording_flagged_and_dropped():
    iss = Q.hard_issues("t", "<p>现在办会员卡享折扣，限时特惠。</p>", long_form=False, n_assets=0)
    assert any(i["type"] == "promo_wording" for i in iss)
    body, dropped = Q.drop_price_contact("<p>流程清楚。</p><p>会员折扣，限时特惠。</p>")
    assert body == "<p>流程清楚。</p>" and dropped


def test_cover_not_repeated_inline():
    from types import SimpleNamespace as NS

    a1 = NS(id="a1", use="space", caption="录音棚全景")
    a2 = NS(id="a2", use="equipment", caption="Neve 话放")
    a3 = NS(id="a3", use="process", caption="录制中")
    alias = {"A1": a1, "A2": a2, "A3": a3}
    d = {
        "cover": "A1",
        "body_html": '<p>x</p><img data-asset="A1" alt="全景"><img data-asset="A2" alt="话放">',
    }
    _, plan = Q.resolve_images(d, alias)
    cover = [p for p in plan if p["slot"] == "cover"]
    inline = {p["asset_id"] for p in plan if p["slot"] == "inline"}
    assert cover and cover[0]["asset_id"] == "a3" and "a3" not in inline
    # 素材都用在正文里了：不单设封面（不重复上传同一张）
    d2 = {
        "cover": "A1",
        "body_html": '<img data-asset="A1"><img data-asset="A2"><img data-asset="A3">',
    }
    _, plan2 = Q.resolve_images(d2, alias)
    assert not [p for p in plan2 if p["slot"] == "cover"]


def test_quality_gate():
    good = {"ok": True, "avg": 4.0, "scores": {"useful": 4}}
    weak = {"ok": False, "avg": 3.0, "scores": {"useful": 2, "professional": 2, "style": 3}}
    assert Q.quality_gate(good, True)["passed"] is True
    g = Q.quality_gate(weak, True)
    assert g["passed"] is False and "low=professional/useful" in g["reasons"][0]
    assert Q.quality_gate(good, False)["reasons"] == ["hard_checks_failed"]
    assert Q.quality_gate({"ok": None}, True)["reasons"] == ["editor_unavailable"]
    # 已有版本：v3（有审稿）按当时结果补算；v3 以前（没有审稿环节）不追溯
    assert Q.gate_of({"final_ok": True, "editor_review": weak})["passed"] is False
    assert Q.gate_of({"final_ok": True}) is None
    assert Q.gate_of(None) is None


def test_promo_semantics_without_numbers():
    """回归场景 Q：“特定优惠”“会员权益”“另行报价”等不带数字的促销/报价说法也要拦；中性用语不误伤。"""
    for bad in (
        "可在特定优惠基础上再享会员权益。",
        "视频拍摄需另行报价。",
        "新人专享免费试听一次。",
        "到店赠送修音服务。",
        "价格面议。",
    ):
        assert Q.PROMO.search(bad), bad
    for ok in (
        "当地对充电桩建设有补贴优惠政策，可向供电公司咨询。",
        "选录音棚先看收费是否透明、设备清单是否公开。",
        "会议室和录音间分开，互不干扰。",
        "帮助新客户了解录音流程。",
        "符合条件的项目可享受国家政策优惠。",
    ):
        assert not Q.PROMO.search(ok), ok
