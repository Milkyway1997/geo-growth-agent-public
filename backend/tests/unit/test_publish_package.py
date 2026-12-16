from types import SimpleNamespace as NS

from geo.publish.package import formats, validate_package

SPEC = formats()["xiaohongshu"]
FACTS = [
    NS(
        id="f1",
        title="营业时间",
        content="每天 10:00-22:00，设备包含 3 间录音室",
        source_quote="3 间录音室",
    )
]


def _ok_body():
    return "选录音棚先看声学处理，再看设备清单，最后看收费是否透明、档期好不好约。" * 8


def test_valid_package_passes():
    pkg = {"title": "选录音棚看这三点", "body": _ok_body(), "tags": ["录音棚", "北京"]}
    assert validate_package(pkg, SPEC, FACTS, "云弦谷音乐工作室") == []


def test_each_rule_is_enforced():
    pkg = {"title": "标题" * 20, "body": "太短", "tags": []}
    types = {i["type"] for i in validate_package(pkg, SPEC, FACTS, "云弦谷音乐工作室")}
    assert {"title_length", "body_length", "tags_missing"} <= types
    bad = {
        "title": "最好的录音棚",
        "body": _ok_body() + "详情见 https://x.com ，我们有 88 间录音室",
        "tags": ["a"],
    }
    t2 = {i["type"] for i in validate_package(bad, SPEC, FACTS, "云弦谷音乐工作室")}
    assert {"link_not_allowed", "absolute_claim", "number_not_in_facts"} <= t2


def test_meta_leak_clause_is_stripped_but_useful_info_kept():
    from geo.content.generate import META_LEAK, strip_meta_leaks

    t = "录音师会现场指导。虽然资料中未明确提及“零基础”专属课程，但基础版和精品版都包含修音环节，能优化人声。"
    out, removed = strip_meta_leaks(t)
    assert not META_LEAK.search(out)
    assert "基础版和精品版都包含修音环节" in out and out.count("但") == 0
    assert removed and "资料" in removed[0]
    assert strip_meta_leaks("根据提供的资料，我们位于北京丰台。")[0] == "我们位于北京丰台。"
    clean = "准备好歌词和伴奏再来，效率更高。"
    assert strip_meta_leaks(clean) == (clean, [])


def test_list_ordinals_are_not_treated_as_facts():
    from geo.publish.package import strip_ordinals

    t = "**3. 适用人群**\n### 4. 流程\n1️⃣ 推荐方案\n(2) 备注\n包含 1.5–2 小时录音，¥899/首"
    out = strip_ordinals(t)
    assert "3." not in out and "4." not in out and "1️⃣" not in out and "(2)" not in out
    assert "1.5–2" in out and "899" in out  # 正文里的真实数字保留，仍要核对


def test_absolute_claims_only_promises_and_html_to_plain():
    from geo.publish.package import ABS, to_plain

    assert ABS.search("我们保证满意") and ABS.search("业内第一") and ABS.search("包过")
    assert not ABS.search("这一时长既保证了录音过程的从容度") and not ABS.search(
        "更能保证录制质量和沟通效率"
    )
    out = to_plain("<h2>价格</h2><p>¥899/首</p><ul><li>录音</li><li>混音</li></ul>")
    assert "<" not in out and "· 录音" in out and out.startswith("价格")


def test_foreign_org_names_from_cited_titles_are_forbidden():
    from types import SimpleNamespace as NS

    from geo.content.generate import check_draft, foreign_names

    facts = [NS(id="k1", title="地址", content="云弦谷音乐工作室位于北京丰台", source_quote=None)]
    titles = ["北京八零八二音频科技有限公司_百度百科", "云弦谷音乐工作室 - 抖音", "录音棚怎么选？"]
    forb = foreign_names(titles, facts, "云弦谷音乐工作室")
    assert any("八零八二" in n for n in forb) and not any("云弦谷" in n for n in forb)
    d = {
        "title": "t",
        "body_html": "<p>" + "可参考北京八零八二音频科技有限公司的做法。" * 12 + "</p>",
        "claims": [],
        "added_value": "x",
    }
    assert any(
        i["type"] == "foreign_entity"
        for i in check_draft(d, facts, "云弦谷音乐工作室", forb)["issues"]
    )


