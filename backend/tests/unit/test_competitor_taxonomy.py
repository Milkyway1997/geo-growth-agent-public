"""竞品实体分类（P1-6）：工具/机构移出同类商家口径，真商家保留，别名归一化、override 可维护。"""

import pytest
import yaml

from geo.evaluation import competitor_taxonomy as T


@pytest.mark.parametrize(
    "name",
    [
        "VocalRemover",
        "吼吼伴奏",
        "团子AI",
        "LALAL.AI",
        "Lalal AI",
        "Spleeter",
        "华为音悦家App",
        "PhonicMind",
        "UVR5",
    ],
)
def test_tools_are_not_counted(name):
    c = T.classify(name)
    assert c["kind"] == "tool" and c["counted"] is False
    assert "疑似工具" in c["kind_label"] or "待核实" in c["kind_label"]


def test_institution_press_is_excluded_but_retained():
    c = T.classify("北京师范大学音像电子出版社")
    assert c["kind"] == "institution" and c["counted"] is False
    assert "待核实" in c["kind_label"]


@pytest.mark.parametrize(
    "name",
    [
        "笛鹿音乐教室",
        "音悦之路",
        "江华录音棚",
        "爱新聚福录音棚",
        "707 Studio",
        "BTMStudio 录音棚",
        "SPEEDBUMPS MUSIC STUDIO BEIJING",
        "北京音乐风云工作室",
        "听觉印象录音棚",
        "哆来咪录音棚",
        "北京京电电网维护集团有限公司",
        "北京华商电灯有限公司",
        "北京电力工程有限公司",
        "旷野花园书店",
        "某某AI音乐工作室",
    ],
)
def test_real_services_are_kept(name):
    c = T.classify(name)
    assert c["kind"] == "service" and c["counted"] is True


def test_alias_normalization_merges_lalal_variants_without_merging_others():
    assert T.normalize_key("LALAL.AI") == T.normalize_key("Lalal AI") == "lalalai"
    assert (
        T.entity_key("LALAL.AI")
        == T.entity_key("Lalal AI")
        == T.entity_key("LALAL AI")
        == "lalalai"
    )
    assert T.entity_key("LALAL.AI") == "lalalai"
    assert T.normalize_key("北京音乐风云工作室") != T.normalize_key("笛鹿音乐教室")


def test_context_rule_and_default_service():
    ans = "推荐工具：微信小程序（如“某某伴奏助手”）、在线网站。"
    assert T.classify("某某伴奏助手", ans)["kind"] == "tool"
    # 无任何非服务商证据 → 保守保留为 service
    assert T.classify("某某不知名商家")["kind"] == "service"
    assert T.classify("某某不知名商家")["counted"] is True


def test_override_is_configurable_without_code_change(tmp_path, monkeypatch):
    cfg = yaml.safe_load(T.PATH.read_text(encoding="utf-8"))
    cfg["overrides"] = {"北京师范大学音像电子出版社": "service"}
    p = tmp_path / "taxonomy.yaml"
    p.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("GEO_COMPETITOR_TAXONOMY", str(p))
    T.clear_cache()
    c = T.classify("北京师范大学音像电子出版社")
    assert c["kind"] == "service" and c["counted"] is True and c["kind_source"] == "override"
    monkeypatch.delenv("GEO_COMPETITOR_TAXONOMY", raising=False)
    T.clear_cache()


def test_stopwords_config_is_read(tmp_path, monkeypatch):
    cfg = yaml.safe_load(T.PATH.read_text(encoding="utf-8"))
    cfg.setdefault("stopwords", {}).setdefault("platform_names", []).append("测试平台")
    p = tmp_path / "taxonomy-stop.yaml"
    p.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("GEO_COMPETITOR_TAXONOMY", str(p))
    T.clear_cache()
    assert T.is_stopword("测试平台") is True
    assert T.is_stopword("deepseek") is True and T.is_stopword("b站") is True
    assert T.is_stopword("行人Studio录音棚") is False
    assert T.is_stopword("国家电网北京供电公司") is True
    monkeypatch.delenv("GEO_COMPETITOR_TAXONOMY", raising=False)
    T.clear_cache()


def test_alias_keys_merge_reordered_parenthetical_names():
    a = T.alias_keys("百和乐胜（B.H.Y.S录音棚）")
    b = T.alias_keys("B.H.Y.S录音棚（百和乐胜）")
    assert a == b and len(a) >= 2
    assert T.alias_keys("玩乐录音棚 (GIOSICA)") >= {"玩乐", "giosica"}
    # 千问回答里写成空格分隔的中文名+英文名，也应与括号写法共享别名键。
    assert T.alias_keys("玩乐录音棚 GIOSICA") & T.alias_keys("玩乐录音棚 (GIOSICA)") >= {
        "玩乐",
        "giosica",
    }
