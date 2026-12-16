import uuid
from types import SimpleNamespace

from geo.content.generate import _drop_unsupported, check_draft

F = SimpleNamespace(
    id=uuid.uuid4(),
    title="夜间服务",
    content="录音棚支持夜间预约，夜间服务费 100 元。",
    source_quote=None,
    category="service",
)
BODY = "<h2>夜间</h2><p>" + "支持夜间预约录音，具体时间以咨询为准。" * 12 + "</p>"


def draft(body=BODY, quote="夜间服务费 100 元", kid=None):
    return {
        "body_html": body,
        "added_value": "写清了夜间规则",
        "claims": [{"text": "夜间服务费", "knowledge_id": str(kid or F.id), "quote": quote}],
    }


def test_clean_draft_passes():
    assert check_draft(draft(), [F])["ok"]


def test_number_not_in_facts_flagged_and_dropped():
    body = BODY + "<p>夜间加价 300 元，最晚 23 点。</p><p>费用 100 元。</p>"
    r = check_draft(draft(body), [F])
    assert not r["ok"] and {"300", "23"} <= {
        i["value"] for i in r["issues"] if i["type"] == "number_not_in_facts"
    }
    d, removed = _drop_unsupported(draft(body), r)
    assert "300" not in d["body_html"] and "费用 100 元" in d["body_html"] and len(removed) == 1
    assert check_draft(d, [F])["ok"]


def test_fabricated_quote_or_unknown_source_flagged():
    assert {i["type"] for i in check_draft(draft(quote="免费夜宵"), [F])["issues"]} == {
        "claim_quote_not_in_source"
    }
    assert {i["type"] for i in check_draft(draft(kid=uuid.uuid4()), [F])["issues"]} == {
        "claim_unknown_source"
    }


def test_too_short_and_missing_added_value():
    r = check_draft({"body_html": "<p>短</p>", "claims": []}, [F])
    assert {i["type"] for i in r["issues"]} == {"missing_added_value", "too_short"}


def test_title_prefix_tolerated_but_text_must_be_verbatim():
    assert check_draft(draft(quote="夜间服务说明：夜间服务费 100 元"), [F])["ok"]
    assert not check_draft(draft(quote="夜间服务说明：夜间服务费 150 元"), [F])["ok"]


def test_number_must_match_as_whole_number_not_substring():
    body = BODY + "<p>夜间加收 10 元。</p>"  # 资料里只有 100，10 只是它的子串
    r = check_draft(draft(body), [F])
    assert {"10"} == {i["value"] for i in r["issues"] if i["type"] == "number_not_in_facts"}


def test_wrong_brand_name_detected_and_dropped():
    body = BODY + "<p>云弦湾音乐工作室提供夜间预约。</p>"  # 错名：云弦湾 ≠ 云弦谷
    r = check_draft(draft(body), [F], "云弦谷音乐工作室")
    assert any(i["type"] == "wrong_name" for i in r["issues"])
    d, _removed = _drop_unsupported(draft(body), r)
    assert "云弦湾" not in d["body_html"] and check_draft(d, [F], "云弦谷音乐工作室")["ok"]


def test_dropping_bad_number_does_not_delete_legit_paragraph_with_substring():
    """资料里只有 1000 时，写 10 是无依据数字；但含 1000 的合法段落不能被误删。"""
    fact = SimpleNamespace(
        id=uuid.uuid4(),
        title="套餐",
        content="套餐总价 1000 元。",
        source_quote=None,
        category="price",
    )
    body = BODY + "<p>另有 10 元加收。</p><p>套餐总价 1000 元。</p>"
    r = check_draft(draft(body), [fact])
    assert {"10"} == {i["value"] for i in r["issues"] if i["type"] == "number_not_in_facts"}
    d, removed = _drop_unsupported(draft(body), r)
    assert "10 元加收" not in d["body_html"]
    assert "1000 元" in d["body_html"] and len(removed) == 1
