"""Worker handoff using a real disposable ledger and a synchronous, offline gateway."""

import threading
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from geo.jobs import queue
from geo.model_gateway.gateway import ChatResult, ModelError, ToolCall, Usage
from geo.model_gateway.usage import BudgetExceeded
from geo.runtime import loop, worker
from geo.runtime.loop import pause, rebuild_messages, resume, run_execution
from geo.runtime.worker import Worker
from geo.storage.db import engine, session_scope
from geo.storage.models import Task, TaskExecution, TaskStatus, TaskStep
from geo.tools.contracts import Status, Tool, ToolRegistry, ToolResult


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(text("TRUNCATE task CASCADE"))


def start():
    with session_scope() as s:
        tid = queue.enqueue(s, "fixture").id
    with session_scope() as s:
        task, execution = queue.claim(s, "first")
        assert task.id == tid and execution.attempt == 1
        return tid, execution.id


def interrupt(tid, command):
    """Exercise the normal UI/claim transaction during a slow gateway or tool."""
    with session_scope() as other:
        other.execute(text("SET LOCAL lock_timeout = '400ms'"))
        if command == "pause":
            assert pause(other, tid)
        elif command == "cancel":
            row = other.get(Task, tid, with_for_update=True)
            row.status, row.status_reason = TaskStatus.CANCELLED, "user"
            row.version += 1
        else:
            row = other.get(Task, tid, with_for_update=True)
            row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=2)
            if command != "expire":
                latest, replacement = queue.claim(other, command)
                assert latest.id == tid and replacement.attempt == 2
                return replacement.id


def response(*names):
    return ChatResult(
        purpose="tool",
        provider="mock",
        model="fixture",
        usage=Usage(total_tokens=10),
        content=None if names else "finished",
        tool_calls=[ToolCall(id=f"id{i}", name=n, arguments="{}") for i, n in enumerate(names)],
    )


class Gateway:
    def __init__(self, script):
        self.script = list(script)
        self.requests = []

    def chat(self, purpose, messages, **kwargs):
        self.requests.append(list(messages))
        return self.script.pop(0)()


class NoArgs(BaseModel):
    pass


def tools(actions, callback=None):
    registry = ToolRegistry()

    def record(params, ctx):
        actions.append("applied")
        if callback:
            callback()
        return {"done": True}

    registry.register(Tool("step", "synthetic action", NoArgs, record))
    return registry


def direct(tid, eid, gateway, registry, worker_id="first"):
    with session_scope() as s:
        return run_execution(
            s, s.get(Task, tid), s.get(TaskExecution, eid), gateway, registry, worker_id
        )


def background(monkeypatch, tid, eid, gateway, registry):
    worker = Worker(gateway, worker_id="first")
    monkeypatch.setattr(worker, "_build_registry", lambda: registry)
    worker._execute(tid, eid, 1)


@pytest.mark.parametrize("command,status", [("pause", "paused"), ("cancel", "cancelled")])
def test_control_change_during_final_answer_wins(command, status):
    tid, eid = start()

    def slow():
        interrupt(tid, command)
        return response()

    assert direct(tid, eid, Gateway([slow]), tools([])) == status
    with session_scope() as s:
        task, ex = s.get(Task, tid), s.get(TaskExecution, eid)
        assert task.status == ex.status == status
        assert task.status_reason == "user" and task.result is None
        assert not s.scalars(select(TaskStep)).all()


@pytest.mark.parametrize("command", ["pause", "cancel"])
def test_control_change_in_model_does_not_execute_pending_tool(command):
    tid, eid = start()
    actions = []

    def slow():
        interrupt(tid, command)
        return response("step")

    direct(tid, eid, Gateway([slow, response]), tools(actions))
    assert not actions
    with session_scope() as s:
        assert s.get(Task, tid).status_reason == "user"
        if command == "pause":
            assert resume(s, tid)
            steps = s.scalars(select(TaskStep).order_by(TaskStep.seq)).all()
            assert [step.kind for step in steps] == ["model", "tool"]
            assert steps[1].payload["error"]["code"] == "not_executed"
            assert steps[1].payload["executed"] is False
            assert s.get(TaskExecution, eid).usage["tool_actions"] == 0
            replay = rebuild_messages(s, s.get(Task, tid))
            assert "not_executed" in replay[-1]["content"]


