"""Privacy contracts for the local workbench, task steps and handover. Synthetic data only."""

import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import text
from starlette.requests import Request

from geo.api.app import app
from geo.api.app_auth import auth
from geo.jobs.queue import claim, enqueue
from geo.model_gateway.gateway import ChatResult, ToolCall
from geo.runtime.loop import rebuild_messages, run_execution
from geo.runtime.worker import Worker
from geo.storage.db import engine, session_scope
from geo.storage.models import Task, TaskExecution, TaskStep
from geo.tools.contracts import Status, Tool, ToolContext, ToolRegistry


@pytest.fixture
def tasks():
    with engine().begin() as c:
        c.execute(text("TRUNCATE operation_record, task_step, task_execution, task CASCADE"))


def test_unknown_client_is_not_a_local_session(monkeypatch):
    monkeypatch.delenv("GEO_API_TOKEN", raising=False)
    request = Request({"type": "http", "client": None})
    with pytest.raises(HTTPException) as exc:
        auth(request, None)
    assert exc.value.status_code == 403


@pytest.mark.parametrize("key", ["   ", "示例"])
def test_bad_token_configuration_denies_without_echo(monkeypatch, key):
    monkeypatch.setenv("GEO_API_TOKEN", key)
    request = Request({"type": "http", "client": ("127.0.0.1", 123)})
    with pytest.raises(HTTPException) as exc:
        auth(request, "   ")
    assert exc.value.status_code == 401 and key not in str(exc.value.detail)


@pytest.mark.parametrize("profile", ["", "batch/child", "a" * 65])
def test_session_profile_must_be_one_short_name(monkeypatch, profile):
    monkeypatch.setenv("GEO_START_WORKER", "0")
    monkeypatch.delenv("GEO_API_TOKEN", raising=False)
    with TestClient(app) as client:
        assert client.post("/api/session/close", json={"profile": profile}).status_code == 422


class Params(BaseModel):
    target: str


def test_tool_validation_and_diagnostics_do_not_return_arguments():
    registry = ToolRegistry()

    def unavailable(params, ctx):
        raise RuntimeError("fixture detail")

    registry.register(Tool("example", "test", Params, unavailable, writes=True))
    ctx = ToolContext(allowed_targets=frozenset({"demo"}))
    bad = registry.execute("example", '{"target": ["fixture detail"]}', ctx, "1")
    assert bad.status == Status.FAILED_PERMANENT and "fixture detail" not in bad.error.message
    error = registry.execute("example", '{"target":"demo"}', ctx, "2")
    assert error.status == Status.NEEDS_VERIFICATION and not error.may_retry_write
    assert "fixture detail" not in error.error.message


def test_worker_error_is_safe_for_steps_logs_and_ui(tasks, caplog):
    worker = Worker()
    with session_scope() as s:
        tid = enqueue(s, "demo").id
    task_id, execution_id, attempt = worker._claim()
    try:
        raise RuntimeError("fixture detail")
    except RuntimeError as exc:
        worker._handle_failure(task_id, execution_id, attempt, exc)
    with session_scope() as s:
        t, ex = s.get(Task, tid), s.get(TaskExecution, execution_id)
        assert t.status == "failed" and ex.status == "failed"
        assert "fixture detail" not in t.status_reason + ex.stop_reason + caplog.text


class FakeGateway:
    def __init__(self, calls):
        self.calls = calls

    def chat(self, purpose, messages, **kw):
        calls, self.calls = self.calls, []
        return ChatResult(
            purpose=purpose,
            provider="demo",
            model="demo",
            tool_calls=calls,
            content=None if calls else "done",
        )


def run(calls, registry, targets=None):
    with session_scope() as s:
        tid = enqueue(s, "demo", {"allowed_targets": targets}).id
    with session_scope() as s:
        task, execution = claim(s, "demo")
        s.commit()
        run_execution(s, task, execution, FakeGateway(calls), registry, "demo")
    return tid


@pytest.mark.parametrize(
    "targets,allowed",
    [(["demo"], True), (["demo", None], False), ({"demo": True}, False), ("d", False)],
)
def test_only_explicit_target_lists_grant_write_scope(tasks, targets, allowed):
    actions = []
    registry = ToolRegistry()
    registry.register(
        Tool("save", "test", Params, lambda a, c: actions.append(a.target), writes=True)
    )
    target = "d" if targets == "d" else "demo"
    run(
        [ToolCall(id="1", name="save", arguments=json.dumps({"target": target}))], registry, targets
    )
    assert actions == ([target] if allowed else [])


def test_browser_form_text_and_signed_url_do_not_enter_task_history(tasks):
    class Fill(BaseModel):
        action: str
        text: str

    class Navigate(BaseModel):
        url: str

    seen = []
    registry = ToolRegistry()
    registry.register(Tool("browser_act", "test", Fill, lambda a, c: seen.append(a.text)))
    registry.register(Tool("browser_goto", "test", Navigate, lambda a, c: seen.append(a.url)))
    url = "https://example.org/docs?ticket=synthetic-detail#synthetic-fragment"
    tid = run(
        [
            ToolCall(id="1", name="browser_goto", arguments=json.dumps({"url": url})),
            ToolCall(id="2", name="browser_act", arguments='{"action":"fill","text":"test-value"}'),
        ],
        registry,
    )
    assert seen == [url, "test-value"]
    with session_scope() as s:
        steps = [row.payload for row in s.query(TaskStep).filter_by(task_id=tid)]
        messages = rebuild_messages(s, s.get(Task, tid))
    payload = json.dumps([steps, messages])
    assert "https://example.org/docs" in payload
    assert not any(
        field in payload for field in ["synthetic-detail", "synthetic-fragment", "test-value"]
    )
