"""配置驱动的通用消费端技能：选择器来自 config/surfaces.yaml。
引用完整性规则与千问一致：只有“能确认提取完整”才返回 True；无法确认返回 None（不进入引用率分母）。

0.2：
- 节奏：打开页面后等待稳定再发、分段输入（geo/platforms/pacing.py）；优先点“新对话”而不是反复重载页面。
- 未登录：以 URL 与“输入框不可见”为主，按钮文字只作辅助（DeepSeek 页面别处出现“登录”二字曾误报）。
- 结束信号：generating_gone（停止按钮消失）/ done_marker（回答操作栏出现，如 DeepSeek“朗读”）/ stability（文字稳定，最弱）。
- 来源：可用文字入口打开（如“搜索到 N 个网页”“参考 N 篇资料”）；面板链接按“点开后新出现的链接元素”收集，
  不依赖随机哈希 class，也不会把全页链接算进来；总数来自入口文字。
- 拒答：回答是拒答时最多点一次“重新生成”（不是重发问题），记录是否恢复。

0.3（2026-12-12，回归场景 M：豆包“参考 M 篇资料”只抓到 9 条 → 引用不完整；样本因读不到账号 → 协议 unknown 全部不计入）：
- 来源面板懒加载：边滚动面板边累计链接（按 href 去重），达到入口总数或滚不动为止；仍不足就如实记不完整。
- 账号：配置 account（selector + 可选 attr / regex）后从页面读出当前登录账号写入 observed_config.account，
  与连接绑定的账号核对；未配置或读不到 → 仍是 unknown（不冒充同一账号）。
"""

from __future__ import annotations

import re
import time
from urllib.parse import urlparse

from geo.evaluation.refusal import is_refusal
from geo.platforms import pacing
from geo.platforms.account_guard import restricted_notice
from geo.platforms.qwen_web.skill import Observation
from geo.runners.browser import BrowserSession

VERSION = "0.3"

_STATE_JS = """(spec) => {
  const q = (s) => { try { return s ? [...document.querySelectorAll(s)] : []; } catch (e) { return []; } };
  const vis = e => { const r = e.getBoundingClientRect(); const st = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none'; };
  const ans = q(spec.answer); const last = ans[ans.length - 1];
  const btn = [...document.querySelectorAll('button,[role=button],a')].filter(vis).map(b => (b.innerText || '').trim());
  const cap = spec.captcha || {};
  const bodyText = (document.body.innerText || '') + ' ' +
    [...document.querySelectorAll('*')].filter(e => e.children.length === 0)
      .map(e => e.textContent || '').join(' ');
  const captcha = (cap.text_contains || []).some(t => bodyText.includes(t)) ||
                  (cap.selectors || []).some(x => q(x).length > 0);
  const lo = spec.logged_out || {};
  // 提示类短文本（弹窗/toast/横幅/输入框占位）：用于识别封禁、禁言、违规提示
  const noticeSel = '[role=dialog],[role=alert],[role=status],[class*=toast],[class*=Toast],[class*=modal],' +
    '[class*=Modal],[class*=notification],[class*=Notification],[class*=banner],[class*=warning],[class*=Warning]';
  const notices = q(noticeSel).filter(vis).map(e => (e.innerText || '').trim()).filter(t => t && t.length <= 300);
  q(spec.input).forEach(e => { const ph = e.getAttribute('placeholder') || e.getAttribute('data-placeholder');
    if (ph) notices.push(ph); if (e.disabled || e.getAttribute('contenteditable') === 'false') notices.push('[input-disabled] ' + (ph || '')); });
  // 当前登录账号（可选配置）：元素文字或属性，按 regex 取第一处匹配
  const acc = spec.account || {};
  let account = null;
  if (acc.selector) {
    const re = acc.regex ? new RegExp(acc.regex) : null;
    for (const e of q(acc.selector)) {
      const v = ((acc.attr ? e.getAttribute(acc.attr) : e.innerText) || '').trim();
      if (!v) continue;
      if (!re) { account = v.slice(0, 80); break; }
      const m = v.match(re);
      if (m) { account = (m[1] || m[0]).slice(0, 80); break; }
    }
  }
  return {notices: notices.slice(0, 20), generating: q(spec.generating).filter(vis).length > 0, answers: ans.length, account,
          text: last ? last.innerText : '',
          done: q(spec.done).length,
          inputVisible: q(spec.input).some(vis),
          loginButton: (lo.button_text || []).some(t => btn.includes(t)),
          loginSelector: (lo.selectors || []).some(x => q(x).some(vis)),
          captcha, url: location.href};
}"""