@pytest.mark.parametrize("replacement", ["first", "second"])
@pytest.mark.parametrize("proposal", ["answer", "tool", "budget", "quota"])
def test_late_model_result_cannot_mutate_reclaimed_task(replacement, proposal):
    tid, eid = start()
    actions = []
    handed_to = []

    def slow():
        handed_to.append(interrupt(tid, replacement))
        if proposal == "quota":
            raise ModelError("insufficient_quota", "fixture")
        if proposal == "budget":
            raise BudgetExceeded("fixture")
        return response("step") if proposal == "tool" else response()

    gw = Gateway([slow, response])
    direct(tid, eid, gw, tools(actions))
    assert len(gw.requests) == 1 and not actions
    with session_scope() as s:
        task = s.get(Task, tid)
        assert task.status == "running" and task.lease_owner == replacement and task.result is None
        assert s.get(TaskExecution, handed_to[0]).status == "running"
        assert s.get(TaskExecution, eid).ended_at is not None
        assert not s.scalars(select(TaskStep)).all()


@pytest.mark.parametrize("change", ["first", "second", "pause", "cancel", "expire"])
@pytest.mark.parametrize("finalizer", ["failure", "defer"])
def test_worker_finalizers_respect_owner_attempt_and_control_state(change, finalizer):
    tid, eid = start()
    interrupt(tid, change)
    with session_scope() as s:
        row = s.get(Task, tid)
        before = (row.version, row.status, row.status_reason, row.run_after)
    w = Worker(worker_id="first")
    if finalizer == "failure":
        w._handle_failure(tid, eid, 1, ModelError("network", "synthetic"))
    else:
        w._defer(tid, eid, "budget_daily")
    with session_scope() as s:
        row = s.get(Task, tid)
        assert (row.version, row.status, row.status_reason, row.run_after) == before


@pytest.mark.parametrize("reason", ["other_worker", "expired", "replaced"])
def test_old_execution_cannot_start_model_call(reason):
    tid, eid = start()
    if reason != "other_worker":
        interrupt(tid, "expire" if reason == "expired" else "first")
    gw = Gateway([response])
    direct(tid, eid, gw, tools([]), "second" if reason == "other_worker" else "first")
    assert not gw.requests


@pytest.mark.parametrize("mode", ["worker", "direct"])
def test_pause_during_first_tool_does_not_run_remaining_tools(monkeypatch, mode):
    tid, eid = start()
    actions = []
    registry = tools(actions, lambda: interrupt(tid, "pause"))
    gw = Gateway([lambda: response("step", "step"), response])
    if mode == "worker":
        background(monkeypatch, tid, eid, gw, registry)
    else:
        direct(tid, eid, gw, registry)
    assert actions == ["applied"] and len(gw.requests) == 1
    with session_scope() as s:
        steps = s.scalars(select(TaskStep).order_by(TaskStep.seq)).all()
        assert [st.kind for st in steps] == ["model", "tool", "tool"]
        assert steps[1].payload["result"] == {"done": True}
        assert steps[2].payload["error"]["code"] == "not_executed"
        assert s.get(Task, tid).status == TaskStatus.PAUSED


def test_worker_round_persisted_before_next_model_and_external_calls_have_no_connection(
    monkeypatch,
):
    tid, eid = start()
    connection_counts = []
    checkpoints = []

    def first():
        connection_counts.append(engine().pool.checkedout())
        return response("step")

    def second():
        connection_counts.append(engine().pool.checkedout())
        with session_scope() as other:
            other.scalar(select(Task).where(Task.id == tid).with_for_update(nowait=True))
            checkpoints.extend(other.scalars(select(TaskStep.kind).order_by(TaskStep.seq)))
        raise ModelError("network", "synthetic")

    registry = tools([], lambda: connection_counts.append(engine().pool.checkedout()))
    background(monkeypatch, tid, eid, Gateway([first, second]), registry)
    assert checkpoints == ["model", "tool"] and connection_counts == [0, 0, 0]
    with session_scope() as s:
        assert s.get(Task, tid).status == TaskStatus.RETRY_WAIT
        assert s.get(TaskExecution, eid).usage["model_calls"] == 1
        assert [r.kind for r in s.scalars(select(TaskStep).order_by(TaskStep.seq))] == checkpoints


