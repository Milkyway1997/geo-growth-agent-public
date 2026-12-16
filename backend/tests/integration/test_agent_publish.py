"""Agent 浏览器发布：本地假创作后台验证 验证码暂停→续跑、只点一次提交、回读登记、草稿模式与写入开关。"""

import http.server
import json
import threading
from urllib.parse import urlparse

import pytest
from sqlalchemy import select, text

from geo.content import media as M
from geo.publish import agent as A
from geo.publish.manual import recheck
from geo.publish.targets import WriteRefused
from geo.runners import browser as B
from geo.runners.browser import BrowserSession
from geo.storage.db import engine, session_scope
from geo.storage.models import (
    ChannelAccount,
    ContentItem,
    ContentVersion,
    Publication,
    PublishOperation,
)
from geo.subjects.service import get_or_create_subject
from tests.content_helpers import GATE_OK
from tests.media_helpers import give_media

TITLE = "情侣对唱录音怎么安排"
BODY = "第一步选好歌曲。\n第二步预约档期，到店试音。\n第三步分轨录制、修音混音后交付。"

EDITOR = """<html><body data-post="%(postcap)s">
<div id=cap style="display:%(cap)s">请完成安全验证</div>
<input id=t placeholder="请输入标题">
<div id=b contenteditable=true style="min-height:40px"></div>
<input id=f type=file accept="image/*" multiple>
<div id=thumbs></div>
<label><span id=ai>AI创作声明</span></label><span id=aiok></span>
<button id=draft>存草稿</button> <button id=pub>发布</button>
<div id=msg></div>
<script>
document.getElementById('f').onchange = e => { for (const x of e.target.files) {
  const i = document.createElement('img'); i.className = 'upl'; i.width = 10; i.height = 10;
  document.getElementById('thumbs').appendChild(i); } };
document.getElementById('ai').onclick = () => { document.getElementById('aiok').innerHTML = '<i class=ai-on>已声明</i>'; };
const send = async (kind) => {
  if (kind === 'submit' && document.body.dataset.post === '1') {
    document.getElementById('cap').style.display = 'block';
  }
  const r = await fetch('/' + kind, {method: 'POST', body: JSON.stringify({
    title: document.getElementById('t').value, body: document.getElementById('b').innerText,
    images: document.querySelectorAll('.upl').length, ai: !!document.querySelector('.ai-on')})});
  const j = await r.json();
  document.getElementById('msg').innerHTML = kind === 'submit'
    ? '发布成功 <a class=lnk href="/article/' + j.id + '">' + j.title + '</a>' : '草稿已保存';
};
document.getElementById('pub').onclick = () => send('submit');
document.getElementById('draft').onclick = () => send('draft');
</script></body></html>"""


@pytest.fixture
def cms():
    st = {"captcha": True, "submits": [], "drafts": [], "post_captcha": False}

    class H(http.server.BaseHTTPRequestHandler):
        def _send(self, body, ctype="text/html; charset=utf-8"):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/editor":
                cap = st["captcha"] or (st["post_captcha"] and bool(st["submits"]))
                self._send(
                    EDITOR
                    % {
                        "cap": "block" if cap else "none",
                        "postcap": "1" if st["post_captcha"] else "0",
                    }
                )
            elif u.path.startswith("/article/"):
                a = st["submits"][int(u.path.rsplit("/", 1)[1]) - 1]
                self._send(
                    f"<html><head><title>{a['title']}</title></head><body><h1>{a['title']}</h1>"
                    + "".join(f"<p>{x}</p>" for x in a["body"].split("\n"))
                    + "</body></html>"
                )
            else:
                self._send("not found")

        def do_POST(self):
            d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            kind = urlparse(self.path).path.strip("/")
            (st["submits"] if kind == "submit" else st["drafts"]).append(d)
            self._send(
                json.dumps({"id": len(st["submits"]), "title": d["title"]}), "application/json"
            )

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    st["base"] = f"http://127.0.0.1:{srv.server_port}"
    yield st
    srv.shutdown()


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE channel_account, publish_operation, publication, content_version, "
                "content_item, media_asset, action, subject CASCADE"
            )
        )