# 来源面板懒加载：把“新出现链接”所在的可滚动容器往下滚一屏；返回是否还滚得动
_SCROLL_JS = """(spec) => {
  const src = spec.sources || {};
  const item = src.item || 'a[href^=http]';
  const links = src.container ? [...document.querySelectorAll(src.container + ' ' + item)]
    : [...document.querySelectorAll(item)].filter(a => !a.hasAttribute('data-geo-seen'));
  const last = links[links.length - 1];
  let el = last ? last.parentElement : null;
  while (el && el !== document.body) {
    const st = getComputedStyle(el);
    if (el.scrollHeight > el.clientHeight + 4 && /(auto|scroll)/.test(st.overflowY)) break;
    el = el.parentElement;
  }
  if (!el || el === document.body) return false;
  const before = el.scrollTop;
  el.scrollTop = before + Math.max(200, el.clientHeight * 0.9);
  return el.scrollTop > before;
}"""

# 点开来源入口前给页面上现有链接打标；点开后“没有标记的链接元素”就是面板里的来源
_MARK_JS = """() => { document.querySelectorAll('a[href]').forEach(a => a.setAttribute('data-geo-seen', '1')); }"""

_SRC_JS = """(spec) => {
  const src = spec.sources || {};
  const item = src.item || 'a[href^=http]';
  let links;
  if (src.container) {
    const c = document.querySelector(src.container);
    links = c ? [...c.querySelectorAll(item)] : [];
  } else {
    links = [...document.querySelectorAll(item)].filter(a => !a.hasAttribute('data-geo-seen'));
  }
  return {text: (document.body.innerText || '').slice(-20000),
          links: links.map(a => ({t: (a.innerText || '').trim().slice(0, 160), h: a.href}))};
}"""


def adapter_version(key: str, spec: dict) -> str:
    return f"{key}-generic-{VERSION}" + ("" if spec.get("verified") else "-unverified")


def _state(sess: BrowserSession, spec: dict) -> dict:
    return sess.call(lambda p: p.evaluate(_STATE_JS, spec))


def _logged_out(st: dict, spec: dict) -> bool:
    lo = spec.get("logged_out") or {}
    if any(u in st["url"] for u in lo.get("url_contains", [])):
        return True
    if st.get("loginSelector"):
        return True
    # 按钮文字只作辅助：输入框可见时不判未登录（页面别处常有“登录”字样）
    return bool(st.get("loginButton")) and not st.get("inputVisible")


def _click_text(sess: BrowserSession, texts: list[str]) -> bool:
    """点击以给定文字开头的可见元素（新对话、来源入口等），找不到返回 False。"""

    def f(p):
        for t in texts:
            loc = p.get_by_text(re.compile("^\\s*" + re.escape(t)))
            n = loc.count()
            for i in range(n - 1, -1, -1):
                el = loc.nth(i)
                if el.is_visible():
                    el.click(timeout=5000)
                    return True
        return False

    try:
        return bool(sess.call(f))
    except Exception:  # noqa: BLE001
        return False


def _open_new_chat(sess: BrowserSession, key: str, spec: dict) -> None:
    """新对话：页面已在本站时优先点“新对话”（不反复重载）；否则打开入口并等页面稳定。"""
    cfg = pacing.config(key)
    try:
        here = sess.call(lambda p: p.url) or ""
    except Exception:  # noqa: BLE001
        here = ""
    host = urlparse(spec["url"]).netloc
    if (
        host
        and host in here
        and spec.get("new_chat_text")
        and _click_text(sess, spec["new_chat_text"])
    ):
        pacing.sleep(cfg.get("new_chat_settle_s", [3, 8]))
        return
    sess.goto(spec["url"])
    pacing.sleep(cfg["page_settle_s"])


def _wait_input(sess: BrowserSession, spec: dict, timeout_s: float = 30) -> dict:
    t0 = time.time()
    st = _state(sess, spec)
    while not st.get("inputVisible") and time.time() - t0 < timeout_s and not st.get("captcha"):
        time.sleep(1)
        st = _state(sess, spec)
    return st


