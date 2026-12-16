"""Offline model-turn contracts. All effects are increments to a local list."""

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import select, text

from geo.jobs import queue
from geo.model_gateway import usage
from geo.model_gateway.gateway import ChatResult, ModelGateway, ToolCall, Usage
from geo.runtime.loop import pause, run_execution
from geo.runtime.worker import Worker
from geo.storage.db import engine, session_scope
from geo.storage.models import Task, TaskExecution, TaskStatus, TaskStep
from geo.tools.contracts import Tool, ToolRegistry


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(text("TRUNCATE task CASCADE"))


def call(call_id="count-1", *, name="count", args='{"n":1}'):
    return ToolCall(id=call_id, name=name, arguments=args)


def reply(reason=None, content=None, calls=(), refusal=False):
    return ChatResult(
        purpose="tool",
        provider="synthetic",
        model="fixture",
        content=content,
        finish_reason=reason,
        tool_calls=list(calls),
        provider_refusal=refusal,
        usage=Usage(total_tokens=7),
    )


class CounterParams(BaseModel):
    n: int = 1


class Script:
    def __init__(self, responses, during=None):
        self.responses = list(responses)
        self.count = 0
        self.during = during

    def chat(self, *args, **kwargs):
        self.count += 1
        if self.during:
            self.during()
        return self.responses.pop(0)


def run(responses, *, background=None, interrupt=False, billed=None):
    with session_scope() as s:
        task_id = queue.enqueue(s, "offline").id
    with session_scope() as s:
        _, execution = queue.claim(s, "fixture")
        execution_id = execution.id

    def control():
        with session_scope() as other:
            other.execute(text("SET LOCAL lock_timeout = '400ms'"))
            assert pause(other, task_id)

    effects = []
    script = Script(
        [*responses, reply("stop", "would hide invalid turn")], control if interrupt else None
    )
    gateway = script
    if billed is not None:
        gateway = billed
        gateway._chat = script.chat
    registry = ToolRegistry()
    registry.register(
        Tool("count", "fixture", CounterParams, lambda params, ctx: effects.append(params.n))
    )
    if background:
        w = Worker(gateway, worker_id="fixture")
        background.setattr(w, "_build_registry", lambda: registry)
        w._execute(task_id, execution_id, 1)
    else:
        with session_scope() as s:
            run_execution(
                s,
                s.get(Task, task_id),
                s.get(TaskExecution, execution_id),
                gateway,
                registry,
                "fixture",
            )
    with session_scope() as s:
        task = s.get(Task, task_id)
        ex = s.get(TaskExecution, execution_id)
        steps = s.scalars(select(TaskStep).order_by(TaskStep.seq)).all()
        assert task.status == ex.status and ex.ended_at is not None
        return task, ex, steps, effects, script.count


@pytest.mark.parametrize(
    "reason",
    [
        "length",
        "MAX_TOKENS",
        "content_filter",
        "refusal",
        "incomplete",
        "error",
        "timeout",
        "cancelled",
        "unknown",
        "",
    ],
)
@pytest.mark.parametrize("with_tool", [False, True])
def test_incomplete_turn_neither_succeeds_nor_executes(reason, with_tool):
    response = reply(reason, "discarded private fixture", [call()] if with_tool else [])
    row, ex, steps, effects, count = run([response])
    assert not effects and count == 1
    assert row.status == TaskStatus.PARTIAL and row.status_reason == "invalid_response"
    assert ex.stop_reason == "invalid_response" and row.result is None and not steps
    assert ex.usage == {"model_calls": 1, "tool_actions": 0, "tokens": 7}


