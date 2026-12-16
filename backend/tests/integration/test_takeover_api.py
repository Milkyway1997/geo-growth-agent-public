"""接管全链路（4.3.1）：人类代理客户端经 API 通道 接管→点击/输入→归还→续跑，Agent 重读页面。
模型用脚本网关保证确定性；浏览器、PG、接管通道均为真实。"""

import base64
import http.server
import threading
import time

from fastapi.testclient import TestClient
from sqlalchemy import text

import geo.api.app as A
from geo.model_gateway.gateway import ChatResult, ToolCall, Usage
from geo.runners import browser as B
from geo.storage.db import engine

PAGE = b"<html><title>login</title><body><h1>need login</h1><input id=u placeholder=user style='width:200px;height:30px'></body></html>"


class Script:
    def __init__(self):
        self.i = 0

    def chat(self, purpose, messages, **kw):
        def tc(name, args):
            return ChatResult(
                purpose=purpose,
                provider="t",
                model="m",
                usage=Usage(total_tokens=5),
                tool_calls=[ToolCall(id=f"c{self.i}", name=name, arguments=args)],
            )

        self.i += 1
        last_tool = next((m for m in reversed(messages) if m["role"] == "tool"), None)
        if self.i == 1:
            return tc("browser_goto", f'{{"url": "{A.TEST_URL}"}}')
        if self.i == 2:
            return tc("request_human", '{"reason": "需要登录，请在页面输入用户名"}')
        if self.i == 3:
            return tc("browser_observe", "{}")
        return ChatResult(
            purpose=purpose,
            provider="t",
            model="m",
            usage=Usage(total_tokens=5),
            content="AGENT_SAW:" + (last_tool["content"] if last_tool else ""),
        )


def test_human_proxy_takeover_then_agent_continues(tmp_path, monkeypatch):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    A.TEST_URL = f"http://127.0.0.1:{srv.server_port}/"
    monkeypatch.setattr(B, "PROFILES_DIR", tmp_path)
    monkeypatch.setattr(A, "gateway_factory", Script)
    with engine().begin() as c:
        c.execute(text("TRUNCATE operation_record, task_step, task_execution, task CASCADE"))
    try:
        with TestClient(A.app) as c:
            tid = c.post("/api/tasks", json={"goal": "登录后读取页面"}).json()["id"]
            for _ in range(60):
                d = c.get(f"/api/tasks/{tid}").json()
                if d["status"] == "waiting_user":
                    break
                time.sleep(0.5)
            assert d["status"] == "waiting_user" and "需要登录" in d["status_reason"]
            # 接管前输入被拒
            assert c.post("/api/session/input", json={"type": "key", "key": "a"}).status_code == 409
            assert c.post("/api/session/takeover").json()["control_owner"] == "human"
            f = c.get("/api/session/frame").json()
            assert base64.b64decode(f["jpeg_b64"])[:2] == b"\xff\xd8"  # 真实 JPEG 帧
            # 输入框在页面左上区域；点击后输入
            box = A._worker.get_session().call(lambda p: p.locator("#u").bounding_box())
            c.post(
                "/api/session/input", json={"type": "click", "x": box["x"] + 10, "y": box["y"] + 10}
            )
            c.post("/api/session/input", json={"type": "type", "text": "alice"})
            assert c.post("/api/session/return").json()["control_owner"] == "agent"
            c.post(f"/api/tasks/{tid}/resume")
            for _ in range(60):
                d = c.get(f"/api/tasks/{tid}").json()
                if d["status"] in ("succeeded", "failed", "partial"):
                    break
                time.sleep(0.5)
            assert d["status"] == "succeeded", d
            assert "alice" in A._worker.get_session().call(lambda p: p.input_value("#u"))
            steps = [s["tool"] for s in d["steps"] if s["kind"] == "tool"]
            assert steps == ["browser_goto", "request_human", "browser_observe"]
    finally:
        srv.shutdown()