def _wait_finish(
    sess, spec: dict, before: dict, timeout_s: int, changed_from: str | None = None
) -> tuple[dict | None, str, str | None]:
    """等本轮回答结束。返回 (final_state, last_text, error)。
    changed_from：重新生成时，旧回答文字变化之前不算结束（旧回答的操作栏还在）。"""
    sig = spec.get("finish_signal", "generating_gone")
    stable_need = float(spec.get("stability_s", 12))
    t0, seen_gen, last_text, stable_since = time.time(), False, "", time.time()
    while time.time() - t0 < timeout_s:
        time.sleep(2)
        st = _state(sess, spec)
        if st.get("captcha"):
            return None, last_text, "captcha_required"
        seen_gen = seen_gen or st["generating"]
        if st["text"] != last_text:
            last_text, stable_since = st["text"], time.time()
        if not st["text"].strip() or st["answers"] < before.get("answers", 0):
            continue
        if changed_from is not None:
            if st["text"] == changed_from:
                continue
            changed_from, before = None, {**before, "done": 0}  # 已开始重新生成：之后按正常信号判断
        if sig == "generating_gone":
            if seen_gen and not st["generating"]:
                return st, last_text, None
        elif sig == "done_marker":
            # 回答操作栏（朗读/复制等）出现的数量比发送前多 → 本轮结束；文字也须稳定 2 秒防止早判
            if st["done"] > before.get("done", 0) and time.time() - stable_since >= 2:
                return st, last_text, None
        elif time.time() - stable_since >= stable_need and not st["generating"]:
            return st, last_text, None
    return None, last_text, "timeout_before_turn_finished"


def _regenerate(sess, spec: dict, key: str, timeout_s: int) -> tuple[dict | None, str | None]:
    """拒答后点一次“重新生成”。找不到按钮返回 (None, 'regenerate_not_found')。"""
    sel, texts = spec.get("regenerate"), spec.get("regenerate_text") or []
    before = _state(sess, spec)

    def click(p):
        if sel:
            loc = p.locator(sel)
            if loc.count():
                loc.last.click(timeout=5000)
                return True
        return False

    try:
        ok = bool(sess.call(click))
    except Exception:  # noqa: BLE001
        ok = False
    if not ok and texts:
        ok = _click_text(sess, texts)
    if not ok:
        return None, "regenerate_not_found"
    # 重新生成会替换最后一条回答：以“文字变化后再结束”为准
    st, _, err = _wait_finish(sess, spec, before, timeout_s, changed_from=before["text"])
    return st, err


def observe_answer(
    sess: BrowserSession, prompt: str, key: str, spec: dict, timeout_s: int = 240
) -> Observation:
    ver = adapter_version(key, spec)
    cfg_p = pacing.config(key)
    _open_new_chat(sess, key, spec)
    st = _wait_input(sess, spec)
    if note := restricted_notice(*(st.get("notices") or [])):
        # 封禁/禁言/违规提示：账号保护停用，不再发任何问题
        return Observation(
            "failed",
            error="account_restricted",
            evidence=[{"kind": "restricted_notice", "text": note}],
        )
    if st.get("captcha"):
        # 滑块/图片人机验证：必须真人完成，不绕过、不重试
        return Observation("failed", error="captcha_required")
    if _logged_out(st, spec):
        return Observation("failed", error="login_required")
    cfg = {
        "adapter": ver,
        "new_conversation": True,
        "finish_signal": spec.get("finish_signal", "generating_gone"),
    }
    if st.get("account"):
        cfg["account"] = st["account"]
    sess.call(lambda p: p.locator(spec["input"]).first.click())
    sess.call(lambda p: pacing.human_type(p, prompt, key), timeout=600)
    pacing.sleep(cfg_p.get("before_submit_s", [0.5, 1.5]))
    if spec.get("submit", "enter") == "enter":
        sess.call(lambda p: p.keyboard.press("Enter"))
    else:
        sess.call(lambda p: p.locator(spec["submit"]).first.click())
    final, last_text, err = _wait_finish(sess, spec, st, timeout_s)
    conv = sess.call(lambda p: p.url)
    if final is None:
        return Observation(
            "partial", answer_text=last_text, observed_config=cfg, error=err, conversation_url=conv
        )
    ev: list[dict] = [{"kind": "conversation", "url": conv}]
    text = final["text"]
    if note := restricted_notice(*(final.get("notices") or []), text):
        ev.append({"kind": "restricted_notice", "text": note})
        return Observation(
            "failed", answer_text=text, observed_config=cfg, error="account_restricted", evidence=ev
        )
    if is_refusal(text) and int(cfg_p.get("regenerate_on_refusal", 1)) > 0:
        first = text
        st2, err2 = _regenerate(sess, spec, key, timeout_s)
        recovered = st2 is not None and not is_refusal(st2["text"])
        cfg.update(refusal_regenerated=err2 != "regenerate_not_found", refusal_recovered=recovered)
        ev.append(
            {
                "kind": "refusal_regenerate",
                "first_text": first[:500],
                "error": err2,
                "recovered": recovered,
            }
        )
        if err2 == "captcha_required":
            return Observation(
                "partial", answer_text=first, observed_config=cfg, error=err2, evidence=ev
            )
        if st2 is not None:
            text = st2["text"]
    cits, complete, raw = _read_sources(sess, spec)
    if raw:
        ev.append({"kind": "sources_panel", "extractor": f"{ver}:panel", **raw})
    return Observation(
        "complete",
        answer_text=text,
        turn_finished=True,
        text_complete=True,
        citations=cits,
        citations_complete=complete,
        observed_config=cfg,
        conversation_url=conv,
        evidence=ev,
    )