def _setup(
    tmp_path, monkeypatch, cms, submit=True, environment="test", enabled=True, verified=True
):
    targets = {
        "targets": {
            "fake_bjh": {
                "name": "假百家号",
                "environment": environment,
                "kind": "browser_agent",
                "channel": "baijiahao",
                "base_url": cms["base"],
                "production_write_enabled": enabled,
                "submit_enabled": submit,
                "declaration": {},
            }
        }
    }
    (tmp_path / "targets.yaml").write_text(json.dumps(targets))
    spec = {
        "captcha": {"text_contains": ["请完成安全验证"]},
        "pacing": {},
        "channels": {
            "baijiahao": {
                "verified": verified,
                "editor_url": cms["base"] + "/editor",
                "logged_out": {"url_contains": ["/login"]},
                "title": {"selector": "#t"},
                "body": {"selector": "#b", "mode": "paste_html"},
                "images": {"input": "#f", "done_selector": ".upl", "wait_s": 10},
                "ai_label": {"text": ["AI创作声明"], "checked_selector": ".ai-on"},
                "draft": {"text": ["存草稿"]},
                "submit": {"text": ["发布"]},
                "success": {"text_contains": ["发布成功", "草稿已保存"]},
                "result": {"link_selector": "a.lnk", "match_title": True},
            }
        },
    }
    (tmp_path / "agent.yaml").write_text(json.dumps(spec))
    monkeypatch.setenv("GEO_TARGETS", str(tmp_path / "targets.yaml"))
    monkeypatch.setenv("GEO_AGENT_PUBLISH", str(tmp_path / "agent.yaml"))
    monkeypatch.setattr(M, "MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr(B, "PROFILES_DIR", tmp_path / "profiles")
    A.config.cache_clear()
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        assets = give_media(s, sub, 2)
        for a in assets:
            p = M.MEDIA_DIR / a.file_path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 2000)
        s.add(
            ChannelAccount(
                subject_id=sub.id,
                channel_key="baijiahao",
                handle=f"云弦谷副号{tmp_path.name[-4:]}{environment}{verified}",
                role="secondary",
                declaration_status="required",
            )
        )
        it = ContentItem(subject_id=sub.id, action_id=None, status="ready", current_version=1)
        s.add(it)
        s.flush()
        s.add(
            ContentVersion(
                item_id=it.id,
                version=1,
                title=TITLE,
                body_html="<p>" + BODY + "</p>",
                check_report=GATE_OK,
            )
        )
        it.brief = {
            "packages": {
                "baijiahao": {
                    "content_version": 1,
                    "ok": True,
                    "title": TITLE,
                    "body": BODY.replace("。\n第二", "。\n[图1]\n第二"),
                    "tags": [],
                    "images": [
                        {"marker": f"[图{i + 1}]", "asset_id": str(a.id)}
                        for i, a in enumerate(assets)
                    ],
                }
            }
        }
        return it.id


def _run(item_id, sess, fetchers=None):
    with session_scope() as s:
        return A.agent_publish(
            s, s.get(ContentItem, item_id), "baijiahao", sess=sess, fetchers=fetchers
        )


def test_captcha_pauses_then_resumes_and_submits_once(tmp_path, monkeypatch, cms):
    iid = _setup(tmp_path, monkeypatch, cms)
    sess = BrowserSession("fakepub")
    try:
        r1 = _run(iid, sess)
        assert r1["status"] == "paused" and r1["reason"] == "captcha_required"
        assert cms["submits"] == [] and cms["drafts"] == []
        cms["captcha"] = False  # 真人在窗口里完成验证
        r2 = _run(iid, sess)
        assert r2["status"] == "done", r2
        assert len(cms["submits"]) == 1
        got = cms["submits"][0]
        assert (
            got["title"] == TITLE and "第三步分轨录制" in got["body"] and "[图" not in got["body"]
        )
        assert got["images"] == 2 and got["ai"] is True
        r3 = _run(iid, sess)  # 已发布同一版本：不再提交
        assert r3["status"] == "already_published" and len(cms["submits"]) == 1
    finally:
        sess.close()
    with session_scope() as s:
        pub = s.scalar(select(Publication))
        assert pub.remote_state == "published" and pub.verification == "passed"
        assert (
            pub.declaration["mode"] == "agent"
            and pub.declaration["actual_result"] == "agent_declared"
        )
        ops = s.scalars(select(PublishOperation).where(PublishOperation.kind == "agent")).all()
        assert len(ops) == 1 and ops[0].status == "done" and ops[0].phase == "committed"


