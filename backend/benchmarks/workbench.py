"""End-to-end smoke against a fresh, disposable DB. Run scripts/test.sh --browser.

Real production UI, token checks, API, application jobs and PostgreSQL. Synthetic
model answers, assets, public page reads and elapsed time. Never sign in or post.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import tempfile
import threading
import time
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "runtime" / "benchmarks" / "browser"
SUBJECT = "云弦谷音乐工作室"
TITLE = "录歌前怎么准备"
BODY = (
    "提前熟悉歌词，保持嗓子状态。请先确认歌曲版本，带上伴奏和歌词。"
    "录制前试听耳机里的伴奏和人声，确认音量合适，再试唱一段。"
    "录完回听咬字和节奏，标出需要重录的片段，最后和录音师确认导出格式。"
)


def configure(temp: str) -> str:
    db = os.environ["GEO_TEST_DATABASE_URL"]
    url = make_url(db)
    if not (
        os.getenv("GEO_SKIP_DOTENV") == "1"
        and db == os.getenv("GEO_DATABASE_URL")
        and url.get_backend_name() == "postgresql"
        and url.host == "127.0.0.1"
        and url.database == "collab_test"
        and not url.query
    ):
        raise RuntimeError("Use scripts/test.sh --browser with a disposable loopback DB")
    dist = ROOT / "web" / "dist"
    if not (dist / "index.html").is_file():
        raise RuntimeError("Build the web app first")
    for name in list(os.environ):
        if name.startswith("GEO_") or name.endswith(("_API_KEY", "_BASE_URL", "_WEBHOOK")):
            os.environ.pop(name)
    token = secrets.token_hex(24)
    os.environ.update(
        GEO_DATABASE_URL=db,
        GEO_TEST_DATABASE_URL=db,
        GEO_SKIP_DOTENV="1",
        GEO_WEB_DIST=str(dist),
        GEO_START_WORKER="0",
        GEO_START_SCHEDULER="0",
        GEO_PACING_SCALE="0",
        GEO_PACING_STATE=f"{temp}/pace",
        GEO_MEDIA_DIR=f"{temp}/media",
        GEO_PROFILES_DIR=f"{temp}/profiles",
    )
    # Both values are ephemeral. The model transport is replaced before serving.
    os.environ["GEO_API_TOKEN"] = token
    os.environ["DEEPSEEK_API_KEY"] = secrets.token_hex(12)
    return token


class Offline:
    def chat(self, purpose, messages, **kwargs):
        from geo.model_gateway.gateway import ChatResult
        from tests.integration.test_content_evidence import GOOD
        from tests.integration.test_draft_factors import ReviewGW
        from tests.integration.test_recommendation import GW

        if purpose == "planning":
            return GW().chat(purpose, messages, **kwargs)
        prompt = messages[-1]["content"]
        if "原稿正文（HTML 已去标签）" in prompt:
            data = {"title": TITLE, "body": BODY + "[图1]", "tags": ["录音", "录歌", "伴奏"]}
        elif purpose == "writing" or "事实核对员" in prompt or "内容平台编辑" in prompt:
            return ReviewGW(GOOD).chat(purpose, messages, **kwargs)
        else:
            data = {}
        return ChatResult(
            purpose=purpose, provider="fixture", model="offline", content=json.dumps(data)
        )


def observe(session, prompt):
    from geo.platforms import registry
    from geo.platforms.qwen_web.skill import Observation

    assert session.profile == "api_deepseek"
    return Observation(
        "complete",
        answer_text="可以先询问附近录音棚是否提供试听，选择适合自己时间和预算的方案。",
        turn_finished=True,
        text_complete=True,
        citations_complete=True,
        citations=[
            {
                "kind": "displayed_citation",
                "domain": "douyin.com",
                "url": "https://www.douyin.com/note/22222",
                "title": "录音准备",
            }
        ],
        observed_config={
            "new_conversation": True,
            "adapter": registry.adapter_version("deepseek_api"),
            "model": "offline",
            "network_search": "used",
            "region": "unknown",
        },
    )


def read_fixture(url):
    assert url == "https://www.douyin.com/note/123456789"
    return {"ok": True, "status_code": 200, "title": TITLE, "text": BODY}


def add_media(page):
    import io
    import random

    from PIL import Image

    field = page.locator('input[type="file"]')
    for i in range(3):
        # Synthetic noise for upload/dedup plumbing. No real photos or external assets.
        pixels = random.Random(404 + i).randbytes(640 * 480 * 3)
        buffer = io.BytesIO()
        Image.frombytes("RGB", (640, 480), pixels).save(buffer, "JPEG", quality=88)
        upload = {"name": f"media-{i}.jpg", "mimeType": "image/jpeg", "buffer": buffer.getvalue()}
        if i == 0:
            page.once("dialog", lambda dialog: dialog.dismiss())
            field.set_input_files(upload)
            expect(page.get_by_text("已取消上传。")).to_be_visible()
        page.once("dialog", lambda dialog, index=i: dialog.accept(f"录音室场景 {index}"))
        field.set_input_files(upload)
        expect(page.get_by_text(f"已上传 media-{i}.jpg")).to_be_visible()
    expect(page.get_by_text("可用真实图片 3 张", exact=False)).to_be_visible()


def advance_week():
    from geo.planning.loop import advance_retest
    from geo.storage.db import session_scope
    from geo.storage.models import Publication, Retest, Run, SampleAttempt

    now = datetime.now(UTC)
    with session_scope() as s:
        pub = s.scalars(select(Publication)).one()
        pub.updated_at = pub.verified_at = now - timedelta(days=7)
        run = s.scalars(select(Run)).one()
        run.created_at = now - timedelta(days=8)
        for a in s.scalars(select(SampleAttempt)):
            a.started_at = a.ended_at = run.created_at
        retests = s.scalars(select(Retest).order_by(Retest.due_at)).all()
        assert len(retests) == 2
        for rt in retests:
            rt.due_at -= timedelta(days=7)
        s.commit()
        assert advance_retest(s, retests[0], Offline()) == "done"
        result = retests[0].comparison
        assert result["learning_eligible"] and result["surfaces"] == ["deepseek_api"]
        assert result["by_surface"]["deepseek_api"]["difference_in_changes"] == 0
        assert retests[1].status == "planned"
        print("Synthetic D7", result["paired"], "D14 planned")


def exercise(page, origin, token):
    def button(name):
        return page.get_by_role("button", name=name, exact=True)

    def nav(name):
        button(name).click()
        expect(page.locator("main h2").first).to_have_text(name)

    def visible(text):
        expect(page.get_by_text(text, exact=False).first).to_be_visible(timeout=12000)

    def snap(name):
        page.screenshot(path=OUT / f"{name}.png")

    def create(name):
        button("+ 新建推广对象").click()
        page.get_by_placeholder("名称（必填）").fill(name)
        page.get_by_placeholder("地区（可留空）").fill("北京")
        button("创建").click()
        expect(page.locator("main > .top option:checked")).to_have_text(name)

    page.goto(origin)
    visible("需要访问令牌")
    for value in ("wrong", token):
        page.locator('input[type="password"]').fill(value)
        with page.expect_navigation():
            button("确定").click()
    visible("还没有推广对象")
    snap("empty")
    page.set_viewport_size({"width": 375, "height": 812})
    button("+ 新建推广对象").click()
    button("创建").click()
    visible("对象名称不能为空")
    snap("create-mobile")
    box = page.get_by_role("dialog").bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= 375
    button("取消").click()
    page.set_viewport_size({"width": 1440, "height": 960})
    create(SUBJECT)
    nav("业务资料")
    expect(button("重新读取官网")).to_be_disabled()
    for title, body in [
        ("用途", "支持录歌前的伴奏试听与人声录制。"),
        ("项目", "可以预约配音录制与合唱。"),
        ("准备", "提前熟悉歌词，保持嗓子状态。"),
        ("设备", "北京录音棚提供监听耳机、话筒。"),
        ("交付", "录完回听，和录音师确认导出格式。"),
    ]:
        page.get_by_placeholder("标题", exact=True).fill(title)
        page.get_by_placeholder("内容（员工输入").fill(body)
        button("添加").click()
        visible(body)
    page.get_by_role("row").filter(has_text="用途").get_by_role("button", name="修正").click()
    page.get_by_placeholder("内容（员工输入").fill("可以预约录音前的伴奏试听。")
    button("保存修正").click()
    visible("员工修正")
    expect(page.get_by_text("支持录歌前的伴奏试听与人声录制。")).to_have_count(0)
    nav("内容与发布")
    add_media(page)
    nav("推荐问题")
    button("生成 30 条推荐").click()
    visible("固定 24 / 探索 6")
    nav("监测与证据")
    page.get_by_label("问题数", exact=True).fill("12")
    page.get_by_label("DeepSeek API 联网").check()
    button("开始采样").click()
    visible("可判读 12")
    snap("results")
    nav("总览")
    for name in ["导出报告（Markdown）", "导出对外月报"]:
        with page.expect_download() as saved:
            button(name).click()
        report = saved.value.path().read_text()
        assert SUBJECT in report and "DeepSeek" in report
        print(name, len(report))
    nav("优化行动")
    snap("action")
    nav("发布计划（闭环）")
    account = page.get_by_placeholder("公开账号名")
    form = account.locator("..")
    form.locator("select").first.select_option("douyin")
    form.locator("select").last.select_option("required")
    account.fill("离线副账号")
    button("保存（同渠道同账号名即修改）").click()
    visible("离线副账号")
    button("生成本周计划").click()
    button("起草").first.click()
    expect(button("图文包").first).to_be_enabled(timeout=12000)
    button("图文包").first.click()
    visible(TITLE)
    button("发布守卫").first.click()
    visible("可以发布")
    link = page.get_by_placeholder("线上链接")
    reg = link.locator("..")
    reg.locator("select").first.select_option(index=1)
    reg.locator("select").last.select_option("douyin")
    link.fill("https://www.douyin.com/note/123456789")
    page.get_by_label("已按平台功能标注").check()
    button("登记并核对").click()
    visible("已安排复测 2 次")
    advance_week()
    page.reload()
    visible("同期净变化差 0.0 个百分点")
    snap("review")
    nav("监测与证据")
    page.get_by_label("题数", exact=True).fill("2")
    button("生成本周题单").click()
    page.get_by_placeholder("粘贴回答原文").first.fill("先试听再决定是否预约。")
    page.get_by_label("已复制回答里展示的全部来源").first.check()
    button("登记").first.click()
    expect(page.get_by_placeholder("粘贴回答原文")).to_have_count(1)
    page.get_by_role("button", name="结束题单").click()
    expect(page.get_by_placeholder("粘贴回答原文")).to_have_count(0)
    print("manual partial ok")

    nav("总览")
    visible("需要人做的事")
    expect(page.get_by_text("真人提问题单还有", exact=False)).to_have_count(0)
    nav("业务资料")
    page.go_back()
    expect(page.locator("main h2").first).to_have_text("总览")
    widths = {}
    for width in (375, 768, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        widths[width] = {}
        for name in page.locator("nav button").all_text_contents():
            nav(name)
            if name == "任务与接管":
                visible("Worker 未启动")
                expect(button("执行")).to_be_disabled()
            if name == "发布计划（闭环）":
                visible("同期净变化差 0.0 个百分点")
            if name == "推荐问题":
                visible("固定 24 / 探索 6")
            if name == "业务资料":
                visible("员工修正")
            if name == "监测与证据":
                visible("判读覆盖")
            if name == "内容与发布":
                visible("可用真实图片 3 张")
            page.evaluate(
                "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
            )
            widths[width][name] = page.evaluate("document.documentElement.scrollWidth-innerWidth")
            if name in ("总览", "监测与证据", "发布计划（闭环）"):
                snap(f"{page.url.split('#')[-1]}-{width}")
        print("overflow", width, widths[width])
    nav("业务资料")
    visible("提前熟悉歌词，保持嗓子状态。")
    create("Offline Music Studio")
    expect(page.locator("main select option:checked").filter(has_text="全部类别")).to_have_text(
        "全部类别（0）"
    )
    expect(page.get_by_text("提前熟悉歌词，保持嗓子状态。")).to_have_count(0)
    assert not any(v for group in widths.values() for v in group.values())


def run():
    channel = "chrome" if os.getenv("GEO_BROWSER_CHANNEL") == "chrome" else None
    OUT.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        token = configure(stack.enter_context(tempfile.TemporaryDirectory()))
        from geo.api.app import app
        from geo.storage.db import session_scope
        from geo.storage.models import Subject

        with session_scope() as s:
            if s.scalar(select(Subject.id).limit(1)) is not None:
                raise RuntimeError("Expected a fresh disposable test database")
        errors = []

        def blocked(*args, **kwargs):
            errors.append("outbound request")
            raise RuntimeError("no outbound transport in browser tests")

        for target, fake in {
            "geo.api.product.ModelGateway": Offline,
            "geo.platforms.registry.observe": observe,
            "geo.publish.manual.fetch_http": read_fixture,
            "geo.publish.manual.fetch_rendered": read_fixture,
            "geo.runners.browser.get_session": blocked,
            "geo.model_gateway.gateway.ModelGateway.chat": blocked,
            "httpx.HTTPTransport.handle_request": blocked,
            "httpx.AsyncHTTPTransport.handle_async_request": blocked,
        }.items():
            stack.enter_context(patch(target, fake))
        sock = stack.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        th = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        th.start()
        stack.callback(th.join, 10)
        stack.callback(setattr, server, "should_exit", True)
        deadline = time.monotonic() + 12
        while not server.started:
            if not th.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("API startup failed")
            time.sleep(0.025)
        pw = stack.enter_context(sync_playwright())
        browser = pw.chromium.launch(chromium_sandbox=True, channel=channel)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 960}, service_workers="block")
        page.set_default_timeout(6000)

        def route(r):
            if r.request.url.startswith((origin + "/", "data:", "blob:")):
                r.continue_()
            else:
                errors.append("external navigation")
                r.abort()

        page.route("**/*", route)
        page.on("pageerror", lambda e: errors.append(str(e)))

        def response(r):
            if r.status >= 400 and r.status != 401:
                errors.append((urlsplit(r.url).path, r.status))

        page.on("response", response)
        try:
            exercise(page, origin, token)
        except Exception:
            print("Browser", browser.version, "errors", errors, flush=True)
            print(page.locator("main").inner_text()[:3400])
            raise
        assert not errors, errors
        print("PASS", browser.version, "synthetic desktop, tablet and mobile")


if __name__ == "__main__":
    run()
