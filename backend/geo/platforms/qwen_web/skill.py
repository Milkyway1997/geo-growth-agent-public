"""千问网页版（www.qianwen.com）消费端采样技能 observe_answer（7.2 标准动作）。

进入入口 → 核对账号 → 新建对话 → 读取可见模式 → 发送问题原文 → 等本次对话结束 → 提取正文与来源 → 返回完整性标志。
结束信号（2026-12-09 实测）：输入框按钮 aria-label 由“停止回答”变为“发送消息”，回答容器带 qk-markdown-complete。
文字停止变化不是结束信号（首字延迟可达十余秒）。页面选择器会变，改版时只改本文件并更新 ADAPTER_VERSION。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from geo.evaluation.refusal import is_refusal
from geo.platforms import pacing
from geo.platforms.qwen_web.parse import merge_sources, parse_sources
from geo.runners.browser import BrowserSession

ADAPTER_VERSION = (
    "qwen_web-0.3"  # 0.3：页面稳定后再发、分段输入、拒答后点一次“重新生成”；0.2：抽屉解析/滚动补读
)
# 拒答后的“重新生成”按钮（2026-12-11 负责人经验，选择器为推测，Mac 实测后修正；找不到就记 regenerate_not_found）
REGENERATE_SEL = '[aria-label*="重新生成"], [aria-label*="重新回答"], [class*="regenerate"], [class*="refresh-answer"]'
REGENERATE_TEXT = ["重新生成", "重新回答"]
URL = "https://www.qianwen.com"

_STATE_JS = """() => {
  const stop = !!document.querySelector('button[aria-label="停止回答"]');
  const send = !!document.querySelector('button[aria-label="发送消息"]');
  const ans = [...document.querySelectorAll('.qk-markdown')];
  const last = ans[ans.length - 1];
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const notices = [...document.querySelectorAll('[role=dialog],[role=alert],[role=status],[class*=toast],[class*=Toast],' +
      '[class*=modal],[class*=Modal],[class*=notification],[class*=banner],[class*=warning]')]
    .filter(vis).map(e => (e.innerText || '').trim()).filter(t => t && t.length <= 300).slice(0, 20);
  [...document.querySelectorAll('textarea,[contenteditable=true]')].forEach(e => {
    const ph = e.getAttribute('placeholder') || e.getAttribute('data-placeholder'); if (ph) notices.push(ph); });
  return {notices, generating: stop, sendable: send, answers: ans.length,
          complete: !!last && last.classList.contains('qk-markdown-complete'),
          text: last ? last.innerText : '',
          mode: (document.querySelector('header, [class*=header]') || document.body).innerText.match(/Qwen-[^\\n]+/)?.[0] || null,
          account: [...document.querySelectorAll('button')].map(b => b.innerText.trim()).find(t => /^Qwen\\d+/.test(t)) || null,
          loggedOut: [...document.querySelectorAll('button')].some(b => b.innerText.trim() === '登录'),
          captcha: (() => {
            const allText = (document.body.innerText || '') + ' ' +
              [...document.querySelectorAll('*')].filter(e => e.children.length === 0)
                .map(e => e.textContent || '').join(' ');
            const sel = ['iframe[src*="captcha"]', '[class*="captcha"]', '[id*="captcha"]',
              '[class*="slider-verify"]', '[class*="geetest"]', '[class*="nc_wrapper"]',
              '[class*="nc-container"]', '[class*="verify-wrap"]'];
            return /拖动下方滑块|请完成验证|安全验证|滑动验证/.test(allText) ||
                   sel.some(x => { try { return !!document.querySelector(x); } catch (e) { return false; } });
          })()}; }"""


@dataclass
class Observation:
    acquisition_status: str  # complete | partial | failed
    answer_text: str = ""
    turn_finished: bool = False
    text_complete: bool = False
    citations_complete: bool | None = None  # None=未检查
    citations: list[dict] = field(default_factory=list)
    observed_config: dict = field(default_factory=dict)
    error: str | None = None
    conversation_url: str | None = None
    evidence: list[dict] = field(default_factory=list)  # 原始证据引用（抽屉原文、链接、对话地址）


NEW_CHAT_TEXT = ["新对话", "新建对话", "开启新对话"]


def _open_new_chat(sess: BrowserSession) -> str:
    """已在千问页面时优先点“新对话”（Mac 反馈：反复关/重开网址也会触发风控）；否则打开首页并等稳定。"""
    cfg = pacing.config("qwen_web")
    here = ""
    if callable(getattr(sess, "current_url", None)):  # 测试替身没有该方法时按重开页面处理
        try:
            here = sess.current_url()
        except Exception:  # noqa: BLE001
            here = ""
    if "qianwen.com" in here:
        from geo.platforms.generic_web.skill import _click_text

        if _click_text(sess, NEW_CHAT_TEXT):
            pacing.sleep(cfg.get("new_chat_settle_s", [4, 10]))
            try:  # 核对确实是空白新对话（点到历史会话里名为“新对话”的条目就不算）
                if sess.call(lambda p: p.evaluate(_STATE_JS))["answers"] == 0:
                    return "new_chat_click"
            except Exception:  # noqa: BLE001,S110 读不到状态就按重开页面处理
                pass
    sess.goto(URL)
    pacing.sleep(cfg["page_settle_s"])  # 打开页面后先等稳定，不立刻发送
    return "page_open"


def observe_answer(sess: BrowserSession, prompt: str, timeout_s: int = 240) -> Observation:
    _open_new_chat(sess)
    st = sess.call(lambda p: p.evaluate(_STATE_JS))
    from geo.platforms.account_guard import restricted_notice

    if note := restricted_notice(*(st.get("notices") or [])):
        # 封禁/禁言/违规提示：不发送，账号保护停用（由采样流程置 hold）
        return Observation(
            "failed",
            error="account_restricted",
            evidence=[{"kind": "restricted_notice", "text": note}],
        )
    if st["loggedOut"]:
        return Observation("failed", error="login_required")
    if st.get("captcha"):
        return Observation("failed", error="captcha_required")  # 必须真人拖滑块，不绕过
    cfg = {
        "account": st["account"],
        "mode": st["mode"],
        "adapter": ADAPTER_VERSION,
        "new_conversation": True,
    }
    # 进入入口即为新对话页；发送问题原文
    sess.call(lambda p: p.locator("textarea, [contenteditable=true]").first.click())
    sess.call(lambda p: pacing.human_type(p, prompt, "qwen_web"), timeout=600)
    pacing.sleep(pacing.config("qwen_web").get("before_submit_s", [0.5, 1.5]))
    sess.call(lambda p: p.keyboard.press("Enter"))
    final, err = _wait_turn(sess, timeout_s)
    if err == "captcha_required":
        return Observation(
            "partial",
            answer_text=(final or {}).get("text", ""),
            observed_config=cfg,
            error="captcha_required",  # 回答过程中出现安全验证：转人工，不重试
        )
    url = sess.call(lambda p: p.url)
    if final is None:
        partial = sess.call(lambda p: p.evaluate(_STATE_JS))
        return Observation(
            "partial",
            answer_text=partial["text"],
            turn_finished=False,
            text_complete=False,
            observed_config=cfg,
            error="timeout_before_turn_finished",
            conversation_url=url,
        )
    evidence = [{"kind": "conversation", "url": url}]
    text = final["text"]
    if is_refusal(text) and int(pacing.config("qwen_web").get("regenerate_on_refusal", 1)) > 0:
        # 负责人经验：拒答时点回答下方“重新生成”有可能恢复。最多一次，不重发问题、不狂点
        st2, err2 = _regenerate(sess, text, timeout_s)
        recovered = st2 is not None and not is_refusal(st2["text"])
        cfg.update(refusal_regenerated=err2 != "regenerate_not_found", refusal_recovered=recovered)
        evidence.append(
            {
                "kind": "refusal_regenerate",
                "first_text": text[:500],
                "error": err2,
                "recovered": recovered,
            }
        )
        if err2 == "captcha_required":
            return Observation(
                "partial", answer_text=text, observed_config=cfg, error=err2, evidence=evidence
            )
        if st2 is not None:
            text = st2["text"]
    cits, complete, raw = _read_citations(sess)
    if raw:
        evidence.append({"kind": "sources_drawer", "extractor": f"{ADAPTER_VERSION}:drawer", **raw})
    return Observation(
        "complete",
        answer_text=text,
        turn_finished=True,
        text_complete=True,
        citations=cits,
        citations_complete=complete,
        observed_config=cfg,
        conversation_url=url,
        evidence=evidence,
    )


def _wait_turn(
    sess: BrowserSession, timeout_s: int, changed_from: str | None = None
) -> tuple[dict | None, str | None]:
    """等本轮回答结束（停止按钮消失 + 回答带 complete 标记）。changed_from：重新生成时旧文字变化前不算结束。"""
    t0, seen_generating = time.time(), False
    while time.time() - t0 < timeout_s:
        time.sleep(2)
        st = sess.call(lambda p: p.evaluate(_STATE_JS))
        if st.get("captcha"):
            return st, "captcha_required"
        seen_generating = seen_generating or st["generating"]
        if changed_from is not None:
            if st["text"] == changed_from and not st["generating"]:
                continue
            changed_from = None
            continue
        if (
            st["complete"]
            and not st["generating"]
            and st["text"].strip()
            and (seen_generating or st["answers"])
        ):
            return st, None
    return None, "timeout_before_turn_finished"


def _regenerate(
    sess: BrowserSession, old_text: str, timeout_s: int
) -> tuple[dict | None, str | None]:
    def click(p):
        loc = p.locator(REGENERATE_SEL)
        if loc.count():
            loc.last.click(timeout=5000)
            return True
        for t in REGENERATE_TEXT:
            loc = p.get_by_text(t, exact=True)
            if loc.count():
                loc.last.click(timeout=5000)
                return True
        return False

    try:
        ok = bool(sess.call(click))
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        return None, "regenerate_not_found"
    st, err = _wait_turn(sess, timeout_s, changed_from=old_text)
    return st, err


_DRAWER_JS = """() => { const h=[...document.querySelectorAll('*')].find(e=>e.children.length<3 && /^参考来源/.test((e.innerText||'').trim()) && e.innerText.length<20);
  let n=h; for(let i=0;i<6&&n;i++){ n=n.parentElement; if(n && n.innerText.length>200) break;} return n? n.innerText : ''; }"""


_HREF_JS = """() => { const h=[...document.querySelectorAll('*')].find(e=>e.children.length<3 && /^参考来源/.test((e.innerText||'').trim()) && e.innerText.length<20);
  let n=h; for(let i=0;i<6&&n;i++){ n=n.parentElement; if(n && n.innerText.length>200) break;}
  return n? [...n.querySelectorAll('a[href^=http]')].map(a=>a.href) : []; }"""


_SCROLL_JS = """() => { const h=[...document.querySelectorAll('*')].find(e=>e.children.length<3 && /^参考来源/.test((e.innerText||'').trim()) && e.innerText.length<20);
  let n=h; while(n){ const st=getComputedStyle(n);
    if(n.scrollHeight>n.clientHeight+10 && /(auto|scroll)/.test(st.overflowY)){ const b=n.scrollTop; n.scrollTop=b+n.clientHeight*0.9; return n.scrollTop>b; }
    n=n.parentElement; }
  return false; }"""
SCROLL_ROUNDS = 8


def _read_citations(sess: BrowserSession) -> tuple[list[dict], bool | None, dict | None]:
    """点开本轮回答下的来源入口读抽屉。无来源入口：已检查且未显示引用 → ([], True)。
    提取条数与表头总数不一致 → citations_complete=False（不进入引用率分母）。
    返回的第三项是原始证据（抽屉原文与链接），供留存；链接数与条目数一致时才把 URL 对应到条目，不猜测。"""
    n = sess.call(lambda p: p.locator("[class*=reference-wrap]").count())
    if n == 0:
        return [], True, None
    try:
        sess.call(lambda p: p.locator("[class*=reference-wrap]").last.click(timeout=5000))
        time.sleep(2)
        text = sess.call(lambda p: p.evaluate(_DRAWER_JS))
        hrefs = sess.call(lambda p: p.evaluate(_HREF_JS)) or []
    except Exception as e:  # noqa: BLE001
        return [], None if "Timeout" in str(e) else False, None
    items, total = parse_sources(text)
    chunks, scrolls = [text], 0
    # 条目多时抽屉只渲染可见部分：滚动后再读，按序号合并（不足总数仍标不完整）
    while total is not None and len(items) < total and scrolls < SCROLL_ROUNDS:
        try:
            moved = sess.call(lambda p: p.evaluate(_SCROLL_JS))
        except Exception:  # noqa: BLE001
            break
        if not moved:
            break
        scrolls += 1
        time.sleep(0.8)
        chunks.append(sess.call(lambda p: p.evaluate(_DRAWER_JS)) or "")
        items, total = merge_sources(chunks)
    if scrolls:
        hrefs = []  # 多次读取后链接与条目的对应关系不可靠：不映射 URL
    if hrefs and len(hrefs) == len(items):
        for it, h in zip(items, hrefs, strict=True):
            it["url"] = h
    raw = {
        "text": "\n".join(chunks)[:20000],
        "scrolls": scrolls,
        "header_total": total,
        "extracted_n": len(items),
        "hrefs": hrefs[:60],
        "url_mapped": bool(hrefs) and len(hrefs) == len(items),
    }
    return items, (total is not None and total == len(items)), raw