def test_link_not_found_after_commit_never_clicks_again(tmp_path, monkeypatch, cms):
    iid = _setup(tmp_path, monkeypatch, cms)
    cms["captcha"] = False
    spec = json.loads((tmp_path / "agent.yaml").read_text())
    spec["channels"]["baijiahao"]["result"]["link_selector"] = "a.nope"
    spec["channels"]["baijiahao"]["result"]["wait_s"] = 2
    (tmp_path / "agent.yaml").write_text(json.dumps(spec))
    A.config.cache_clear()
    sess = BrowserSession("fakepub2")
    try:
        r1 = _run(iid, sess)
        assert r1["status"] == "needs_verification" and len(cms["submits"]) == 1
        r2 = _run(iid, sess)  # 状态不明：只核对，不再点提交
        assert r2["status"] == "needs_verification" and len(cms["submits"]) == 1
        # 修正只读选择器后，允许再“只核对找链接”一次；仍不点击提交
        spec["channels"]["baijiahao"]["result"]["link_selector"] = "a.lnk"
        (tmp_path / "agent.yaml").write_text(json.dumps(spec))
        A.config.cache_clear()
        r3 = _run(iid, sess)
        assert r3["status"] == "done" and len(cms["submits"]) == 1
    finally:
        sess.close()


def test_post_commit_pause_then_resume_only_verifies(tmp_path, monkeypatch, cms):
    """P1：提交后出验证码暂停 → 真人处理后“继续”只核对找回链接，不再填表/点击提交。"""
    iid = _setup(tmp_path, monkeypatch, cms)
    cms["captcha"] = False
    cms["post_captcha"] = True
    sess = BrowserSession("fakepub-postcap")
    try:
        r1 = _run(iid, sess)
        assert r1["status"] == "paused" and r1["reason"] == "captcha_required", r1
        assert len(cms["submits"]) == 1
        # 真人在窗口里完成验证后：清掉验证码遮罩，再点“继续”
        sess.call(lambda p: p.evaluate("document.getElementById('cap').style.display='none'"))
        cms["post_captcha"] = False
        r2 = _run(iid, sess)
        assert r2["status"] == "done", r2
        assert len(cms["submits"]) == 1
    finally:
        sess.close()


def test_readback_pending_or_failed_after_commit_never_resubmits(tmp_path, monkeypatch, cms):
    """P0-1：已点提交但回读待核对/失败 → 再次调用绝不再填表/点提交，只允许重新核对。"""
    for expected, page in (
        (
            "pending",
            {"ok": True, "status_code": 200, "title": "登录", "text": "请先登录后查看"},
        ),
        (
            "failed",
            {"ok": True, "status_code": 200, "title": "别的页面", "text": "完全无关的内容"},
        ),
    ):
        iid = _setup(tmp_path, monkeypatch, cms)
        cms["captcha"] = False
        cms["submits"].clear()
        sess = BrowserSession(f"fakepub-rb-{expected}")
        try:
            r1 = _run(iid, sess, fetchers=(lambda url, p=page: p,))
            assert r1["status"] == "needs_verification", r1
            assert len(cms["submits"]) == 1
            r2 = _run(iid, sess, fetchers=(lambda url, p=page: p,))
            assert r2["status"] == "needs_verification", r2
            assert len(cms["submits"]) == 1  # 第二次没有重复提交
        finally:
            sess.close()
        with session_scope() as s:
            pub = s.scalar(select(Publication))
            assert pub.remote_state == "pending" and pub.verification == expected
            item = s.get(ContentItem, iid)
            assert item.status == "ready"  # 回读未过不冒充已发布
        # 清理以便下一轮
        from geo.storage.db import engine

        with engine().begin() as c:
            c.execute(
                text(
                    "TRUNCATE channel_account, publish_operation, publication, content_version, "
                    "content_item, media_asset, action, subject CASCADE"
                )
            )