@pytest.mark.parametrize(
    "response",
    [
        reply("stop"),
        reply("stop", ""),
        reply(None, "  \t\n"),
        reply("end_turn", "\u200b"),
        reply("stop", "bad\x00text", [call()]),
        reply("tool_calls", "missing tools"),
        reply("tool_use", "missing tools"),
        reply("stop", "synthetic refusal", [call()], refusal=True),
    ],
)
def test_empty_or_inconsistent_result_is_not_published(response):
    row, ex, steps, effects, count = run([response])
    assert row.status == TaskStatus.PARTIAL and row.status_reason == "invalid_response"
    assert not effects and not steps and row.result is None and count == 1
    assert ex.usage["tokens"] == 7 and ex.usage["tool_actions"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        call("count-1", args='{"n":2}'),
        call(""),
        call("  "),
        call("\u200b"),
        call("count-2", name="bad\nname"),
        call("count-2", name=" "),
        call("count-2", args='{"n":'),
        call("count-2", args='{"n":1,"n":2}'),
        call("count-2", args='{"n":NaN}'),
        call("count-2", args="[]"),
    ],
)
def test_bad_second_call_invalidates_entire_batch_before_first_effect(bad):
    row, ex, steps, effects, count = run([reply("tool_calls", calls=[call(), bad])])
    assert not effects and not steps and count == 1
    assert (
        row.status == TaskStatus.PARTIAL
        and row.status_reason == ex.stop_reason == "invalid_response"
    )
    assert ex.usage == {"model_calls": 1, "tool_actions": 0, "tokens": 7}


@pytest.mark.parametrize(
    "invalid", [reply("length", "truncated"), reply("tool_calls", calls=[call()])]
)
def test_worker_keeps_prior_round_and_charges_invalid_turn_once(invalid, monkeypatch):
    row, ex, steps, effects, count = run(
        [reply("tool_calls", calls=[call()]), invalid], background=monkeypatch
    )
    assert effects == [1] and count == 2
    assert row.status == TaskStatus.PARTIAL and row.status_reason == "invalid_response"
    assert row.result is None and [st.kind for st in steps] == ["model", "tool"]
    assert ex.usage == {"model_calls": 2, "tool_actions": 1, "tokens": 14}


@pytest.mark.parametrize(
    "tool_reason,answer_reason",
    [
        (None, None),
        ("tool_calls", "stop"),
        ("stop", "STOP"),
        ("tool_use", "end_turn"),
        ("function_call", "stop_sequence"),
    ],
)
def test_complete_and_legacy_turns_still_succeed(tool_reason, answer_reason):
    row, ex, steps, effects, count = run(
        [reply(tool_reason, calls=[call()]), reply(answer_reason, "完成")]
    )
    assert row.status == TaskStatus.SUCCEEDED and row.result == {"answer": "完成"}
    assert effects == [1] and count == 2 and len(steps) == 3
    assert ex.usage == {"model_calls": 2, "tool_actions": 1, "tokens": 14}


def test_external_pause_outranks_invalid_response(monkeypatch):
    row, ex, steps, effects, count = run(
        [reply("length", "discarded", [call()])], background=monkeypatch, interrupt=True
    )
    assert row.status == TaskStatus.PAUSED and row.status_reason == "user"
    assert not effects and not steps and row.result is None and count == 1
    assert ex.usage["tokens"] == 7


def test_rejected_turn_stays_in_independent_cost_ledger(monkeypatch):
    with engine().begin() as c:
        c.execute(text("TRUNCATE model_usage"))
    monkeypatch.setattr(usage, "limits", lambda: {"daily_tokens": 7})
    gateway = ModelGateway(transport=httpx.MockTransport(lambda req: pytest.fail("no HTTP")))
    try:
        row, ex, steps, effects, count = run(
            [reply("length", calls=[call()])], background=monkeypatch, billed=gateway
        )
        assert row.status == TaskStatus.PARTIAL and ex.usage["tokens"] == 7
        assert not effects and not steps and count == 1
        with session_scope() as s:
            assert usage.used_today(s) == {"tokens": 7, "calls": 1}
        with pytest.raises(usage.BudgetExceeded):
            gateway.chat("tool", [])
    finally:
        gateway._client.close()
        with engine().begin() as c:
            c.execute(text("TRUNCATE model_usage"))


def test_legacy_no_parameter_call_and_distinct_call_ids_still_work():
    row, ex, steps, effects, count = run(
        [
            reply("tool_calls", calls=[call("empty", args=""), call("second", args='{"n":2}')]),
            reply("stop", "OK"),
        ]
    )
    assert row.status == TaskStatus.SUCCEEDED and row.result == {"answer": "OK"}
    assert effects == [1, 2] and len(steps) == 4 and count == 2
    assert ex.usage == {"tokens": 14, "tool_actions": 2, "model_calls": 2}
