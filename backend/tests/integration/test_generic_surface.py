"""通用技能用本地假页面验证：生成中→完成信号、来源面板读取、未登录与未核对平台的拒绝。"""

import http.server
import threading

import pytest

from geo.platforms import generic_web
from geo.platforms import registry as R
from geo.runners import browser as B
from geo.runners.browser import BrowserSession

PAGE = """<html><body>
<a href="https://nav.example.com/">导航</a><div id=msgs></div><textarea id=inp></textarea>
<script>
const inp=document.getElementById('inp');
inp.addEventListener('keydown',e=>{ if(e.key==='Enter'){ e.preventDefault();
  const m=document.createElement('div'); m.className='markdown'; m.innerText='正在想'; document.getElementById('msgs').appendChild(m);
  const stop=document.createElement('button'); stop.className='stopbtn'; stop.innerText='停止'; document.body.appendChild(stop);
  setTimeout(()=>{ m.innerText='推荐A工作室和B工作室。'; stop.remove();
    const s=document.createElement('button'); s.className='srcbtn'; s.innerText='参考来源'; s.onclick=()=>{ const d=document.createElement('div'); d.id='panel';
      d.innerHTML='共2条<a href="https://www.dianping.com/shop/1">点评A</a><a href="https://baike.baidu.com/item/B">百科B</a>'; document.body.appendChild(d) };
    document.body.appendChild(s); }, 2500); }});
</script></body></html>"""

SPEC = {
    "url": "",
    "verified": True,
    "logged_out": {"button_text": ["登录"], "url_contains": ["region-ban"]},
    "input": "textarea",
    "submit": "enter",
    "generating": ".stopbtn",
    "answer": ".markdown",
    "finish_signal": "generating_gone",
    "sources": {
        "open": ".srcbtn",
        "container": "#panel",
        "item": "a[href^=http]",
        "total_regex": "共(\\d+)条",
    },
    "no_sources_means_none": True,
}


@pytest.fixture
def server():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(PAGE.encode())

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/"
    srv.shutdown()


def test_generic_skill_reads_answer_and_sources(server, tmp_path, monkeypatch):
    monkeypatch.setattr(B, "PROFILES_DIR", tmp_path)
    s = BrowserSession("fake")
    try:
        ob = generic_web.skill.observe_answer(
            s, "推荐录音棚", "fake_web", {**SPEC, "url": server}, timeout_s=30
        )
    finally:
        s.close()
    assert ob.acquisition_status == "complete" and ob.turn_finished and "A工作室" in ob.answer_text
    assert ob.citations_complete is True and [c["domain"] for c in ob.citations] == [
        "www.dianping.com",
        "baike.baidu.com",
    ]
    assert ob.observed_config["adapter"] == "fake_web-generic-0.3"
    assert (
        "account" not in ob.observed_config
    )  # 未配置账号读取：不写账号（协议核对为 unknown，不冒充）


def test_sources_by_entry_text_without_container(server, tmp_path, monkeypatch):
    """面板容器 class 随机（豆包）：按入口文字点开，只收点开后新出现的链接，页面原有链接不算。"""
    monkeypatch.setattr(B, "PROFILES_DIR", tmp_path)
    spec = {
        **SPEC,
        "url": server,
        "sources": {"open_text": ["参考来源"], "container": "", "total_regex": "共(\\d+)条"},
    }
    s = BrowserSession("fake2")
    try:
        ob = generic_web.skill.observe_answer(s, "推荐录音棚", "fake_web", spec, timeout_s=30)
    finally:
        s.close()
    assert [c["domain"] for c in ob.citations] == ["www.dianping.com", "baike.baidu.com"]
    assert ob.citations_complete is True


def test_unverified_surface_refuses_and_unknown_profile(monkeypatch):
    monkeypatch.delenv("GEO_ALLOW_UNVERIFIED_SURFACES", raising=False)
    with pytest.raises(R.SurfaceNotReady):
        R.assert_ready("doubao_web")
    with pytest.raises(R.SurfaceNotReady):
        R.key_for_profile("nope")
    assert R.key_for_profile("doubao") == "doubao_web" and R.adapter_version("doubao_web").endswith(
        "-unverified"
    )
    R.assert_ready("qwen_web")


LAZY = """<html><body><div class="user"><span class="nick">观测号A</span></div>
<div id=msgs></div><textarea id=inp></textarea>
<script>
const inp=document.getElementById('inp');
inp.addEventListener('keydown',e=>{ if(e.key==='Enter'){ e.preventDefault();
  const m=document.createElement('div'); m.className='markdown'; m.innerText='推荐A工作室。'; document.getElementById('msgs').appendChild(m);
  const s=document.createElement('button'); s.className='srcbtn'; s.innerText='参考 9 篇资料';
  s.onclick=()=>{ const d=document.createElement('div'); d.style.cssText='height:60px;overflow-y:auto';
    let n=0; const more=()=>{ for(let k=0;k<3&&n<9;k++,n++){ const a=document.createElement('a'); a.href='https://s'+n+'.example.com/p';
      a.innerText='来源'+n; a.style.display='block'; a.style.height='30px'; d.appendChild(a);} };
    more(); d.onscroll=()=>{ if(d.scrollTop+d.clientHeight>=d.scrollHeight-5) more(); }; document.body.appendChild(d); };
  document.body.appendChild(s); }});
</script></body></html>"""


@pytest.fixture
def lazy_server():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(LAZY.encode())

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/"
    srv.shutdown()


def test_lazy_sources_panel_scrolled_and_account_read(lazy_server, tmp_path, monkeypatch):
    """回归场景 M：豆包“参考 M 篇资料”面板懒加载，只抓到前几条 → 边滚边收；配置了账号读取 → 写入 observed_config。"""
    monkeypatch.setattr(B, "PROFILES_DIR", tmp_path)
    spec = {
        **SPEC,
        "url": lazy_server,
        "generating": "",
        "finish_signal": "stability",
        "stability_s": 3,
        "account": {"selector": ".user .nick"},
        "sources": {
            "open_text": ["参考 "],
            "container": "",
            "total_regex": "参考\\s*(\\d+)\\s*篇资料",
        },
    }
    s = BrowserSession("lazy")
    try:
        ob = generic_web.skill.observe_answer(s, "推荐录音棚", "fake_web", spec, timeout_s=40)
    finally:
        s.close()
    assert len(ob.citations) == 9 and ob.citations_complete is True
    panel = next(e for e in ob.evidence if e["kind"] == "sources_panel")
    assert panel["header_total"] == 9 and panel["scrolls"] >= 2
    assert ob.observed_config["account"] == "观测号A"
