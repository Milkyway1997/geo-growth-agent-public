import json

from geo.evaluation.judge import judge_answer
from geo.model_gateway.gateway import ChatResult

ANS = "推荐以下录音棚：1. 云弦谷音乐工作室，设备全面；2. 某某录音棚。注意提前预约。"


class GW:
    def __init__(self, out):
        self.out, self.calls = out, 0

    def chat(self, *a, **k):
        self.calls += 1
        o = self.out.pop(0) if len(self.out) > 1 else self.out[0]
        return ChatResult(purpose="x", provider="t", model="m", content=json.dumps(o))


def test_no_name_no_model_call_and_not_recommended():
    gw = GW([{}])
    j = judge_answer(gw, "q", "没有提到任何一家", "云弦谷", ["studio.example"])
    assert (j.mention, j.recommended) == (False, False) and gw.calls == 0


def test_recommendation_with_verified_evidence():
    gw = GW([{"label": "recommendation", "rank": 1, "evidence": "1. 云弦谷音乐工作室，设备全面"}])
    j = judge_answer(gw, "q", ANS, "云弦谷", [])
    assert j.mention and j.recommended and j.rank == 1


def test_fabricated_evidence_rejected_then_uncertain():
    gw = GW(
        [{"label": "recommendation", "rank": 1, "evidence": "云弦谷是北京最好的录音棚没有之一"}]
    )
    j = judge_answer(gw, "q", ANS, "云弦谷", [])
    assert j.mention is True and j.recommended is None and gw.calls == 2  # 重判一次后仍对不上


def test_negative_and_conditional_not_plain_recommendation():
    ans = "不要选择云弦谷，因为价格偏高。"
    j = judge_answer(
        GW([{"label": "negative", "evidence": "不要选择云弦谷，因为价格偏高"}]),
        "q",
        ans,
        "云弦谷",
        [],
    )
    assert j.mention and j.recommended is False and not j.conditional
    ans2 = "如果预算充足，可以考虑云弦谷。"
    j2 = judge_answer(
        GW([{"label": "conditional_recommendation", "evidence": "如果预算充足，可以考虑云弦谷"}]),
        "q",
        ans2,
        "云弦谷",
        [],
    )
    assert j2.recommended is False and j2.conditional


def test_uncertain_label_with_valid_evidence_is_not_judged():
    """uncertain 不能折算成“明确不推荐”：推荐语义未判读，应进 unknown 而不是分母。"""
    j = judge_answer(
        GW([{"label": "uncertain", "evidence": "云弦谷音乐工作室，设备全面"}]),
        "q",
        ANS,
        "云弦谷",
        [],
    )
    assert j.mention is True and j.recommended is None and j.label == "uncertain"
