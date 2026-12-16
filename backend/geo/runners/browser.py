"""浏览器 Runner：独立 profile 的持久 Chromium 会话，专用线程（Playwright 同步 API 绑线程）。

控制权：control_owner=agent|human。人接管时 Agent 的动作被拒绝（返回 needs_user），归还后重新观察。
工具省略表单输入值及 URL 查询和片段。页面标题、可见正文和接管截图仍可能包含个人信息。
共享部署前需隔离浏览器网络和用户权限，登录只使用单独授权的 profile。
"""

from __future__ import annotations

import base64
import logging
import os
import queue
import re
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

log = logging.getLogger("geo.browser")

# 浏览器选择（2026-12-10 实测）：
# - 默认用 Playwright 自带 Chromium（Mac 上显示为 Google Chrome for Testing）；
# - 设置 GEO_CHROMIUM_PATH 可指定任意 Chromium 可执行文件；
# - 设置 GEO_BROWSER_CHANNEL=chrome 可用系统安装的 Google Chrome（需已安装；profile 目录格式兼容，
#   但 Playwright 启动的浏览器 navigator.webdriver 仍为 true）。
# GEO_HEADLESS=0 时弹出真实窗口（有桌面的机器，人直接在窗口里登录/接管）
CHROMIUM = os.environ.get("GEO_CHROMIUM_PATH") or None
BROWSER_CHANNEL = os.environ.get("GEO_BROWSER_CHANNEL") or None
HEADLESS = os.environ.get("GEO_HEADLESS", "1") != "0"


def launch_options(headless: bool, chromium: str | None = None, channel: str | None = None) -> dict:
    """持久上下文启动参数：显式可执行文件优先，其次浏览器 channel；都没有就用 Playwright 自带 Chromium。"""
    opts = {
        "headless": headless,
        # Persistent and anonymous contexts both handle untrusted pages.
        # A host without the sandbox must report an unavailable browser.
        "chromium_sandbox": True,
        "viewport": {"width": 1280, "height": 800},
    }
    if chromium:
        opts["executable_path"] = chromium
    elif channel:
        opts["channel"] = channel
    return opts


PROFILES_DIR = Path(
    os.environ.get("GEO_PROFILES_DIR", Path(__file__).resolve().parents[3] / "runtime" / "profiles")
)
PROFILE_PATTERN = r"^\w[\w.-]{0,63}$"


def public_url(url: str) -> str:
    """仅保留可识别的 HTTP(S) 地址，避免工具回执和任务步骤携带登录参数。"""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return ""
        return parts._replace(
            netloc=parts.netloc.rsplit("@", 1)[-1], query="", fragment=""
        ).geturl()
    except ValueError:
        return ""


def _check_navigation(url: str) -> None:
    if not public_url(url) or urlsplit(url).username is not None:
        raise ValueError("仅允许不含登录凭据的 HTTP(S) 页面")


_CREDENTIAL = (
    'input[type="password"],[autocomplete~="current-password" i],'
    '[autocomplete~="new-password" i],[autocomplete~="one-time-code" i],'
    '[autocomplete~="username" i],[autocomplete~="cc-number" i],[autocomplete~="cc-csc" i]'
)

# 只读可见文本节点。不能直接读取 body.innerText，编辑器和 textarea 可能含人工输入。
_READ_JS = """(root, limit) => {
  const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const out = [];
  let n = 0;
  for (let node = walk.nextNode(); node && n < limit; node = walk.nextNode()) {
    const e = node.parentElement;
    if (!e || e.closest('script,style,noscript,input,textarea,select,[contenteditable]')) continue;
    if (!e.getClientRects().length || getComputedStyle(e).visibility !== 'visible') continue;
    const text = node.nodeValue.trim();
    if (text) {out.push(text.slice(0, limit - n)); n += text.length + 1;}
  }
  return out.join('\\n').slice(0, limit);
}"""

_OBSERVE_JS = """() => {
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const els = [...document.querySelectorAll('a,button,input,textarea,select,[role=button],[contenteditable=true]')]
    .filter(vis).slice(0, 60).map((e, i) => ({
      ref: i, tag: e.tagName.toLowerCase(), role: e.getAttribute('role'),
      text: ((!e.matches('input,textarea,select,[contenteditable]') && e.innerText)
        || e.getAttribute('aria-label') || e.placeholder || '').trim().slice(0, 80),
      type: e.type || null, name: e.name || e.id || null }));
  document.querySelectorAll('[data-geo-ref]').forEach(e => e.removeAttribute('data-geo-ref'));
  [...document.querySelectorAll('a,button,input,textarea,select,[role=button],[contenteditable=true]')]
    .filter(vis).slice(0, 60).forEach((e, i) => e.setAttribute('data-geo-ref', i));
  return els; }"""


