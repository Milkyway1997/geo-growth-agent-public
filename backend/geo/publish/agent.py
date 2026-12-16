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
  return {
    existing_draft: filled(spec.title) || filled(spec.body)
      || ((spec.resume_prompt || {}).text_contains || []).some(t => text.includes(t)),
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


_MATCH_JS = r"""([spec, title, body, count, requireLabel]) => {
  const norm = text => (text || '').replace(/[\u200b-\u200d\ufeff]+/gu, '').replace(/\s+/gu, ' ').trim();
  const doc = cfg => cfg.frame ? document.querySelector(cfg.frame)?.contentDocument : document;
  const read = cfg => {
    const el = doc(cfg)?.querySelector(cfg.selector);
    return norm(el?.value ?? el?.innerText);
  };
  try {
    if (!norm(title) || !norm(body) || read(spec.title) !== norm(title)
        || read(spec.body) !== norm(body)) return false;
    const images = spec.images || {};
    if (count && (!images.done_selector
        || doc(images)?.querySelectorAll(images.done_selector).length !== count)) return false;
    if (!requireLabel) return true;
    const label = spec.ai_label || {};
    if (label.checked_selector) {
      const el = document.querySelector(label.checked_selector);
      return Boolean(el && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden');
    }
    return Boolean(label.checked_text && document.body.innerText.includes(label.checked_text));
  } catch (e) { return false; }
}"""


def _matches(sess, spec: dict, material: dict, require_label: bool) -> bool:
    """编辑器内核对，仅取布尔结果。图片张数不能代替逐图内容核验。"""
    args = [spec, material["title"], material["text"], len(material["files"]), require_label]
    return sess.call(lambda page: page.evaluate(_MATCH_JS, args)) is True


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


def _ai_label(sess, spec):
    lab = spec.get("ai_label") or {}

    def is_checked() -> bool:
        if lab.get("checked_selector") and sess.call(
            lambda p: p.locator(lab["checked_selector"]).count() > 0
        ):
            return True
        return bool(
            lab.get("checked_text")
            and sess.call(lambda p: lab["checked_text"] in (p.inner_text("body") or ""))
        )

    # 有些平台要先进“声明”弹层再选单选项（如抖音：自主声明 → 内容由AI生成 → 确定）。
    if (lab.get("checked_selector") or lab.get("checked_text")) and is_checked():
        return {"ok": True, "already": True}
    if lab.get("open_text") and not _click(sess, lab.get("open_selector"), lab["open_text"]):
        return {"ok": False, "stage": "open"}
    if lab.get("open_text"):
        _pause()
    ok = _click(sess, lab.get("selector"), lab.get("text"))
    if ok and lab.get("confirm_text"):
        _click(sess, lab.get("confirm_selector"), lab["confirm_text"])
        _pause()
    verified = (
        is_checked() if (lab.get("checked_selector") or lab.get("checked_text")) else bool(ok)
    )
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
        if (
            not (label.get("checked_selector") or label.get("checked_text"))
            or "ai_label" not in order
        ):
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
        .order_by(PublishOperation.created_at.desc())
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


def _fingerprint(expected: dict, item: ContentItem) -> str:
    return hashlib.sha256(json.dumps([expected, item.status], sort_keys=True).encode()).hexdigest()


def expected_identity(s: Session, item: ContentItem, channel: str, account_id=None) -> str:
    """API 排队前冻结本次请求的身份。摘要仅在后台任务闭包中传递。"""
    acc = _account(s, item, channel, account_id)
    _, _, material, expected = _prepare(s, item, channel, acc)
    _allowed(s, item, material["ver"], acc)
    return _fingerprint(expected, item)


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
    if expected_identity is not None and expected_identity != _fingerprint(expected, item):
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
            return stop("paused", "existing_draft")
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
        if not _matches(sess, spec, m, acc.declaration_status == "required"):
            return stop("paused", "editor_mismatch")
        revalidate(committing=True)
        btn = spec["submit" if mode == "submit" else "draft"]
        check_editor()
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
            extra={"agent": AGENT_VERSION, "operation_id": str(op.id)},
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
