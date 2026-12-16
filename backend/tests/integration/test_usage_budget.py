import pytest
import yaml
from sqlalchemy import text

from geo.model_gateway import usage
from geo.model_gateway.gateway import ChatResult, ModelGateway, Usage
from geo.storage.db import engine, session_scope


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    with engine().begin() as c:
        c.execute(text("TRUNCATE model_usage"))
    f = tmp_path / "budget.yaml"
    f.write_text(
        yaml.safe_dump(
            {"daily_tokens": 1000, "daily_cny": 200, "price_per_million_tokens_cny": None}
        )
    )
    monkeypatch.setattr(usage, "PATH", f)


def fake_result(tokens=400):
    return ChatResult(
        purpose="extraction",
        provider="p",
        model="m",
        content="x",
        usage=Usage(total_tokens=tokens, prompt_tokens=tokens - 10, completion_tokens=10),
        latency_ms=5,
    )


def test_calls_are_recorded_and_budget_blocks_all_new_billable_calls(monkeypatch):
    gw = ModelGateway()
    calls = []
    monkeypatch.setattr(
        gw, "_chat", lambda purpose, messages, **kw: calls.append(purpose) or fake_result()
    )
    gw.chat("extraction", [])
    gw.chat("writing", [])
    with session_scope() as s:
        assert usage.used_today(s) == {"tokens": 800, "calls": 2}
    gw.chat("tool", [])  # 800 < 1000，仍允许（该次到 1200）
    with pytest.raises(usage.BudgetExceeded):
        gw.chat("planning", [])  # 已超上限：任何用途、任何供应商都不再调用
    assert calls == ["extraction", "writing", "tool"]  # 超限后没有触达模型


def test_daily_cny_is_a_hard_cap_including_search_calls(tmp_path, monkeypatch):
    """每日费用上限是硬的（以前只显示）：token 折算费 + 检索轨道按次费，达到就停所有新的计费调用。"""
    from types import SimpleNamespace

    f = tmp_path / "b2.yaml"
    f.write_text(
        yaml.safe_dump(
            {"daily_tokens": 10**9, "daily_cny": 0.01, "price_per_million_tokens_cny": 2.0}
        )
    )
    monkeypatch.setattr(usage, "PATH", f)
    gw = ModelGateway()
    monkeypatch.setattr(gw, "_chat", lambda purpose, messages, **kw: fake_result(tokens=2000))
    gw.chat("extraction", [])  # 2000 token × 2 元/百万 = 0.004 元
    search = SimpleNamespace(
        provider="deepseek",
        model="search-api",
        usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0, total_tokens=0),
        latency_ms=0,
        used_fallback=False,
    )
    usage.record("retrieval", search)  # +0.005 元 → 0.009
    gw.chat("writing", [])  # 仍低于 0.01，允许（到 0.013）
    with session_scope() as s:
        assert round(usage.cost_today(s), 3) == 0.013
    with pytest.raises(usage.BudgetExceeded, match="估算费用"):
        gw.chat("planning", [])
