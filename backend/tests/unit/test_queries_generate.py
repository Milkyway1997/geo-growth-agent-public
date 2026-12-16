def test_thin_knowledge_adds_grounding_clause():
    from geo.queries import generate as G

    seen = {}

    class GW:
        def chat(self, purpose, messages, **kw):
            seen["p"] = messages[0]["content"]

            class R:
                content = '{"candidates": []}'
                finish_reason = "stop"

                class usage:
                    total_tokens = 0

            return R()

    class K:
        category, title, content = "other", "t", "c"

    import pytest

    with pytest.raises(RuntimeError):  # 无有效候选会显式失败，不静默
        G.generate_candidates(GW(), "示例咖啡", "北京", None, [K()] * 3)
    assert "资料很少" in seen["p"] and "假设：" in seen["p"]
    with pytest.raises(RuntimeError):
        G.generate_candidates(GW(), "示例咖啡", "北京", None, [K()] * 20)
    assert "资料很少" not in seen["p"]