def test_draft_mode_without_submit_switch(tmp_path, monkeypatch, cms):
    iid = _setup(tmp_path, monkeypatch, cms, submit=False)
    cms["captcha"] = False
    sess = BrowserSession("fakepub3")
    try:
        r = _run(iid, sess)
        r2 = _run(iid, sess)  # 再次调用不重复保存草稿
    finally:
        sess.close()
    assert r["status"] == "draft_saved" and len(cms["drafts"]) == 1 and cms["submits"] == []
    assert r2["status"] == "draft_saved" and len(cms["drafts"]) == 1


def test_draft_then_submit_switch_enabled_submits_once(tmp_path, monkeypatch, cms):
    """P1：先只存草稿，之后负责人打开提交开关；同版本可以提交一次，旧草稿保留不重复。"""
    iid = _setup(tmp_path, monkeypatch, cms, submit=False)
    cms["captcha"] = False
    sess = BrowserSession("fakepub-draftsub")
    try:
        r1 = _run(iid, sess)
        assert r1["status"] == "draft_saved" and len(cms["drafts"]) == 1 and cms["submits"] == []
        cfg = json.loads((tmp_path / "targets.yaml").read_text())
        cfg["targets"]["fake_bjh"]["submit_enabled"] = True
        (tmp_path / "targets.yaml").write_text(json.dumps(cfg))
        r2 = _run(iid, sess)
        assert r2["status"] == "done", r2
        assert len(cms["submits"]) == 1 and len(cms["drafts"]) == 1
    finally:
        sess.close()


def test_custom_step_order_is_honored(tmp_path, monkeypatch, cms):
    """抖音图文必须先上传图片再出现标题/正文；steps 可按渠道配置。"""
    iid = _setup(tmp_path, monkeypatch, cms)
    cms["captcha"] = False
    cfg = json.loads((tmp_path / "agent.yaml").read_text())
    cfg["channels"]["baijiahao"]["steps"] = ["images", "title", "body", "tags", "ai_label"]
    (tmp_path / "agent.yaml").write_text(json.dumps(cfg))
    A.config.cache_clear()
    sess = BrowserSession("fakepub-order")
    try:
        r = _run(iid, sess)
    finally:
        sess.close()
    assert r["status"] == "done", r
    assert len(cms["submits"]) == 1


def test_pending_readback_recheck_then_agent_call_is_already_published(tmp_path, monkeypatch, cms):
    """P0-1：回读待核对 → 人工/系统 recheck 通过后，Agent 再被调用只能返回 already_published。"""
    page_ok = {
        "ok": True,
        "status_code": 200,
        "title": TITLE + " - 百家号",
        "text": "第三步分轨录制、修音混音后交付",
    }
    iid = _setup(tmp_path, monkeypatch, cms)
    cms["captcha"] = False
    sess = BrowserSession("fakepub-recheck")
    try:
        r1 = _run(
            iid,
            sess,
            fetchers=(
                lambda url: {
                    "ok": True,
                    "status_code": 200,
                    "title": "登录",
                    "text": "请先登录后查看",
                },
            ),
        )
        assert r1["status"] == "needs_verification" and len(cms["submits"]) == 1
        with session_scope() as s:
            pub = s.scalar(select(Publication))
            recheck(s, pub, fetchers=(lambda url: page_ok,))
            assert pub.verification == "passed" and pub.remote_state == "published"
        r2 = _run(iid, sess, fetchers=(lambda url: page_ok,))
        assert r2["status"] == "already_published" and len(cms["submits"]) == 1
    finally:
        sess.close()


def test_production_switch_and_unverified_skill_refuse_before_browser(tmp_path, monkeypatch, cms):
    iid = _setup(tmp_path, monkeypatch, cms, environment="production", enabled=False)
    with pytest.raises(WriteRefused):
        _run(iid, sess=None)
    iid2 = _setup(
        tmp_path, monkeypatch, cms, environment="production", enabled=True, verified=False
    )
    with pytest.raises(A.AgentPublishError, match="unverified_skill"):
        _run(iid2, sess=None)
    assert cms["submits"] == [] and cms["drafts"] == []
