import json

import pytest

from geo.model_gateway.gateway import ModelGateway

pytestmark = pytest.mark.live

TOOL = {
    "type": "function",
    "function": {
        "name": "get_city_population",
        "description": "查询城市人口",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}


def test_tool_call_and_models_dynamic():
    gw = ModelGateway()
    route = gw.cfg["routes"]["tool"]
    if route["provider"] == "dashscope":
        assert route["model"] in gw.list_models("dashscope")
    r = gw.chat(
        "tool",
        [{"role": "user", "content": "用工具查一下杭州的人口。"}],
        tools=[TOOL],
        max_tokens=200,
    )
    assert r.tool_calls and json.loads(r.tool_calls[0].arguments)["city"]
    assert r.usage.total_tokens > 0