def test_direct_session_never_commits_its_callers_work():
    tid, eid = start()
    with session_scope() as s:
        unrelated = queue.enqueue(s, "another task")
        gateway = Gateway([lambda: response("step"), response])
        result = run_execution(
            s, s.get(Task, tid), s.get(TaskExecution, eid), gateway, tools([]), "first"
        )
        assert result == TaskStatus.SUCCEEDED
        other_id = unrelated.id
        s.rollback()
    with session_scope() as s:
        assert s.get(Task, other_id) is None
        assert s.get(Task, tid).status == TaskStatus.RUNNING
        assert not s.scalars(select(TaskStep)).all()


@pytest.mark.parametrize("change", ["first", "second", "pause", "cancel", "expire"])
def test_outdated_lease_cannot_be_extended(change):
    tid, eid = start()
    interrupt(tid, change)
    with session_scope() as s:
        before = s.get(Task, tid).lease_expires_at
        assert not queue.heartbeat(s, tid, "first", eid)
    with session_scope() as s:
        assert s.get(Task, tid).lease_expires_at == before


def test_heartbeat_extends_lease_during_model_then_exits(monkeypatch):
    tid, eid = start()
    waiting, renewed = threading.Event(), threading.Event()
    renew = queue.heartbeat
    pulses = []

    def observed(*args):
        ok = renew(*args)
        if waiting.is_set() and ok:
            pulses.append(threading.current_thread())
            renewed.set()
        return ok

    def slow():
        with session_scope() as s:
            before = s.get(Task, tid).lease_expires_at
        waiting.set()
        assert renewed.wait(4)
        with session_scope() as s:
            assert s.get(Task, tid, with_for_update=True).lease_expires_at > before
            assert queue.claim(s, "second") is None
        return response()

    monkeypatch.setattr(queue, "LEASE", timedelta(seconds=1.5))
    monkeypatch.setattr(queue, "heartbeat", observed)
    background(monkeypatch, tid, eid, Gateway([slow]), tools([]))
    assert pulses and all(not pulse.is_alive() for pulse in pulses)
    with session_scope() as s:
        assert s.get(Task, tid).status == TaskStatus.SUCCEEDED


def test_heartbeat_has_a_no_progress_limit(monkeypatch, caplog):
    tid, eid = start()
    with session_scope() as s:
        version = s.get(Task, tid).version
    monkeypatch.setattr(queue, "LEASE", timedelta(seconds=1.5))
    monkeypatch.setattr(worker, "MAX_NO_PROGRESS_SECONDS", 0)
    w = Worker(worker_id="first")
    with w._maintain_lease(tid, eid, version):
        (pulse,) = [t for t in threading.enumerate() if t.name == "geo-worker-lease"]
        pulse.join(timeout=4)
        assert not pulse.is_alive()
    assert "stopping lease renewal" in caplog.text


def test_wrong_attempt_cannot_launch_browser_or_finalize(monkeypatch):
    tid, eid = start()
    w = Worker(Gateway([response]), worker_id="first")
    monkeypatch.setattr(w, "_build_registry", lambda: pytest.fail("opened stale session"))
    w._execute(tid, eid, 99)
    w._handle_failure(tid, eid, 99, ModelError("network", "synthetic"))
    with session_scope() as s:
        assert s.get(Task, tid).status == TaskStatus.RUNNING
        assert s.get(TaskExecution, eid).ended_at is None


def test_handoff_inside_tool_stops_batch_without_stale_writes(monkeypatch):
    tid, eid = start()
    actions = []
    gw = Gateway([lambda: response("step", "step")])
    background(monkeypatch, tid, eid, gw, tools(actions, lambda: interrupt(tid, "second")))
    assert actions == ["applied"]
    with session_scope() as s:
        task = s.get(Task, tid)
        ex = s.get(TaskExecution, eid)
        assert task.lease_owner == "second" and task.status == TaskStatus.RUNNING
        assert ex.status == "interrupted" and ex.stop_reason == "lease_expired"
        assert not s.scalars(select(TaskStep)).all()


