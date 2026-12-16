from pydantic import BaseModel

from geo.tools.contracts import Status, Tool, ToolContext, ToolRegistry


class Echo(BaseModel):
    text: str


class Write(BaseModel):
    target: str
    body: str


def _reg():
    r = ToolRegistry()
    r.register(Tool("echo", "回显", Echo, lambda a, c: {"text": a.text}))
    r.register(Tool("publish", "写入", Write, lambda a, c: {"wrote": a.target}, writes=True))
    return r


def test_success_and_schema():
    r = _reg()
    res = r.execute("echo", '{"text":"hi"}', ToolContext(), "c1")
    assert (
        res.status == Status.SUCCEEDED and res.result == {"text": "hi"} and res.tool_call_id == "c1"
    )
    assert r.schemas()[0]["function"]["name"] == "echo"


def test_invalid_args_and_unknown_tool_are_permanent():
    r = _reg()
    assert r.execute("echo", "{}", ToolContext(), "c").status == Status.FAILED_PERMANENT
    assert r.execute("nope", "{}", ToolContext(), "c").error.code == "unknown_tool"


def test_write_target_bound_to_task_config_not_model_args():
    r = _reg()
    ctx = ToolContext(allowed_targets=frozenset({"test-site"}))
    bad = r.execute("publish", '{"target":"prod-site","body":"x"}', ctx, "c")
    assert bad.status == Status.FAILED_PERMANENT and bad.error.code == "target_not_allowed"
    assert (
        r.execute("publish", '{"target":"test-site","body":"x"}', ctx, "c").status
        == Status.SUCCEEDED
    )


def test_write_exception_needs_verification_and_blocks_retry():
    r = ToolRegistry()

    def boom(a, c):
        raise TimeoutError("timeout after submit")

    r.register(Tool("publish", "写入", Write, boom, writes=True))
    res = r.execute(
        "publish", '{"target":"t","body":"x"}', ToolContext(allowed_targets=frozenset({"t"})), "c"
    )
    assert res.status == Status.NEEDS_VERIFICATION and not res.may_retry_write
