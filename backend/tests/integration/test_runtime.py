import pytest
from pydantic import BaseModel
from sqlalchemy import text

from geo.jobs.queue import claim, enqueue
from geo.model_gateway.gateway import ChatResult, ModelError, ToolCall, Usage
from geo.runtime.loop import pause, rebuild_messages, resume, run_execution
from geo.runtime.worker import Worker
from geo.storage.db import engine, session_scope
from geo.storage.models import Task, TaskExecution, TaskStatus, TaskStep
from geo.tools.contracts import Tool, ToolRegistry


class P(BaseModel):
    q: str


class ScriptedGateway:
    """脚本化网关，只用于确定性测试运行循环逻辑；真实模型见 tests/live。"""

    def __init__(self, script):
        self.script, self.seen = list(script), []

    def chat(self, purpose, messages, **kw):
        self.seen.append(len(messages))
        return self.script.pop(0) if len(self.script) > 1 else self.script[0]


def call(q="a", i="1"):
    return ChatResult(
        purpose="tool",
        provider="t",
        model="m",
        usage=Usage(total_tokens=10),
        tool_calls=[ToolCall(id=i, name="look", arguments=f'{{"q":"{q}"}}')],
    )


def done(text="ok"):
    return ChatResult(
        purpose="tool", provider="t", model="m", content=text, usage=Usage(total_tokens=5)
    )


def reg():
    r = ToolRegistry()
    r.register(Tool("look", "看", P, lambda a, c: {"seen": a.q}))
    return r


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(text("TRUNCATE operation_record, task_step, task_execution, task CASCADE"))


def run(gw, spec=None):
    with session_scope() as s:
        tid = enqueue(s, "目标", spec or {}).id
    with session_scope() as s:
        t, ex = claim(s, "w")
        s.commit()
        return tid, run_execution(s, t, ex, gw, reg(), "w")


def test_multistep_success_persists_steps():
    tid, st = run(ScriptedGateway([call("a", "1"), call("b", "2"), done("最终")]))
    assert st == TaskStatus.SUCCEEDED
    with session_scope() as s:
        t = s.get(Task, tid)
        assert t.result == {"answer": "最终"}
        assert [
            x.kind for x in s.query(TaskStep).filter_by(task_id=tid).order_by(TaskStep.created_at)
        ] == ["model", "tool", "model", "tool", "model"]


def test_step_budget_stops_with_reason_and_other_task_unaffected():
    tid, st = run(
        ScriptedGateway([call("a", "1"), call("b", "2"), call("c", "3")]),
        {"budget": {"max_steps": 2}},
    )
    assert st == TaskStatus.PARTIAL
    with session_scope() as s:
        assert s.get(Task, tid).status_reason == "budget_steps"
    _tid2, st2 = run(ScriptedGateway([done()]))
    assert st2 == TaskStatus.SUCCEEDED


def test_no_progress_detected():
    _, st = run(ScriptedGateway([call("same", "1")]), {"budget": {"max_steps": 50}})
    assert st == TaskStatus.PARTIAL


def test_long_rate_limit_error_persists_retry_and_does_not_leave_task_running():
    worker = Worker()
    with session_scope() as s:
        tid = enqueue(s, "临时限流").id
    task_id, execution_id, attempt = worker._claim()
    worker._handle_failure(
        task_id, execution_id, attempt, ModelError("rate_limit", "限流" * 100, 429)
    )
    with session_scope() as s:
        t, ex = s.get(Task, tid), s.get(TaskExecution, execution_id)
        assert t.status == TaskStatus.RETRY_WAIT and t.run_after is not None
        assert len(t.status_reason) > 64
        assert ex.status == "failed" and ex.ended_at is not None
        assert ex.stop_reason == t.status_reason[:64]


def test_provider_quota_preserves_progress_and_can_resume():
    class ExhaustedGateway:
        def chat(self, purpose, messages, **kw):
            if not any(m["role"] == "tool" for m in messages):
                return call()
            raise ModelError("insufficient_quota", "供应商额度已用完", 429)

    tid, status = run(ExhaustedGateway())
    assert status == TaskStatus.PAUSED
    with session_scope() as s:
        assert "额度" in s.get(Task, tid).status_reason
        assert claim(s, "w") is None
        assert resume(s, tid)
    with session_scope() as s:
        t, ex = claim(s, "w")
        assert ex.attempt == 2
        assert any(m["role"] == "tool" for m in rebuild_messages(s, t))
        assert (
            run_execution(s, t, ex, ScriptedGateway([done()]), reg(), "w") == TaskStatus.SUCCEEDED
        )


def test_pause_resume_keeps_prior_steps_and_new_attempt():
    with session_scope() as s:
        tid = enqueue(s, "目标").id
    with session_scope() as s:
        t, ex = claim(s, "w")
        s.commit()
        gw = ScriptedGateway([call("a", "1"), done("好")])

        class PausingGw(ScriptedGateway):
            def chat(self, *a, **k):
                r = super().chat(*a, **k)
                if len(self.seen) == 1:  # 第一次模型调用后，UI 请求暂停
                    with session_scope() as s2:
                        pause(s2, tid)
                return r

        st = run_execution(s, t, ex, PausingGw(gw.script), reg(), "w")
        assert st == TaskStatus.PAUSED
    with session_scope() as s:
        n_before = s.query(TaskStep).filter_by(task_id=tid).count()
        assert n_before == 2
        resume(s, tid)
    with session_scope() as s:
        t, ex = claim(s, "w2")
        s.commit()
        assert ex.attempt == 2
        msgs = rebuild_messages(s, t)
        assert any(m["role"] == "tool" for m in msgs)  # 已有结果未丢
        st = run_execution(s, t, ex, ScriptedGateway([done("好")]), reg(), "w2")
        assert st == TaskStatus.SUCCEEDED