def _read_sources(sess: BrowserSession, spec: dict) -> tuple[list[dict], bool | None, dict | None]:
    src = spec.get("sources") or {}
    has_open = bool(src.get("open") or src.get("open_text"))
    if not has_open and not src.get("container"):
        return [], None, None  # 未配置来源读取：无法确认，不计入引用率
    if has_open:
        sess.call(lambda p: p.evaluate(_MARK_JS))
        opened = False
        if src.get("open"):
            try:
                n = sess.call(lambda p: p.locator(src["open"]).count())
                if n:
                    sess.call(lambda p: p.locator(src["open"]).last.click(timeout=5000))
                    opened = True
            except Exception:  # noqa: BLE001
                opened = False
        if not opened and src.get("open_text"):
            opened = _click_text(sess, src["open_text"])
        if not opened:
            # 没有来源入口：配置声明“无入口＝本轮没有来源”时记为已检查且无引用
            if spec.get("no_sources_means_none"):
                return [], True, None
            return [], None, None
        time.sleep(2.5)
    data = sess.call(lambda p: p.evaluate(_SRC_JS, spec))
    total = None
    if src.get(
        "total_regex"
    ):  # 总数取入口/面板上的文字（如“搜索到 5 个网页”“参考 28 篇资料”），取最后一处
        found = re.findall(src["total_regex"], data["text"] or "")
        total = int(found[-1]) if found else None
    items, seen = [], set()

    def add(links: list[dict]) -> None:
        for a in links:
            host = urlparse(a["h"]).netloc
            if not host or a["h"] in seen:
                continue
            seen.add(a["h"])
            items.append(
                {
                    "rank": len(items) + 1,
                    "title": a["t"],
                    "domain": host,
                    "url": a["h"],
                    "kind": "displayed_citation",
                }
            )

    add(data["links"])
    scrolls = 0
    # 懒加载面板：总数已知且还没抓够 → 滚动面板继续累计（最多 15 屏；滚不动就停）
    while total is not None and len(items) < total and scrolls < int(src.get("max_scrolls", 15)):
        try:
            moved = bool(sess.call(lambda p: p.evaluate(_SCROLL_JS, spec)))
        except Exception:  # noqa: BLE001
            moved = False
        if not moved:
            break
        scrolls += 1
        time.sleep(1.0)
        add(sess.call(lambda p: p.evaluate(_SRC_JS, spec))["links"])
    raw = {
        "text": data["text"][-8000:],
        "hrefs": [it["url"] for it in items][:80],
        "header_total": total,
        "extracted_n": len(items),
        "scrolls": scrolls,
    }
    if not items:
        return [], (True if total == 0 else None), raw
    complete = (total == len(items)) if total is not None else None
    return items, complete, raw