class BrowserSession:
    """一个 profile 对应一个会话；所有 Playwright 调用都在自己的线程里串行执行。"""

    def __init__(self, profile: str, headless: bool | None = None):
        if not re.fullmatch(PROFILE_PATTERN, profile):
            raise ValueError("浏览器 profile 必须是单个名称，最多 64 个字符")
        self.profile, self.headless = profile, HEADLESS if headless is None else headless
        self.control_owner = "agent"
        self._control_epoch = 0
        self._q: queue.Queue[tuple[Callable, Future] | None] = queue.Queue()
        self._state = threading.Lock()
        self._closing = False
        self._ctx = self._page = None
        self._t = threading.Thread(target=self._loop, daemon=True, name=f"browser-{profile}")
        self._started = Future()
        self._t.start()
        try:
            self._started.result(timeout=60)
        except BaseException:
            self.close()
            raise

    @property
    def closed(self) -> bool:
        return self._closing or not self._t.is_alive()

    def _loop(self) -> None:
        pw = None
        try:
            path = PROFILES_DIR / self.profile
            if path.is_symlink():
                raise ValueError("浏览器 profile 需要独立目录")
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            pw = sync_playwright().start()
            self._ctx = pw.chromium.launch_persistent_context(
                str(path), **launch_options(self.headless, CHROMIUM, BROWSER_CHANNEL)
            )
            self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
            self._started.set_result(True)
            self._serve()
        except Exception as e:  # noqa: BLE001
            if not self._started.done():
                self._started.set_exception(e)
            else:
                log.error("browser loop stopped (%s)", type(e).__name__)
        finally:
            try:
                if self._ctx is not None:
                    self._ctx.close()
            except Exception as e:  # noqa: BLE001
                log.error("browser context close failed (%s)", type(e).__name__)
            finally:
                if pw is not None:
                    try:
                        pw.stop()
                    except Exception as e:  # noqa: BLE001
                        log.error("browser driver stop failed (%s)", type(e).__name__)

    def _serve(self) -> None:
        while (item := self._q.get()) is not None:
            fn, fut = item
            if not fut.set_running_or_notify_cancel():
                continue  # 调用方超时已取消，排队动作不能在之后补做。
            try:
                if self._closing:
                    raise RuntimeError("浏览器会话已关闭")
                # 人类可能手动关闭当前标签；操作前切到仍打开的标签（没有就新开一个）
                if self._page is None or self._page.is_closed():
                    alive = [pg for pg in self._ctx.pages if not pg.is_closed()]
                    self._page = alive[-1] if alive else self._ctx.new_page()
                fut.set_result(fn(self._page))
            except Exception as e:  # noqa: BLE001
                fut.set_exception(e)

    def call(self, fn: Callable[[Any], Any], timeout: float = 60) -> Any:
        fut: Future = Future()
        with self._state:
            if self.closed:
                raise RuntimeError("浏览器会话已关闭")
            self._q.put((fn, fut))
        try:
            return fut.result(timeout=timeout)
        except TimeoutError:
            fut.cancel()  # 已经开始的操作仍需按真实页面复核。
            raise

    def close(self) -> None:
        with self._state:
            if not self._closing:
                self._closing = True
                self._q.put(None)
        self._t.join(timeout=15)

    # —— Agent 侧能力 ——
    def _agent_call(self, fn: Callable[[Any], Any]) -> Any:
        with self._state:
            if self.control_owner != "agent":
                raise PermissionError("正在人工接管")
            epoch = self._control_epoch

        def guarded(p):
            if self.control_owner != "agent" or epoch != self._control_epoch:
                raise PermissionError("控制权已变更，请重新观察页面")
            return fn(p)

        return self.call(guarded)

    def goto(self, url: str) -> dict:
        _check_navigation(url)

        def f(p):
            p.goto(url, wait_until="domcontentloaded", timeout=30000)
            return {"url": public_url(p.url), "title": p.title()}

        return self._agent_call(f)

    def open_tabs(self, urls: list[str]) -> list[dict]:
        """在当前窗口批量打开多个网址（新标签页），用于登录批次。原页面保留为第一个标签。"""

        def f(p):
            ctx = p.context
            if p.is_closed():
                p = ctx.new_page()
            out = []
            for i, url in enumerate(urls):
                try:
                    _check_navigation(url)
                    pg = p if i == 0 else ctx.new_page()
                    pg.goto(url, wait_until="domcontentloaded", timeout=30000)
                    out.append({"url": public_url(pg.url), "title": pg.title()})
                except Exception as e:  # noqa: BLE001 单个网址失败不影响其余
                    out.append({"url": public_url(url), "error": type(e).__name__})
            return out

        return self.call(f, timeout=180)

    def current_url(self) -> str:
        return self.call(lambda p: p.url) or ""

    def observe(self, max_text: int = 3000) -> dict:
        def f(p):
            return {
                "url": public_url(p.url),
                "title": p.title(),
                "elements": p.evaluate(_OBSERVE_JS),
                "text": p.locator("body").evaluate(_READ_JS, max_text, timeout=8000),
            }

        return self._agent_call(f)

    def act(self, action: str, ref: int | None = None, text: str | None = None) -> dict:
        def f(p):
            loc = p.locator(f'[data-geo-ref="{ref}"]') if ref is not None else None
            if action in ("fill", "press"):
                protected = (
                    loc.evaluate("(e, sel) => e.matches(sel)", _CREDENTIAL, timeout=8000)
                    if loc is not None
                    else p.evaluate("sel => document.activeElement?.matches(sel)", _CREDENTIAL)
                )
                if protected:
                    raise PermissionError("登录、验证码与支付字段需要人工输入")
            if action == "click":
                loc.click(timeout=8000)
            elif action == "fill":
                loc.fill(text or "", timeout=8000)
            elif action == "press":
                if loc:
                    loc.press(text or "Enter")
                else:
                    p.keyboard.press(text or "Enter")
            elif action == "scroll":
                p.mouse.wheel(0, int(text or 600))
            else:
                raise ValueError(f"未知动作 {action}")
            p.wait_for_load_state("domcontentloaded", timeout=8000)
            return {"url": public_url(p.url), "title": p.title()}

        return self._agent_call(f)

    def extract_text(self, selector: str | None = None) -> str:
        return self._agent_call(
            lambda p: p.locator(selector or "body").first.evaluate(_READ_JS, 6000, timeout=8000)
        )

    def screenshot_b64(self, quality: int = 60) -> str:
        return base64.b64encode(
            self.call(lambda p: p.screenshot(type="jpeg", quality=quality))
        ).decode()

    # —— 人工接管：输入事件转发（坐标为视口坐标）——
    def human_input(self, ev: dict) -> None:
        if self.control_owner != "human":
            raise PermissionError("未处于人工接管状态")
        epoch = self._control_epoch

        def f(p):
            if self.control_owner != "human" or epoch != self._control_epoch:
                raise PermissionError("未处于人工接管状态")
            t = ev["type"]
            if t == "click":
                p.mouse.click(ev["x"], ev["y"])
            elif t == "move":
                p.mouse.move(ev["x"], ev["y"])
            elif t == "wheel":
                p.mouse.wheel(0, ev.get("dy", 0))
            elif t == "key":
                p.keyboard.press(ev["key"])
            elif t == "type":
                p.keyboard.type(ev["text"])

        self.call(f)

    def take_control(self) -> None:
        with self._state:
            self.control_owner = "human"
            self._control_epoch += 1

    def return_control(self) -> None:
        with self._state:
            self.control_owner = "agent"
            self._control_epoch += 1


_SESSIONS: dict[str, BrowserSession] = {}
_SESSIONS_LOCK = threading.Lock()


def get_session(profile: str) -> BrowserSession:
    """按 profile 共享会话：一个 profile 同一时刻只有一个浏览器（避免互相覆盖，4.4）。"""
    with _SESSIONS_LOCK:
        if profile not in _SESSIONS or _SESSIONS[profile].closed:
            _SESSIONS[profile] = BrowserSession(profile)
        return _SESSIONS[profile]


def close_session(profile: str) -> bool:
    """关闭并移除某个 profile 的共享会话（登录完成后释放 profile 锁，供脚本/技能使用）。"""
    with _SESSIONS_LOCK:
        s = _SESSIONS.pop(profile, None)
    if s is not None:
        try:
            s.close()
        except (OSError, RuntimeError) as e:
            log.error("close session failed (%s)", type(e).__name__)
        return True
    return False


def close_all_sessions() -> None:
    with _SESSIONS_LOCK:
        for s in _SESSIONS.values():
            s.close()
        _SESSIONS.clear()
