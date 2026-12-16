"""Agent 浏览器发布技能（负责人 2026-12-11：发布应是 Agent 的技能，真人只负责登录/验证）。

流程（每个渠道的选择器在 config/agent_publish.yaml，未经 Mac 实测的标 verified:false）：
  守卫 → 记录操作意图(operation) → 打开创作后台 → 填标题 → 填正文 → 上传封面/配图 → 标签
  → 勾 AI 声明 → 存草稿/提交（唯一的远端写入点）→ 找到作品链接 → 未登录回读 → 登记发布并排复测。

硬边界：
- 写入目标只来自 config/targets.yaml（kind: browser_agent）。production 目标必须由负责人把
  production_write_enabled 设为 true；“提交发布”另需 submit_enabled: true，否则只存草稿。
- 只用副账号；守卫有任何违规不执行；平台要求 AI 声明而本渠道没配声明控件 → 拒绝。
- 不自动登录、不绕过验证码：遇到登录页/验证 → 暂停（保留窗口），真人处理后从断点继续。
- 幂等：存草稿/提交点击前把 phase 记为 committing；之后状态不明就只核对（找作品链接），绝不再点一次。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.content.media import file_of
from geo.publish.guard import AccountPickError, check_publish_allowed, pick_account
from geo.publish.targets import Target, WriteRefused, assert_writable, load_target
from geo.storage.models import (
    ChannelAccount,
    ContentItem,
    ContentVersion,
    MediaAsset,
    Publication,
    PublishOperation,
)

AGENT_VERSION = "agent-publish-0.2"
_CFG = Path(__file__).resolve().parents[3] / "config" / "agent_publish.yaml"
DEFAULT_STEPS = ["title", "body", "images", "tags", "ai_label"]


class AgentPublishError(ValueError):
    pass


@contextmanager
def _exclusive(key: str):
    """同一部署的 API 进程共享非阻塞文件锁。崩溃由 OS 解锁，慢浏览器操作不占 DB 连接。"""
    from geo.runners.browser import PROFILES_DIR

    try:
        import fcntl

        directory = PROFILES_DIR.parent / ".geo-publish-locks"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink():
            raise OSError
        path = directory / hashlib.sha256(key.encode()).hexdigest()
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except (ImportError, OSError):
        raise AgentPublishError("lock_unavailable：无法隔离发布操作，已停止") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AgentPublishError("publish_busy：该窗口或内容正在使用，请稍后核对") from None
        yield
    finally:
        os.close(fd)


def profile_guard(profile: str):
    """登录窗口与同账号的所有发布共用同一把锁。"""
    return _exclusive(f"profile:{profile}")


def _load_config() -> dict:
    p = Path(os.environ.get("GEO_AGENT_PUBLISH", _CFG))
    return yaml.safe_load(p.read_text("utf-8")) or {}


@lru_cache(maxsize=1)
def config() -> dict:
    return _load_config()


def spec_for(channel: str, *, fresh: bool = False) -> dict:
    cfg = _load_config() if fresh else config()
    sp = (cfg.get("channels") or {}).get(channel)
    if not sp:
        raise AgentPublishError(
            f"no_agent_skill：渠道 {channel} 还没有 Agent 发布技能（退回半自动）"
        )
    return {"captcha": cfg.get("captcha") or {}, **sp}


def profile_for(channel: str, acc: ChannelAccount) -> str:
    """每个副账号一个独立浏览器 profile（真人在这个窗口登录一次，之后保持登录）。"""
    return f"pub_{channel}_{acc.id.hex[:8]}"


def _targets_path() -> Path:
    return Path(
        os.environ.get("GEO_TARGETS", Path(__file__).resolve().parents[3] / "config/targets.yaml")
    )


def _targets() -> dict:
    return yaml.safe_load(_targets_path().read_text("utf-8"))["targets"]


def target_for(channel: str) -> Target:
    """该渠道的写入目标：targets.yaml 里 kind=browser_agent 且 channel 对应的条目。"""
    for k, t in _targets().items():
        if t.get("kind") == "browser_agent" and t.get("channel") == channel:
            return load_target(k, _targets_path())
    raise WriteRefused(f"no_target:{channel}")


def _submit_enabled(t: Target) -> bool:
    return _targets().get(t.key, {}).get("submit_enabled") is True


# ---------------- 页面观察 ----------------
_STATE_JS = """(spec) => {
  const q = (s) => { try { return s ? [...document.querySelectorAll(s)] : []; } catch (e) { return []; } };
  const vis = e => { const r = e.getBoundingClientRect(); const st = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none'; };
  const text = document.body ? document.body.innerText : '';
  const cap = spec.captcha || {}; const lo = spec.logged_out || {};
  const ver = spec.verify || {};
  const filled = cfg => {
    if (!cfg || !cfg.selector) return false;
    try {
      const doc = cfg.frame ? q(cfg.frame)[0]?.contentDocument : document;
      const el = doc?.querySelector(cfg.selector);
      return Boolean((el?.value ?? el?.innerText ?? '').trim());
    } catch (e) { return true; }
  };
  const prompt = ((spec.resume_prompt || {}).text_contains || []).some(t => text.includes(t));
  const draftParts = [filled(spec.title) && 'title', filled(spec.body) && 'body', prompt && 'resume_prompt']
    .filter(Boolean);
  return {
    existing_draft: draftParts.length > 0,
    draft_parts: draftParts,
    captcha: (cap.text_contains || []).some(t => text.includes(t)) || (cap.selectors || []).some(x => q(x).some(vis)),
    logged_out: (lo.url_contains || []).some(t => location.href.includes(t)) || (lo.selectors || []).some(x => q(x).some(vis)),
    verify_sms: (ver.sms_text_contains || []).some(t => text.includes(t)),
    verify_qr: (ver.qr_text_contains || []).some(t => text.includes(t)),
    uploaded: (() => { const im = spec.images || {}; let n = q(im.done_selector).length;
      if (im.frame && im.done_selector) { try { const f = q(im.frame)[0]; if (f && f.contentDocument) n += f.contentDocument.querySelectorAll(im.done_selector).length; } catch (e) {} }
      return n; })(),
    success: ((spec.success || {}).text_contains || []).some(t => text.includes(t)),
  };
}"""


def _state(sess, spec: dict) -> dict:
    return sess.call(lambda p: p.evaluate(_STATE_JS, spec))


# One DOM predicate for the initial inspection and the pre-submit check.
# An ambiguous control returns null, so a retry cannot toggle an arbitrary option.
_LABEL_CHECKED_FN = r"""(spec) => {
  const lab = typeof spec === 'string' ? {checked_label: spec} : spec.ai_label || {};
  const norm = s => (s || '').replace(/[\s\u200b-\u200d\ufeff]+/gu, '');
  const shown = el => el && el.getClientRects().length > 0
    && getComputedStyle(el).visibility === 'visible' && !el.closest('[hidden],[aria-hidden=true]');
  const controls = 'input[type=checkbox],input[type=radio],[role=checkbox],[role=radio]';
  const state = (el, fallback) => {
    if (el.indeterminate || el.matches('[aria-checked]:not([aria-checked=true])')) return false;
    if (el.matches('input')) return el.checked || (!el.hasAttribute('aria-checked') && fallback);
    return el.getAttribute('aria-checked') === 'true' || fallback;
  };
  if (lab.checked_selector) {
    const markers = [...document.querySelectorAll(lab.checked_selector)].filter(shown);
    if (markers.length !== 1) return markers.length ? null : false;
    const el = markers[0];
    const options = [...el.querySelectorAll(controls)];
    if (el.matches(controls)) options.push(el);
    if (options.length > 1) return null;
    if (el.hasAttribute('aria-checked') && !state(el, false)) return false;
    return !options.length || state(options[0], false);
  }
  if (lab.checked_label) {
    const goal = norm(lab.checked_label);
    if (!goal) return null;
    // Evaluate whole options. A matching span inside a longer negative label
    // cannot supply the declaration, even if its neighbouring option is checked.
    const roots = new Set(document.querySelectorAll('label,[role=checkbox]'));
    for (const input of document.querySelectorAll('input[type=checkbox]')) {
      if (!input.labels.length && !input.closest('[role=checkbox]')) roots.add(input.parentElement);
    }
    const matches = [];
    for (const box of roots) {
      if (!shown(box)) continue;
      const text = norm(box.innerText).replace(/[（(]了解(?:详情|更多)[）)]$/u, '');
      if (!text.includes(goal)) continue;
      const nodes = [...box.querySelectorAll(controls)];
      if (box.matches(controls)) nodes.push(box);
      if (box.htmlFor) {
        if (!box.control || nodes.length) return null;
        nodes.push(box.control);
      }
      if (nodes.length > 1) return null;
      const node = nodes[0] || box;
      if (node.matches('input:not([type=checkbox]),[role=radio]')) return null;
      const marked = [box, ...box.querySelectorAll('[class]')].some(el =>
        shown(el) && [...el.classList].some(c => /(^|[-_])checkbox(?:[-_]wrapper)?[-_]checked$/i.test(c)));
      if (!shown(node) && !marked) return null;
      if (node.indeterminate || box.matches('[aria-checked=mixed]')) return null;
      if (box.matches('[aria-checked=false]') && (marked || node.checked)) return null;
      const checked = state(node, marked);
      if (text !== goal) {
        if (checked) return null;
        continue;
      }
      matches.push(checked);
    }
    return matches.length === 1 ? matches[0] : null;
  }
  const goal = norm(lab.checked_text);
  if (!goal) return false;
  // A post-selection badge must be separate from the article or an open picker.
  const fields = [spec.title, spec.body].filter(f => f?.selector && !f.frame)
    .map(f => document.querySelector(f.selector)).filter(Boolean);
  const hits = [...document.querySelectorAll('span,div,p,em,strong,small')].filter(el =>
    shown(el) && norm(el.innerText) === goal && !el.closest(
      'label,[contenteditable],[role=checkbox],[role=radio],[role=option],[role=dialog]')
    && !el.querySelector(controls) && !fields.some(field => field.contains(el) || el.contains(field)));
  const leaves = hits.filter(el => !hits.some(other => other !== el && el.contains(other)));
  if (leaves.length !== 1) return leaves.length ? null : false;
  const parent = leaves[0].parentElement;
  if (parent !== document.body) {
    return !parent.querySelector(controls) && norm(parent.innerText) === goal ? true : null;
  }
  const [before, after] = norm(parent.innerText).split(goal);
  return !/(?:未|未选择|未勾选|不|没有|并非|非|否认|取消)$/.test(before) && !/^[？?]|^[：:](?:否|未|不)/.test(after);
}"""

# detail=false 只回布尔；detail=true 回不一致的部分与长度/张数（不含表单内容）。
_MATCH_JS = (
    r"""([spec, title, body, count, requireLabel, detail]) => {
  const labelChecked = """
    + _LABEL_CHECKED_FN
    + r""";
  const norm = text => (text || '').replace(/[\u200b-\u200d\ufeff]+/gu, '').replace(/\s+/gu, ' ').trim();
  const doc = cfg => cfg.frame ? document.querySelector(cfg.frame)?.contentDocument : document;
  const read = cfg => {
    const el = doc(cfg)?.querySelector(cfg.selector);
    return norm(el?.value ?? el?.innerText);
  };
  try {
    const images = spec.images || {};
    const t = read(spec.title), b = read(spec.body);
    const seen = count && images.done_selector
      ? doc(images)?.querySelectorAll(images.done_selector).length ?? -1 : count;
    const parts = {
      title: Boolean(norm(title)) && t === norm(title),
      body: Boolean(norm(body)) && b === norm(body),
      images: !count || (Boolean(images.done_selector) && seen === count),
      label: !requireLabel || labelChecked(spec) === true,
    };
    if (!detail) return Object.values(parts).every(Boolean);
    return {
      failed: Object.keys(parts).filter(k => !parts[k]),
      title_len: [norm(title).length, t.length],
      body_len: [norm(body).length, b.length],
      images: [count, seen],
    };
  } catch (e) { return detail ? {failed: ['error']} : false; }
}"""
)


def _matches(sess, spec: dict, material: dict, require_label: bool) -> bool:
    """编辑器内核对，仅取布尔结果。图片张数不能代替逐图内容核验。"""
    args = [spec, material["title"], material["text"], len(material["files"]), require_label, False]
    return sess.call(lambda page: page.evaluate(_MATCH_JS, args)) is True


def _mismatch(sess, spec: dict, material: dict, require_label: bool) -> dict:
    """核对没过时说明哪一项不一致（标题/正文/图片/声明）与长度、张数，便于真人在窗口里定位。"""
    args = [spec, material["title"], material["text"], len(material["files"]), require_label, True]
    try:
        r = sess.call(lambda page: page.evaluate(_MATCH_JS, args))
    except Exception:  # noqa: BLE001 — 诊断信息取不到不影响“已暂停、未提交”的结论
        return {}
    if not isinstance(r, dict):
        return {}
    return _safe_mismatch(r)


def _safe_mismatch(r: dict) -> dict:
    out = {}
    if isinstance(r.get("failed"), list):
        out["failed"] = [
            k for k in ("title", "body", "images", "label", "error") if k in r["failed"]
        ]
    for key in ("title_len", "body_len", "images"):
        pair = r.get(key)
        if (
            isinstance(pair, list)
            and len(pair) == 2
            and all(type(n) is int and -1 <= n <= 10_000_000 for n in pair)
        ):
            out[key] = pair
    return out


def _blocked(st: dict) -> str | None:
    if st.get("captcha"):
        return "captcha_required"
    if st.get("logged_out"):
        return "login_required"
    if st.get("verify_sms") or st.get("verify_qr"):
        # 平台要求本人短信/扫码验证：不绕过；暂停等真人在已打开的窗口完成，再“继续”只读核对。
        return "human_verification"
    return None


def _click(sess, sel: str | None = None, texts: list[str] | None = None) -> bool:
    def f(p):
        if sel:
            loc = p.locator(sel)
            for i in range(loc.count()):
                if loc.nth(i).is_visible():
                    loc.nth(i).click(timeout=5000)
                    return True
        for t in texts or []:
            loc = p.get_by_text(re.compile("^\\s*" + re.escape(t) + "\\s*$"))
            for i in range(loc.count() - 1, -1, -1):
                if loc.nth(i).is_visible():
                    loc.nth(i).click(timeout=5000)
                    return True
        return False

    return bool(sess.call(f))


def _pause(scale_key: str = "step_pause_s") -> None:
    from geo.platforms import pacing

    pacing.sleep(config().get("pacing", {}).get(scale_key, [2, 5]))


# ---------------- 各步骤（存草稿/提交之前的步骤只改本地编辑器，可重复执行） ----------------
def _fill_title(sess, spec, title):
    sel = spec["title"]["selector"]

    def f(p):
        loc = p.locator(sel).first
        loc.click(timeout=8000)
        loc.fill("")
        from geo.platforms import pacing

        pacing.human_type(p, title, "agent_publish")
        return loc.input_value() if loc.evaluate("e => 'value' in e") else loc.inner_text()

    got = sess.call(f, timeout=120)
    return {
        "ok": (got or "").strip() == title.strip(),
        "typed": len(title),
        "observed_length": len((got or "").strip()),
    }


_PASTE_JS = """([sel, html, text, frameSel]) => {
  const doc = frameSel ? document.querySelector(frameSel).contentDocument : document;
  const el = doc.querySelector(sel); if (!el) return {ok: false, why: 'no_editor'};
  el.focus();
  const dt = new DataTransfer(); dt.setData('text/html', html); dt.setData('text/plain', text);
  const ev = new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true});
  const handled = !el.dispatchEvent(ev);
  if (!handled) { el.innerHTML = html; el.dispatchEvent(new InputEvent('input', {bubbles: true})); }
  return {ok: true, handled_by_editor: handled, len: (el.innerText || '').length};
}"""


def _fill_body(sess, spec, html: str, text: str):
    b = spec["body"]
    if b.get("mode") == "html_frame":
        # UEditor 等 iframe 富文本：直接写 iframe body 并触发 input（不走 paste 事件：实测 UEditor 的
        # paste 监听会额外插入 "}" 与零宽字符）。发布时由编辑器读取 DOM。
        js = """([sel, html, frameSel]) => {
            const doc = frameSel ? document.querySelector(frameSel).contentDocument : document;
            const el = doc && doc.querySelector(sel);
            if (!el) return {ok: false, why: 'no_editor'};
            el.innerHTML = html;
            el.dispatchEvent(new InputEvent('input', {bubbles: true}));
            return {ok: true, len: (el.innerText || '').length};
        }"""
        return sess.call(lambda p: p.evaluate(js, [b["selector"], html, b.get("frame")]))
    if b.get("mode", "paste_html") == "type":

        def f(p):
            p.locator(b["selector"]).first.click(timeout=8000)
            p.keyboard.type(text, delay=5)
            return {"ok": True, "len": len(text)}

        return sess.call(f, timeout=600)
    return sess.call(lambda p: p.evaluate(_PASTE_JS, [b["selector"], html, text, b.get("frame")]))


def _upload(sess, spec, files: list[str], already: int):
    im = spec.get("images") or {}
    if not files:
        return {"ok": True, "uploaded": 0, "why": "no_images"}
    if already:  # 图片张数不能证明编辑器中已有图片属于本次操作。
        return {"ok": False, "blocked": "existing_draft", "uploaded": already}
    if im.get("mode") == "paste":
        # 百家号 UEditor 没有图片文件输入（2026-12-15 实测）：把图片以 File 放进 paste 事件，
        # UEditor 会走自己的上传并插入 <img data-from-paste=1>。不绕过平台上传通道。
        import base64 as _b64

        frame = im.get("frame") or "iframe#ueditor_0"
        js = """async ({b64, name, mime, frame}) => {
            const bin = atob(b64); const arr = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
            const f = document.querySelector(frame);
            if (!f || !f.contentDocument) return {ok: false, why: 'no_frame'};
            const body = f.contentDocument.body;
            body.focus();
            const dt = new DataTransfer();
            dt.items.add(new File([arr], name, {type: mime}));
            body.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
            return {ok: true};
        }"""
        for path in files[already:]:
            from pathlib import Path

            fp = Path(path)
            mime = "image/png" if fp.suffix.lower() == ".png" else "image/jpeg"
            b64 = _b64.b64encode(fp.read_bytes()).decode()
            r = sess.call(
                lambda page, b64=b64, name=fp.name, mime=mime, frame=frame: page.evaluate(
                    js, {"b64": b64, "name": name, "mime": mime, "frame": frame}
                ),
                timeout=120,
            )
            if not (r or {}).get("ok"):
                return {
                    "ok": False,
                    "uploaded": already,
                    "why": (r or {}).get("why", "paste_failed"),
                }
            t0 = time.time()
            while time.time() - t0 < float(im.get("wait_s", 60)):
                st = _state(sess, spec)
                if st["uploaded"] > already:
                    already = st["uploaded"]
                    break
                if _blocked(st):
                    return {"ok": False, "uploaded": already, "blocked": _blocked(st)}
                time.sleep(1)
            else:
                return {"ok": False, "uploaded": already, "why": "paste_upload_timeout"}
        return {"ok": already >= len(files), "uploaded": already}
    if not im.get("input"):
        return {"ok": False, "uploaded": 0, "why": "no_input"}

    def f(p):
        p.locator(im["input"]).first.set_input_files(files)

    sess.call(f, timeout=120)
    t0 = time.time()
    while time.time() - t0 < float(im.get("wait_s", 60)):
        st = _state(sess, spec)
        if not im.get("done_selector") or st["uploaded"] >= len(files):
            return {
                "ok": True,
                "uploaded": st["uploaded"] if im.get("done_selector") else len(files),
            }
        if _blocked(st):
            return {"ok": False, "blocked": _blocked(st)}
        time.sleep(1)
    return {"ok": False, "uploaded": _state(sess, spec)["uploaded"], "why": "upload_timeout"}


def _tags(sess, spec, tags: list[str]):
    tg = spec.get("tags") or {}
    if not tg.get("selector") or not tags:
        return {"ok": True, "skipped": True}

    def f(p):
        loc = p.locator(tg["selector"]).first
        for t in tags[: int(tg.get("max", 5))]:
            loc.click(timeout=5000)
            p.keyboard.type(t, delay=60)
            p.keyboard.press("Enter")
        return True

    sess.call(f, timeout=60)
    return {"ok": True, "n": min(len(tags), int(tg.get("max", 5)))}


def _label_check(lab: dict) -> bool:
    """声明是否配置了可核对的勾选态（选择器、勾选后出现的文字，或按选项文字找复选框）。"""
    return bool(lab.get("checked_selector") or lab.get("checked_text") or lab.get("checked_label"))


def _ai_label(sess, spec):
    lab = spec.get("ai_label") or {}

    def is_checked() -> bool | None:
        return sess.call(lambda p: p.evaluate(_LABEL_CHECKED_FN, spec))

    if _label_check(lab):
        checked = is_checked()
        if checked is None:
            return {"ok": False, "stage": "ambiguous"}
        if checked is True:
            return {"ok": True, "already": True}
    if lab.get("open_text") and not _click(sess, lab.get("open_selector"), lab["open_text"]):
        return {"ok": False, "stage": "open"}
    if lab.get("open_text"):
        _pause()
    ok = _click(sess, lab.get("selector"), lab.get("text"))
    if ok and lab.get("confirm_text"):
        if not _click(sess, lab.get("confirm_selector"), lab["confirm_text"]):
            return {"ok": False, "stage": "confirm"}
        _pause()
    verified = bool(ok)
    if ok and _label_check(lab):
        # 组件勾选态可能晚一拍才写进 DOM：最多等 3 秒。
        verified = False
        for _ in range(6):
            if is_checked():
                verified = True
                break
            time.sleep(0.5)
    return {"ok": bool(ok and verified), "clicked": bool(ok), "verified": bool(verified)}


def _cover(sess, spec):
    """设置封面（百家号等）：打开封面弹层 → 选默认首图 → 确定。不设置封面时平台会提示“请添加封面”。"""
    c = spec.get("cover") or {}
    if not c:
        return {"ok": True, "skipped": True}
    if not _click(sess, c.get("open_selector"), c.get("open_text") or ["选择封面"]):
        return {"ok": False, "stage": "open"}
    _pause()
    ok = _click(sess, c.get("confirm_selector"), c.get("confirm_text") or ["确定"])
    _pause()
    return {"ok": bool(ok), "confirmed": bool(ok)}


def _find_link(sess, spec, title: str) -> str | None:
    """提交后找作品链接：成功页里的链接，或作品管理列表里标题匹配的那一条。"""
    lk = spec.get("result") or {}
    pat = lk.get("link_selector")
    if not pat:
        return None

    def f(p):
        for a in p.locator(pat).all():
            t = (a.inner_text() or "") + " " + (a.get_attribute("title") or "")
            href = a.get_attribute("href")
            if href and (not lk.get("match_title", True) or title[:12] in t):
                return p.evaluate("h => new URL(h, location.href).href", href)
        return None

    t0 = time.time()
    url = sess.call(f)
    while url is None and time.time() - t0 < float(lk.get("wait_s", 20)):  # 提交后页面可能还在跳转
        time.sleep(1)
        url = sess.call(f)
    if url is None and lk.get("manage_url"):
        sess.goto(lk["manage_url"])
        _pause()
        if _origin(sess.call(lambda p: p.url)) != _origin(spec["editor_url"]):
            return None
        # 作品管理页卡片可能是纯 JS 按钮、没有 <a href>（抖音 2026-12 实测）；在已登录页面里
        # 调作品列表接口，按标题匹配取 aweme_id，再按配置模板拼公开链接。
        api_path = lk.get("api_path")
        if api_path:
            ids = sess.call(
                lambda p: p.evaluate(
                    """async ({path, needle}) => {
                        try {
                          const r = await fetch(path, {credentials: 'include'});
                          const d = await r.json();
                          const out = [];
                          const walk = (o) => {
                            if (!o || typeof o !== 'object') return;
                            if (Array.isArray(o)) { o.forEach(walk); return; }
                            if (o.aweme_id && typeof o.desc === 'string' && o.desc.includes(needle)) out.push(String(o.aweme_id));
                            Object.values(o).forEach(walk);
                          };
                          walk(d);
                          return out;
                        } catch (e) { return []; }
                      }""",
                    {"path": api_path, "needle": title[:8]},
                )
            )
            if ids:
                tpl = lk.get("link_template") or "https://www.douyin.com/note/{id}"
                return tpl.format(id=ids[0])
        url = sess.call(f)
    return url


# ---------------- 主流程 ----------------
def _materials(s: Session, item: ContentItem, channel: str) -> dict:
    ver = s.scalar(
        select(ContentVersion).where(
            ContentVersion.item_id == item.id, ContentVersion.version == item.current_version
        )
    )
    pack = ((item.brief or {}).get("packages") or {}).get(channel) or {}
    if (
        ver is None
        or not pack
        or type(pack.get("content_version")) is not int
        or pack.get("content_version") != item.current_version
    ):
        raise AgentPublishError("no_package：先生成该渠道当前版本的图文包")
    if pack.get("ok") is not True:
        raise AgentPublishError(
            "package_not_ok：图文包未通过检查："
            + "、".join(map(str, pack.get("issues") or []))[:200]
        )
    body = re.sub(r"\s*\[图\d+\]\s*", "\n", pack["body"]).strip()
    html = "".join(f"<p>{_esc(x)}</p>" for x in body.split("\n") if x.strip())
    files = []
    for im in pack.get("images") or []:
        try:
            a = s.get(MediaAsset, uuid.UUID(str(im["asset_id"])))
            if a is None or a.subject_id != item.subject_id or a.status != "active":
                raise FileNotFoundError
            files.append(str(file_of(a)))
        except (FileNotFoundError, KeyError, ValueError):
            raise AgentPublishError("image_missing：请重新选择当前对象的有效素材") from None
    return {
        "ver": ver,
        "title": pack["title"],
        "text": body,
        "html": html,
        "files": files,
        "tags": pack.get("tags") or [],
    }


def _esc(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _origin(url: str) -> tuple[str, str, int]:
    try:
        parts = urlsplit(url)
        if parts.scheme in ("https", "http") and parts.hostname and parts.username is None:
            return (
                parts.scheme,
                parts.hostname,
                parts.port or (443 if parts.scheme == "https" else 80),
            )
    except (TypeError, ValueError):
        pass
    raise AgentPublishError("invalid_editor：编辑器地址不符合目标要求")


def _prepare(s: Session, item: ContentItem, channel: str, acc: ChannelAccount) -> tuple:
    """刷新配置与不可换绑的操作身份。只读找链接选择器可以修正，写入参数不可沿用旧意图。"""
    spec = spec_for(channel, fresh=True)
    t = target_for(channel)
    assert_writable(t)
    mode = "submit" if _submit_enabled(t) else "draft"
    if t.kind != "browser_agent" or acc.subject_id != item.subject_id or acc.channel_key != channel:
        raise AgentPublishError("wrong_target：账号或渠道与内容不符")
    if acc.role != "secondary":
        raise AgentPublishError("no_secondary_account：只用副账号发布")
    if acc.declaration_status not in {"required", "not_required"}:
        raise AgentPublishError("declaration_unknown：请先核实渠道声明要求")
    if t.environment == "production":
        if spec.get("verified") is not True:
            raise AgentPublishError("unverified_skill：该渠道发布选择器尚未经实测核对")
        if acc.mode != "browser":
            raise AgentPublishError("browser_not_enabled：该副账号未授权浏览器发布")
    origin = _origin(t.base_url)
    result = spec.get("result") or {}
    api_path = result.get("api_path")
    if (
        _origin(spec["editor_url"]) != origin
        or (result.get("manage_url") and _origin(result["manage_url"]) != origin)
        or (api_path and not re.fullmatch(r"/(?!/)[^\\\s]+", api_path))
        or (t.environment == "test" and origin[1] not in {"localhost", "127.0.0.1", "::1"})
        or (t.environment == "production" and origin[0] != "https")
    ):
        raise AgentPublishError("wrong_editor：编辑器与写入目标不一致")
    m = _materials(s, item, channel)
    order = spec.get("steps", DEFAULT_STEPS)
    if not isinstance(order, list) or not all(name in [*DEFAULT_STEPS, "cover"] for name in order):
        raise AgentPublishError("invalid_steps：发布步骤配置无效")
    required = {"title", "body"}
    if m["files"]:
        required.add("images")
    if acc.declaration_status == "required":
        label = spec.get("ai_label") or {}
        if not _label_check(label) or "ai_label" not in order:
            raise AgentPublishError("ai_label_unconfigured：必须配置并执行平台 AI 声明")
        required.add("ai_label")
    if not required.issubset(order) or len(order) != len(set(order)):
        raise AgentPublishError("invalid_steps：发布步骤缺失或重复")
    ver = m["ver"]
    binding = [
        str(item.id),
        str(item.subject_id),
        str(item.action_id),
        item.current_version,
        str(ver.id),
        ver.title,
        ver.body_html,
        ver.check_report,
        item.brief["packages"][channel],
        channel,
        profile_for(channel, acc),
        acc.mode,
        acc.role,
        acc.status,
        acc.declaration_status,
        t.base_url,
        t.environment,
        {k: v for k, v in spec.items() if k != "result"},
    ]
    expected = {
        "title": m["title"],
        "images": len(m["files"]),
        "mode": mode,
        "account": acc.handle,
        "account_id": str(acc.id),
        "target": t.key,
        "binding": hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest(),
    }
    return spec, t, m, expected


def _allowed(s, item, ver, acc):
    violations = check_publish_allowed(s, item, ver, acc)
    if violations:
        raise AgentPublishError("guard：" + "、".join(violations))


def _receipt(pub: Publication) -> tuple:
    return (
        pub.item_id,
        pub.target_key,
        pub.published_version,
        pub.remote_id,
        pub.remote_url,
        pub.remote_state,
        pub.verification,
        pub.updated_at,
        pub.declaration,
    )


def _latest_op(s: Session, pub: Publication) -> PublishOperation | None:
    return s.scalar(
        select(PublishOperation)
        .where(PublishOperation.publication_id == pub.id, PublishOperation.kind == "agent")
        .order_by(PublishOperation.created_at.desc(), PublishOperation.id.desc())
        .limit(1)
    )


_PENDING = {"intent", "paused", "unknown"}
_CLICKED = {"committing", "committed"}


def _previous(
    pub: Publication, op: PublishOperation | None, ver: int, expected: dict
) -> dict | None:
    """决定已有记录是否可续跑。未决提交仅允许原账号、原模式、原版本核对。"""
    if (
        op
        and op.status in _PENDING
        and (op.target_version != ver or op.expected_outcome != expected)
    ):
        raise AgentPublishError("identity_changed：未决操作与当前版本、账号或模式不同，须人工核对")
    result = {
        "status": "needs_verification",
        "url": pub.remote_url,
        "publication_id": str(pub.id),
        "verification": pub.verification,
        "phase": op.phase if op else None,
        "reason": "readback_needs_verification",
    }
    if pub.remote_url or pub.remote_id or pub.verification == "passed":
        if pub.published_version != ver:
            raise AgentPublishError("existing_receipt：已有其他版本的发布回执，不能覆盖")
        if (
            pub.remote_state == "published"
            and pub.verification == "passed"
            and (pub.remote_url or pub.remote_id)
        ):
            result.update(status="already_published", reason=None)
        return result
    if not op:
        return result if pub.remote_state == "draft" else None
    if op.status == "done" and pub.remote_state == "draft":
        # 仅同一已确认草稿允许另建一次提交；绝不重新解释未决提交。
        if op.target_version != ver or op.expected_outcome != {**expected, "mode": "draft"}:
            raise AgentPublishError("draft_changed：草稿与当前内容或账号不符，须人工核对")
        if expected["mode"] == "submit":
            return None
        return {**result, "status": "draft_saved", "reason": None}
    if op.phase in _CLICKED:
        # 仅续用原操作进入核对段，不得再填表。点击意图中断、无法确定是否到达平台，交人工。
        return None if op.status in {"paused", "unknown"} else result
    return result if op.status in {"done", "unknown"} else None


def _open_op(
    s: Session, pub: Publication, ver: int, expected: dict, last: PublishOperation | None
) -> PublishOperation:
    if last and last.status in _PENDING:
        return last
    op = PublishOperation(
        publication_id=pub.id,
        kind="agent",
        phase="prepare",
        target_version=ver,
        expected_outcome=expected,
        status="intent",
        result={"steps": {}},
    )
    s.add(op)
    s.flush()
    return op


def _log(op: PublishOperation, step: str, r: dict) -> None:
    op.result = {**(op.result or {}), "steps": {**(op.result or {}).get("steps", {}), step: r}}


def _account(s: Session, item: ContentItem, channel: str, account_id) -> ChannelAccount:
    if item is None:
        raise AgentPublishError("missing_item：找不到待发布内容")
    s.flush()
    s.expire_all()
    try:
        acc = pick_account(s, item.subject_id, channel, account_id)
    except AccountPickError as e:
        raise AgentPublishError(str(e)) from e
    if acc is None or acc.role != "secondary":
        raise AgentPublishError("no_secondary_account：只用副账号发布")
    return acc


_OWNER_CODES = {
    "browser_not_enabled",
    "declaration_unknown",
    "no_secondary_account",
    "unverified_skill",
}


def preflight(s: Session, item: ContentItem, channel: str) -> dict | None:
    """不开浏览器的 Agent 发布前自检（与真正发布时的第一道检查相同）。

    渠道没有 Agent 技能或写入开关没开时返回 None（走半自动发布，不算 Agent 阻塞）；
    否则返回 {"ok": True} 或 {"ok": False, "code": 停止原因, "owner": 是否需负责人处理}。
    """
    try:
        spec_for(channel, fresh=True)
        t = target_for(channel)
        assert_writable(t)
    except (AgentPublishError, WriteRefused):
        return None
    try:
        expected_identity(s, item, channel)
    except AgentPublishError as e:
        code = str(e).split("：", 1)[0]
        return {"ok": False, "code": code, "owner": code in _OWNER_CODES}
    except WriteRefused:
        return None
    return {"ok": True}


def pending_attempt(s: Session, item: ContentItem, channel: str) -> dict | None:
    """这篇在这个渠道是否有停下等人处理、还没点发布的 Agent 尝试（给“需要人做的事”用）。"""
    pub = s.scalar(
        select(Publication).where(Publication.item_id == item.id, Publication.target_key == channel)
    )
    if pub is None or pub.remote_url or pub.verification == "passed":
        return None
    op = _latest_op(s, pub)
    if op is None or op.status not in _PENDING:
        return None
    r = op.result or {}
    return {
        "status": op.status,
        "phase": op.phase,
        "reason": r.get("reason"),
        "clicked": op.phase in _CLICKED,
    }


def abandoned_placeholder(s: Session, pub: Publication) -> bool:
    """Only an explicitly abandoned, unclicked attempt allows a fresh start."""
    if pub.remote_url or pub.verification == "passed":
        return False
    last = _latest_op(s, pub)
    return bool(
        last
        and last.status == "failed"
        and last.phase not in _CLICKED
        and (last.result or {}).get("reason") == "abandoned_by_user"
    )


def abandon_attempt(
    s: Session, item: ContentItem, channel: str, *, operation_id: uuid.UUID | None = None
) -> dict:
    """真人核对窗口后放弃一次还没点发布/存草稿的尝试。

    只放弃未点击的意图：编辑器里留下的半成品不会被系统沿用（下次打开仍会因 existing_draft 停下，
    由真人清空）。点过提交的尝试结果未知，只能核对回执，不能放弃。
    """
    pub = s.scalar(
        select(Publication).where(Publication.item_id == item.id, Publication.target_key == channel)
    )
    if pub is None:
        raise AgentPublishError("nothing_pending：没有未完成的尝试")
    with _exclusive(f"item:{item.id}:{channel}"):
        s.refresh(pub, with_for_update=True)
        op = _latest_op(s, pub)
        if op is not None:
            s.refresh(op, with_for_update=True)
        if op is None or op.status not in _PENDING:
            raise AgentPublishError("nothing_pending：没有未完成的尝试")
        if operation_id is not None and op.id != operation_id:
            raise AgentPublishError("attempt_changed：尝试已更新，请刷新后核对")
        if pub.remote_url or pub.verification == "passed" or op.phase in _CLICKED:
            raise AgentPublishError("already_clicked：已点过发布/存草稿，只能核对回执")
        op.status = "failed"
        op.result = {**(op.result or {}), "last": "abandoned", "reason": "abandoned_by_user"}
        op.finished_at = datetime.now(UTC)
        s.commit()
        return {"status": "abandoned", "operation_id": str(op.id), "phase": op.phase}


def _fingerprint(s: Session, expected: dict, item: ContentItem, channel: str) -> str:
    """Bind the preview to the last attempt as well as the reviewed materials."""
    pub = s.scalar(
        select(Publication)
        .where(Publication.item_id == item.id, Publication.target_key == channel)
        .execution_options(populate_existing=True)
    )
    op = _latest_op(s, pub) if pub else None
    last = [str(op.id), op.status, op.phase] if op else None
    receipt = [str(pub.id), *_receipt(pub)] if pub else None
    data = json.dumps([expected, item.status, last, receipt], sort_keys=True, default=str)
    return hashlib.sha256(data.encode()).hexdigest()


def approval(s: Session, item: ContentItem, channel: str, account_id=None, *, review=False) -> dict:
    """页面预览、入队和执行时都核对同一内容、账号、提交模式和操作。"""
    acc = _account(s, item, channel, account_id)
    _, _, material, expected = _prepare(s, item, channel, acc)
    _allowed(s, item, material["ver"], acc)
    # Only an explicit review of this account returns draft text. Never return file paths.
    preview = {"identity": _fingerprint(s, expected, item, channel), "mode": expected["mode"]}
    if review:
        images = item.brief["packages"][channel].get("images") or []
        preview["material"] = {
            "title": material["title"],
            "text": material["text"],
            "tags": material["tags"],
            "asset_ids": [str(im["asset_id"]) for im in images],
        }
    return preview


def expected_identity(s: Session, item: ContentItem, channel: str, account_id=None) -> str:
    return approval(s, item, channel, account_id)["identity"]


def agent_publish(
    s: Session,
    item: ContentItem,
    channel: str,
    sess=None,
    account_id=None,
    fetchers=None,
    *,
    expected_identity: str | None = None,
) -> dict:
    """执行（或从断点继续）一次 Agent 发布。点击后只允许核对，不能重放提交。"""
    acc = _account(s, item, channel, account_id)
    profile = profile_for(channel, acc)
    with (
        _exclusive(f"subject:{item.subject_id}"),
        _exclusive(f"item:{item.id}:{channel}"),
        profile_guard(profile),
    ):
        return _publish_locked(s, item, channel, acc, sess, fetchers, expected_identity)


def _publish_locked(
    s: Session,
    item: ContentItem,
    channel: str,
    acc: ChannelAccount,
    sess,
    fetchers,
    expected_identity: str | None,
) -> dict:
    from geo.runners import browser as B

    s.expire_all()
    spec, t, m, expected = _prepare(s, item, channel, acc)
    if expected_identity is not None and expected_identity != _fingerprint(
        s, expected, item, channel
    ):
        raise AgentPublishError("queue_changed：排队期间账号、内容或授权已变化，请重新核对")
    mode = expected["mode"]
    pub = s.scalar(
        select(Publication).where(Publication.item_id == item.id, Publication.target_key == channel)
    )
    last = _latest_op(s, pub) if pub else None
    if pub and (previous := _previous(pub, last, item.current_version, expected)):
        return previous
    # A previous click may already have used the last weekly slot even
    # though no receipt has arrived. Allow reconciliation of that operation.
    if mode == "submit" and not (last and last.phase in _CLICKED and last.status in _PENDING):
        pending = (
            select(PublishOperation.id)
            .join(Publication, Publication.id == PublishOperation.publication_id)
            .join(ContentItem, ContentItem.id == Publication.item_id)
            .where(
                ContentItem.subject_id == item.subject_id,
                Publication.verification != "passed",
                PublishOperation.kind == "agent",
                PublishOperation.status.in_(_PENDING),
                PublishOperation.phase.in_(_CLICKED),
                PublishOperation.expected_outcome["mode"].astext.is_distinct_from("draft"),
            )
            .limit(1)
        )
        if s.scalar(pending):
            raise AgentPublishError("pending_submit：有提交结果尚未核实，请先核对发布回执")
    _allowed(s, item, m["ver"], acc)
    if pub is None:
        pub = Publication(item_id=item.id, target_key=channel, slug=f"agent-{item.id.hex[:12]}")
        s.add(pub)
        s.flush()
    op = _open_op(s, pub, item.current_version, expected, last)
    receipt = _receipt(pub)
    s.commit()  # 意图先落库：进程中断后据此核对，不重复提交

    # 持久会话：窗口保持打开（真人登录态、验证都在这个窗口里）
    profile = profile_for(channel, acc)
    sess = sess or B.get_session(profile)
    if t.environment == "production" and getattr(sess, "profile", None) != profile:
        raise AgentPublishError("wrong_profile：浏览器与副账号不匹配")
    epoch = getattr(sess, "_control_epoch", None)

    def check_editor() -> None:
        if (
            getattr(sess, "control_owner", None) != "agent"
            or getattr(sess, "_control_epoch", None) != epoch
            or _origin(sess.call(lambda page: page.url)) != _origin(t.base_url)
        ):
            raise AgentPublishError("editor_changed：浏览器控制权或编辑器地址已变化，请人工核对")

    def revalidate(*, committing: bool = False) -> None:
        # 不把慢浏览器调用放进事务。之前的各阶段只使用已提交的意图，重新读取时不能信任 ORM 缓存。
        phase, status, progress = op.phase, op.status, op.result
        s.expire_all()
        # 与 record_publication 保持相同的行锁顺序。浏览器动作前提交并释放。
        for row in (item, acc, pub, op):
            s.refresh(row, with_for_update=True)
        if (
            _latest_op(s, pub) is not op
            or op.target_version != item.current_version
            or op.expected_outcome != expected
            or _receipt(pub) != receipt
            or (op.phase, op.status, op.result) != (phase, status, progress)
        ):
            raise AgentPublishError("operation_changed：内容、发布意图或回执已变化，须人工核对")
        _, _, material, current = _prepare(s, item, channel, acc)
        if current != expected:
            raise AgentPublishError(
                "identity_changed：内容、账号、提交模式或渠道授权已变化，须人工核对"
            )
        _allowed(s, item, material["ver"], acc)
        if committing:
            op.phase = "committing"
            if mode == "submit":
                op.result = {
                    **(op.result or {}),
                    "submit_started_at": datetime.now(UTC).isoformat(),
                }
        s.commit()

    def stop(status: str, reason: str | None = None, **kw) -> dict:
        op.status = {"paused": "paused", "needs_verification": "unknown", "failed": "failed"}.get(
            status, "done"
        )
        op.result = {**(op.result or {}), "last": status, "reason": reason, **kw}
        if op.status in ("done", "failed"):
            op.finished_at = datetime.now(UTC)
        s.commit()
        return {
            "status": status,
            "phase": op.phase,
            "reason": reason,
            "publication_id": str(pub.id),
            "operation_id": str(op.id),
            "profile": profile,
            **kw,
        }

    committed = op.phase in _CLICKED
    if not committed:
        revalidate()
        sess.goto(spec["editor_url"])
        _pause("page_settle_s")
        st = _state(sess, spec)
        if b := _blocked(st):
            op.phase = "open"
            return stop("paused", b)
        if st.get("existing_draft") or st.get("uploaded"):
            op.phase = "open"
            fields = st.get("draft_parts")
            parts = [
                k
                for k in ("title", "body", "resume_prompt")
                if isinstance(fields, list) and k in fields
            ]
            if st.get("uploaded"):
                parts.append("images")
            return stop("paused", "existing_draft", draft_parts=parts)
        # 步骤顺序可按平台配置：抖音图文必须先上传图片，标题/正文编辑器才出现（2026-12-15 实测）。
        step_fns = {
            "title": lambda: _fill_title(sess, spec, m["title"]),
            "body": lambda: _fill_body(sess, spec, m["html"], m["text"]),
            "images": lambda: _upload(sess, spec, m["files"], _state(sess, spec)["uploaded"]),
            "tags": lambda: _tags(sess, spec, m["tags"]),
            "ai_label": lambda: (
                _ai_label(sess, spec)
                if acc.declaration_status != "not_required"
                else {"ok": True, "skipped": True}
            ),
            "cover": lambda: _cover(sess, spec),
        }
        order = spec.get("steps", DEFAULT_STEPS)
        steps = [(name, step_fns[name]) for name in order if name in step_fns]
        for name, fn in steps:
            revalidate()
            check_editor()
            op.phase = name
            r = fn()
            _log(op, name, r)
            s.commit()
            st = _state(sess, spec)
            if b := r.get("blocked") or _blocked(st):
                return stop("paused", b)
            if r.get("ok") is not True or (
                name == "ai_label" and acc.declaration_status == "required" and r.get("skipped")
            ):
                return stop("failed", f"{name}_failed", detail=r)
            _pause()
        # 唯一的远端写入点：先标 committing 再点
        check_editor()
        if b := _blocked(_state(sess, spec)):
            return stop("paused", b)
        require_label = acc.declaration_status == "required"
        prior_phase = op.phase

        def pause_mismatch():
            # No click was attempted. Keep this operation resumable.
            op.phase = prior_phase
            return stop(
                "paused",
                "editor_mismatch",
                mismatch=_mismatch(sess, spec, m, require_label),
            )

        if not _matches(sess, spec, m, require_label):
            return pause_mismatch()
        revalidate(committing=True)
        btn = spec["submit" if mode == "submit" else "draft"]
        check_editor()
        # The page may have re-rendered while the intent was being committed.
        if not _matches(sess, spec, m, require_label):
            return pause_mismatch()
        if not _click(sess, btn.get("selector"), btn.get("text")):
            op.phase = "ai_label"  # 按钮没点到：远端没变化，可安全重试
            return stop("failed", f"{mode}_button_not_found")
        if btn.get("confirm_text"):
            _pause()
            if b := _blocked(_state(sess, spec)):
                return stop("paused", b)
            revalidate()
            check_editor()
            if not _click(sess, None, btn["confirm_text"]):
                return stop("needs_verification", "confirmation_missing")
        op.phase = "committed"
        s.commit()
        _pause("after_commit_s")
    # 已点过存草稿/提交：之后只核对，不再点击
    st = _state(sess, spec)
    if b := _blocked(st):
        return stop("paused", b)
    if mode == "draft":
        t0 = time.time()
        while not st.get("success") and time.time() - t0 < 12:
            time.sleep(0.5)
            st = _state(sess, spec)
            if b := _blocked(st):
                return stop("paused", b)
        if not st.get("success"):
            # 不能只因为点到了按钮就报“草稿已保存”；没看到平台成功信号就交回人工核对。
            return stop("needs_verification", "draft_save_unverified", success_text=False)
        revalidate()
        s.refresh(pub, with_for_update=True)
        if _receipt(pub) != receipt:
            return stop("needs_verification", "receipt_changed")
        pub.remote_state = "draft"
        pub.declaration = {
            **(pub.declaration or {}),
            "mode": "agent",
            "agent": AGENT_VERSION,
            "draft_saved_at": datetime.now(UTC).isoformat(),
            "account": acc.handle,
            "account_id": str(acc.id),
        }
        return stop("draft_saved", None, success_text=True)
    url = _find_link(sess, spec, m["title"])
    if not url:
        return stop("needs_verification", "link_not_found", success_text=st.get("success"))
    from geo.publish.manual import ManualPublishError, record_publication

    revalidate()
    label = (op.result or {}).get("steps", {}).get("ai_label") or {}
    declared = label.get("ok") is True and not label.get("skipped")
    if acc.declaration_status == "required" and not declared:
        return stop("needs_verification", "declaration_unconfirmed")
    submitted = (op.result or {}).get("submit_started_at")
    try:
        when = datetime.fromisoformat(submitted) if submitted else None
    except (TypeError, ValueError):
        when = None
    if when is not None and (when.tzinfo is None or not op.created_at <= when <= datetime.now(UTC)):
        when = None
    try:
        record_publication(
            s,
            item,
            pub,
            acc,
            url,
            m["title"],
            m["html"],
            ai_label_applied=declared,
            mode="agent",
            violations=[],
            fetchers=fetchers,
            published_at=when,
            extra={
                "agent": AGENT_VERSION,
                "operation_id": str(op.id),
                "submit_time_known": when is not None,
            },
            check_domain=t.environment == "production",
        )
    except ManualPublishError:
        # 点击后核对冲突时保留 committing/committed，后续只能再次核对，不能重放点击。
        s.rollback()
        s.refresh(op, with_for_update=True)
        if op.phase not in _CLICKED or op.status not in _PENDING or op.expected_outcome != expected:
            raise AgentPublishError(
                "operation_changed：登记冲突后发布意图已变化，请人工核对"
            ) from None
        return stop("needs_verification", "receipt_conflict")
    passed = pub.verification == "passed"
    return stop(
        "done" if passed else "needs_verification",
        None if passed else f"readback_{pub.verification}",
        url=url,
        verification=pub.verification,
    )
