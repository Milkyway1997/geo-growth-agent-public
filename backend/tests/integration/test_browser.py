import http.server
import threading

import pytest

from geo.runners import browser as B
from geo.runners.browser import BrowserSession

PAGE = b"""<html><title>t</title><body>
<div id=ov style="position:fixed;top:0;left:0;width:100%;height:100%;background:#fff;z-index:9">
<button id=close onclick="document.getElementById('ov').remove()">\xe5\x85\xb3\xe9\x97\xad\xe5\xbc\xb9\xe7\xaa\x97</button></div>
<input id=q placeholder="search"><button onclick="document.getElementById('out').innerText='ANSWER:'+document.getElementById('q').value;document.cookie='sid=abc;max-age=3600'">go</button>
<div id=out></div><script>document.title=document.cookie||'nocookie'</script></body></html>"""


@pytest.fixture(scope="module")
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/"
    srv.shutdown()


@pytest.fixture
def prof(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "PROFILES_DIR", tmp_path)
    return "p1"


def _ref(obs, text):
    return next(e["ref"] for e in obs["elements"] if text in e["text"] or e["name"] == text)


def test_popup_then_fill_and_profile_persists(site, prof):
    s = BrowserSession(prof)
    try:
        s.goto(site)
        o = s.observe()
        s.act("click", _ref(o, "关闭弹窗"))  # 处理弹窗后重新观察
        o = s.observe()
        s.act("fill", _ref(o, "q"), "云弦谷")
        s.act("click", _ref(o, "go"))
        assert "ANSWER:云弦谷" in s.extract_text()
    finally:
        s.close()
    s2 = BrowserSession(prof)  # 重启后同一 profile 复用 cookie
    try:
        assert "sid=abc" in s2.goto(site)["title"]
    finally:
        s2.close()


def test_human_takeover_blocks_agent_and_input_reaches_page(site, prof):
    s = BrowserSession(prof)
    try:
        s.goto(site)
        o = s.observe()
        s.act("click", _ref(o, "关闭弹窗"))
        s.take_control()
        with pytest.raises(PermissionError):
            BrowserSession.human_input(
                type("X", (), {"control_owner": "agent"})(), {"type": "key", "key": "a"}
            )
        box = s.call(lambda p: p.locator("#q").bounding_box())
        s.human_input({"type": "click", "x": box["x"] + 5, "y": box["y"] + 5})
        s.human_input({"type": "type", "text": "人工输入"})
        s.return_control()
        assert s.call(lambda p: p.input_value("#q")) == "人工输入"
        assert any(e["name"] == "q" for e in s.observe()["elements"])  # 归还后 Agent 重读页面
    finally:
        s.close()


def test_recovers_when_active_page_closed(site, prof):
    """人类手动关闭当前标签后，Agent 的截图/操作应切到仍打开的标签而不是 500。"""
    s = BrowserSession(prof)
    try:
        s.goto(site)
        s.call(lambda p: p.context.new_page())  # 另开一个标签
        s.call(lambda p: p.close())  # 关闭当前活动页
        b64 = s.screenshot_b64()
        assert isinstance(b64, str) and len(b64) > 100
        s.goto(site)  # 之后的导航仍在可用标签上进行
        assert "ANSWER" not in s.extract_text()  # 新标签是空白页，能正常读取
    finally:
        s.close()
