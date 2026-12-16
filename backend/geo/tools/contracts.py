"""工具契约（12.4）：统一结果外壳、6 种 status、工具注册、目标绑定。"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class Status(StrEnum):
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    NEEDS_USER = "needs_user"
    NEEDS_VERIFICATION = "needs_verification"
    FAILED_RETRYABLE = "failed_retryable"
    FAILED_PERMANENT = "failed_permanent"


class ToolError(BaseModel):
    code: str
    message: str
    retry_after: float | None = None
    recovery_hint: str | None = None


class Usage(BaseModel):
    actual_cost: float | None = None
    currency: str | None = None


class ToolResult(BaseModel):
    tool_call_id: str
    operation_id: str
    status: Status
    result: dict[str, Any] = Field(default_factory=dict)
    artifact_refs: list[str] = Field(default_factory=list)
    observed_state: dict[str, Any] = Field(default_factory=dict)
    usage: Usage = Field(default_factory=Usage)
    next_hint: str | None = None
    error: ToolError | None = None

    @property
    def may_retry_write(self) -> bool:
        """needs_verification 时禁止重试写入（12.4、10.5）。"""
        return self.status != Status.NEEDS_VERIFICATION


class ToolContext(BaseModel):
    """每次调用的运行上下文。写入目标只来自任务配置（12.8），不来自模型参数或网页内容。"""

    task_id: str | None = None
    execution_id: str | None = None
    allowed_targets: frozenset[str] = frozenset()  # 任务配置里允许写入的目标
    extra: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(arbitrary_types_allowed=True)


class Tool:
    def __init__(
        self,
        name: str,
        description: str,
        params: type[BaseModel],
        fn: Callable[[BaseModel, ToolContext], ToolResult | dict | None],
        *,
        writes: bool = False,
    ):
        self.name, self.description, self.params, self.fn, self.writes = (
            name,
            description,
            params,
            fn,
            writes,
        )

    def schema(self) -> dict:
        """OpenAI 兼容的 tools 条目。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.params.model_json_schema(),
            },
        }


def _fail(call_id: str, status: Status, code: str, message: str, **kw) -> ToolResult:
    return ToolResult(
        tool_call_id=call_id,
        operation_id=str(uuid.uuid4()),
        status=status,
        error=ToolError(code=code, message=message, **kw),
    )


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"重复注册：{tool.name}")
        self._tools[tool.name] = tool

    def schemas(self) -> list[dict]:
        return [t.schema() for t in self._tools.values()]

    def execute(self, name: str, raw_args: str, ctx: ToolContext, call_id: str) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return _fail(call_id, Status.FAILED_PERMANENT, "unknown_tool", f"未注册的工具：{name}")
        try:
            args = tool.params.model_validate_json(raw_args or "{}")
        except ValidationError:
            # Pydantic 默认文本包含原始输入，不能写入任务记录或回灌模型。
            return _fail(
                call_id, Status.FAILED_PERMANENT, "invalid_args", "请按工具定义核对字段和类型"
            )
        if tool.writes:
            # 写入目标只认任务配置：参数里若带 target，必须在 allowed_targets 内
            target = getattr(args, "target", None)
            if target is None or target not in ctx.allowed_targets:
                return _fail(
                    call_id,
                    Status.FAILED_PERMANENT,
                    "target_not_allowed",
                    "写入目标不在本任务配置的允许范围内",
                )
        try:
            out = tool.fn(args, ctx)
        except Exception as e:  # noqa: BLE001 未知异常：写入工具结果不明，读取工具可重试
            st = Status.NEEDS_VERIFICATION if tool.writes else Status.FAILED_RETRYABLE
            return _fail(call_id, st, "tool_exception", f"工具执行异常（{type(e).__name__}）")
        if isinstance(out, ToolResult):
            out.tool_call_id = call_id
            return out
        return ToolResult(
            tool_call_id=call_id,
            operation_id=str(uuid.uuid4()),
            status=Status.SUCCEEDED,
            result=out or {},
        )