@pytest.mark.parametrize("mode", ["worker", "direct"])
def test_second_response_cannot_hide_pause_or_erase_complete_round(mode, monkeypatch):
    tid, eid = start()

    def slow_second():
        interrupt(tid, "pause")
        return response()

    gw = Gateway([lambda: response("step"), slow_second])
    if mode == "worker":
        background(monkeypatch, tid, eid, gw, tools([]))
    else:
        direct(tid, eid, gw, tools([]))
    with session_scope() as s:
        row = s.get(Task, tid)
        assert row.status == TaskStatus.PAUSED and row.result is None
        assert s.get(TaskExecution, eid).usage == {
            "model_calls": 2,
            "tokens": 20,
            "tool_actions": 1,
        }
        assert [m["role"] for m in rebuild_messages(s, row)] == [
            "system",
            "user",
            "assistant",
            "tool",
        ]


def test_needs_user_pairs_replay_without_executing_unissued_calls(monkeypatch):
    tid, eid = start()
    actions = []
    registry = tools(actions)
    human = ToolResult(tool_call_id="", operation_id="fake", status=Status.NEEDS_USER)
    registry.register(Tool("human", "fixture", NoArgs, lambda a, c: human))
    gw = Gateway([lambda: response("human", "step")])
    background(monkeypatch, tid, eid, gw, registry)
    assert not actions
    with session_scope() as s:
        row = s.get(Task, tid)
        assert row.status == TaskStatus.WAITING_USER and resume(s, tid)
        history = rebuild_messages(s, row)
        assert [m["tool_call_id"] for m in history if m["role"] == "tool"] == ["id0", "id1"]
        assert "not_executed" in history[-1]["content"]
        assert s.get(TaskExecution, eid).usage["tool_actions"] == 1


@pytest.mark.parametrize("missing", ["truncated", "partial", "wrong_id", "other_attempt"])
def test_replay_never_includes_orphan_tool_messages(monkeypatch, missing):
    tid, eid = start()
    with session_scope() as s:
        row, ex = s.get(Task, tid), s.get(TaskExecution, eid)
        model = loop._model_payload(response("step"))
        queue.add_step(s, row, ex, "model", payload=model)
        if missing == "other_attempt":
            row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=2)
            row, ex = queue.claim(s, "second")
        if missing != "partial":
            call_id = "bad" if missing == "wrong_id" else "id0"
            queue.add_step(s, row, ex, "tool", payload={"tool_call_id": call_id})
        queue.add_step(s, row, ex, "model", payload=loop._model_payload(response()))
        if missing == "truncated":
            monkeypatch.setattr(loop, "MAX_REBUILD_STEPS", 2)
        messages = rebuild_messages(s, row)
        assert [m["role"] for m in messages] == ["system", "user", "assistant"]
        assert "须请用户核对" in messages[0]["content"]
        assert messages[-1]["content"] == "finished"


def test_failed_database_finalizer_does_not_kill_worker_or_replay_task(monkeypatch, caplog):
    tid, eid = start()
    with session_scope() as s:
        other_id = queue.enqueue(s, "another fixture").id
        other, ex = queue.claim(s, "first")
        assert other.id == other_id
        claims = [(tid, eid, 1), (other.id, ex.id, 1)]

    def claim():
        if claims:
            return claims.pop(0)
        w._stop.set()
        return None

    def transient():
        raise ModelError("network", "synthetic")

    def unavailable(*args):
        raise SQLAlchemyError("private fixture detail")

    gw = Gateway([transient, response])
    w = Worker(gw, worker_id="first", idle_seconds=0)
    monkeypatch.setattr(w, "_claim", claim)
    monkeypatch.setattr(w, "_build_registry", lambda: tools([]))
    monkeypatch.setattr(w, "_handle_failure", unavailable)
    w._loop()
    assert len(gw.requests) == 2 and "private fixture detail" not in caplog.text
    with session_scope() as s:
        assert s.get(Task, tid).status == TaskStatus.RUNNING
        assert s.get(Task, other_id).status == TaskStatus.SUCCEEDED


def test_expired_attempt_cannot_launch_tool_even_before_reclaim(monkeypatch):
    tid, eid = start()
    actions = []

    def slow():
        interrupt(tid, "expire")
        return response("step")

    background(monkeypatch, tid, eid, Gateway([slow]), tools(actions))
    assert actions == []
    with session_scope() as s:
        assert s.get(Task, tid).status == TaskStatus.RUNNING
        assert not s.scalars(select(TaskStep)).all()
        task, replacement = queue.claim(s, "second")
        assert task.id == tid and replacement.attempt == 2
