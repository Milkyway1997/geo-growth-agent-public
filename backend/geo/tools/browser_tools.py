"""浏览器工具：把 BrowserSession 注册为统一契约的工具。"""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel

from geo.runners.browser import BrowserSession
from geo.tools.contracts import Status, Tool, ToolContext, ToolError, ToolRegistry, ToolResult


class Goto(BaseModel):
    url: str


class Observe(BaseModel):
    pass


class Act(BaseModel):
    action: Literal["click", "fill", "press", "scroll"]
    ref: int | None = None
    text: str | None = None


class Extract(BaseModel):
    selector: str | None = None


class RequestHuman(BaseModel):
    reason: str


def _human_block(controlled: bool) -> ToolResult:
    return ToolResult(
        tool_call_id="",
        operation_id=str(uuid.uuid4()),
        status=Status.NEEDS_USER,
        error=ToolError(
            code="human_in_control" if controlled else "human_required",
            message="人工接管中，等待归还控制权" if controlled else "该操作需要人工在浏览器中完成",
            recovery_hint="归还后重新观察页面",
        ),
    )


def register_browser_tools(reg: ToolRegistry, sess: BrowserSession) -> None:
    def guard(fn):
        def wrapped(a, c: ToolContext):
            if sess.control_owner == "human":
                return _human_block(True)
            try:
                return fn(a, c)
            except PermissionError:
                return _human_block(sess.control_owner == "human")

        return wrapped

    reg.register(
        Tool(
            "request_human",
            "遇到验证码、安全验证、扫码或需要登录时调用：任务转为等待人工接管。不要尝试绕过验证。",
            RequestHuman,
            lambda a, c: ToolResult(
                tool_call_id="",
                operation_id=str(uuid.uuid4()),
                status=Status.NEEDS_USER,
                error=ToolError(
                    code="human_required",
                    message=a.reason[:300],
                    recovery_hint="人在接管页完成后归还控制权，任务从当前页面继续",
                ),
            ),
        )
    )
    reg.register(Tool("browser_goto", "打开网址", Goto, guard(lambda a, c: sess.goto(a.url))))
    reg.register(
        Tool(
            "browser_observe",
            "读取当前页面：标题、可交互元素（含 ref）和正文",
            Observe,
            guard(lambda a, c: sess.observe()),
        )
    )
    reg.register(
        Tool(
            "browser_act",
            "对 ref 指定的元素点击/填写/按键，或滚动页面",
            Act,
            guard(lambda a, c: sess.act(a.action, a.ref, a.text)),
        )
    )
    reg.register(
        Tool(
            "browser_extract",
            "提取页面或某个选择器的文本",
            Extract,
            guard(lambda a, c: {"text": sess.extract_text(a.selector)[:6000]}),
        )
    )