def test_semantic_check_keeps_only_verbatim_sentences_and_drop_removes_them():
    import json as _j
    from types import SimpleNamespace as NS

    from geo.content.generate import drop_sentences, semantic_check

    class GW:
        def chat(self, purpose, messages, **kw):
            assert purpose == "extraction"
            return NS(
                content=_j.dumps(
                    {
                        "unsupported": [
                            {
                                "sentence": "修改通常指对已完成版本微调",
                                "about": "subject",
                                "why": "资料无",
                            },
                            {
                                "sentence": "模型自己编的一句话不在正文里",
                                "about": "subject",
                                "why": "x",
                            },
                            {
                                "sentence": "建议提前熟悉歌词再进棚",
                                "about": "general",
                                "why": "一般建议",
                            },
                        ]
                    },
                    ensure_ascii=False,
                )
            )

    facts = [
        NS(id="k1", title="价格", content="基础版 2 次修改", source_quote=None, category="price")
    ]
    body = "<p>基础版包含 2 次修改。修改通常指对已完成版本微调。建议提前熟悉歌词再进棚。</p>"
    uns = semantic_check(GW(), "云弦谷", body, facts)
    assert [u["sentence"] for u in uns] == ["修改通常指对已完成版本微调"]
    out, removed = drop_sentences(body, [u["sentence"] for u in uns])
    assert "微调" not in out and "2 次修改" in out and removed


def test_semantic_check_passes_approved_draft_as_evidence():
    from types import SimpleNamespace as NS

    from geo.content.generate import semantic_check

    seen = {}

    class GW:
        def chat(self, purpose, messages, **kw):
            seen["p"] = messages[0]["content"]
            return NS(content='{"unsupported": []}')

    facts = [NS(id="k1", title="t", content="c", source_quote=None, category="other")]
    assert semantic_check(GW(), "云弦谷", "<p>正文</p>", facts, approved="原稿内容ABC") == []
    assert "原稿内容ABC" in seen["p"] and "已核对过的原稿" in seen["p"]
    semantic_check(GW(), "云弦谷", "<p>正文</p>", facts)
    assert "已核对过的原稿" not in seen["p"]


def test_salvage_truncated_candidates():
    from geo.queries.generate import salvage_candidates

    txt = '{"candidates": [\n {"prompt": "a", "intent": "知识/信源"},\n {"prompt": "b", "intent": "品牌核验"},\n {"prompt": "c", "inte'
    assert [c["prompt"] for c in salvage_candidates(txt)] == ["a", "b"]
    assert salvage_candidates("no json") == []


def test_numbers_in_headlines_meta_and_tags_must_be_grounded():
    from geo.content.generate import check_draft

    for field in ("title", "meta_description"):
        d = {"body_html": _ok_body(), "added_value": "x", field: "本店有 988 间棚"}
        assert any(i["type"] == "number_not_in_facts" for i in check_draft(d, FACTS)["issues"])
    for override in ({"title": "本店有 988 间棚"}, {"tags": ["录音棚988间"]}):
        pkg = {"title": "录音棚", "body": _ok_body(), "tags": ["录音"], **override}
        assert any(
            i["type"] == "number_not_in_facts"
            for i in validate_package(pkg, SPEC, FACTS, "云弦谷音乐工作室")
        )


def test_headline_and_tags_have_the_same_guard_as_body():
    for override in ({"title": "https://example.org"}, {"tags": ["限时优惠"]}):
        pkg = {"title": "录音棚", "body": _ok_body(), "tags": ["录音"], **override}
        assert {"promo_wording", "link_not_allowed"} & {
            i["type"] for i in validate_package(pkg, SPEC, FACTS, "云弦谷音乐工作室")
        }
