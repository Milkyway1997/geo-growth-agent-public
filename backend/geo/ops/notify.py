"""每日待办推送：把“需要人做的事”发到负责人自己的群机器人（企业微信 / 钉钉 / 飞书）。

为什么：模式 B 下闭环卡在人身上（登录、发布、补资料）。没人打开工作台，就没人知道该做什么。
做法：
- 每天到点（默认 9 点）发一次；没有要做的事不发；和上次发的内容完全相同时也不重复发。
- 只发标题和条数，外加工作台链接（GEO_PUBLIC_URL）。不发正文、账号凭据、手机号。
- Webhook 地址本身带密钥：只从环境变量 GEO_NOTIFY_WEBHOOK 读，不进日志、不进库、不在接口里回显。
- 发送失败记一条错误，不重试刷屏，第二天照常。

配置（根目录 .env）：
  GEO_NOTIFY_WEBHOOK=群机器人地址
  GEO_NOTIFY_SECRET=钉钉“加签”的密钥（可选；只用于钉钉）
  GEO_NOTIFY_HOUR=9
  GEO_PUBLIC_URL=工作台地址（可选）
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
import urllib.parse
from datetime import datetime

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.storage.models import ProductJob, Subject

log = logging.getLogger("geo.notify")
NOTIFY_VERSION = "notify-v1"
STATE_KEY = "state:notify_digest"
RESEND_UNCHANGED_DAYS = 3  # 待办没变化时，最多每 3 天提醒一次
LEVEL_NAME = {"blocker": "卡住闭环", "do": "该做", "info": "知道就行"}


def kind_of(url: str) -> str | None:
    h = (urllib.parse.urlparse(url).hostname or "").lower()
    if h.endswith("qyapi.weixin.qq.com"):
        return "wecom"
    if h.endswith("oapi.dingtalk.com"):
        return "dingtalk"
    if h.endswith(("open.feishu.cn", "open.larksuite.com")):
        return "feishu"
    return None


def config() -> dict:
    """当前配置（不含地址本身）。"""
    url = os.environ.get("GEO_NOTIFY_WEBHOOK") or ""
    return {
        "configured": bool(url),
        "kind": kind_of(url) if url else None,
        "hour": int(os.environ.get("GEO_NOTIFY_HOUR", "9")),
        "signed": bool(os.environ.get("GEO_NOTIFY_SECRET")),
    }


def digest(s: Session) -> dict:
    """所有对象的待办汇总（只取“卡住闭环”和“该做”）。"""
    from geo.ops.todo import platform_todos, subject_todos

    groups = []
    plat = [t for t in platform_todos() if t["level"] != "info"]
    if plat:
        groups.append({"subject": "平台与账号", "items": plat})
    for sub in s.scalars(select(Subject).order_by(Subject.created_at)):
        its = [t for t in subject_todos(s, sub) if t["level"] != "info"]
        if its:
            groups.append({"subject": sub.name, "items": its})
    keys = sorted(t["key"] for g in groups for t in g["items"])
    return {
        "groups": groups,
        "n": len(keys),
        "blockers": sum(t["level"] == "blocker" for g in groups for t in g["items"]),
        "hash": hashlib.sha256("|".join(keys).encode()).hexdigest()[:16],
    }


def render(d: dict, top: int = 5) -> str:
    lines = [f"**GEO 增长平台 · 需要人做的事 {d['n']} 项**（卡住闭环 {d['blockers']}）", ""]
    for g in d["groups"]:
        lines.append(f"**{g['subject']}**")
        for t in g["items"][:top]:
            lines.append(f"- [{LEVEL_NAME[t['level']]}·{t['who']}] {t['title']}")
        if len(g["items"]) > top:
            lines.append(f"- 另有 {len(g['items']) - top} 项")
        lines.append("")
    if pub := os.environ.get("GEO_PUBLIC_URL"):
        lines.append(f"打开工作台处理：{pub.rstrip('/')}/#overview")
    lines.append("（系统自动发送；起草、出包、复测由系统完成，这里只列必须由人做的事）")
    return "\n".join(lines)


def _payload(kind: str, text: str) -> dict:
    if kind == "wecom":
        return {"msgtype": "markdown", "markdown": {"content": text}}
    if kind == "dingtalk":
        return {"msgtype": "markdown", "markdown": {"title": "GEO 待办", "text": text}}
    plain = text.replace("**", "")
    return {"msg_type": "text", "content": {"text": plain}}


def _signed_url(url: str) -> str:
    """钉钉“加签”：timestamp + sign 追加到地址上（密钥只在内存里用）。"""
    secret = os.environ.get("GEO_NOTIFY_SECRET")
    if not secret:
        return url
    ts = str(int(time.time() * 1000))
    sig = hmac.new(secret.encode(), f"{ts}\n{secret}".encode(), hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(sig))
    return f"{url}{'&' if '?' in url else '?'}timestamp={ts}&sign={sign}"


def send(text: str, client: httpx.Client | None = None) -> dict:
    url = os.environ.get("GEO_NOTIFY_WEBHOOK") or ""
    kind = kind_of(url) if url else None
    if not url:
        return {"ok": False, "error": "未配置 GEO_NOTIFY_WEBHOOK"}
    if kind is None:
        return {"ok": False, "error": "Webhook 不是企业微信/钉钉/飞书的机器人地址"}
    c = client or httpx.Client(timeout=15)
    try:
        r = c.post(_signed_url(url) if kind == "dingtalk" else url, json=_payload(kind, text))
    except httpx.HTTPError as e:
        return {"ok": False, "kind": kind, "error": type(e).__name__}  # 不带地址
    finally:
        if client is None:
            c.close()
    try:
        body = r.json()
    except ValueError:
        body = {}
    code = body.get("errcode", body.get("code", body.get("StatusCode")))
    ok = r.status_code == 200 and code in (0, None)
    msg = body.get("errmsg") or body.get("msg") or body.get("StatusMessage") or ""
    return {
        "ok": ok,
        "kind": kind,
        "error": None if ok else f"{r.status_code} {code} {str(msg)[:120]}",
    }


def maybe_send(s: Session, now: datetime | None = None, client: httpx.Client | None = None) -> dict:
    """调度线程每轮调用：到点、今天还没检查过才算一次；有待办才发；和上次发的一样时每 3 天才重发一次。"""
    from datetime import UTC, date

    cfg = config()
    if not cfg["configured"]:
        return {"status": "skipped", "reason": "not_configured"}
    now = now or datetime.now().astimezone()
    if now.hour < cfg["hour"]:
        return {"status": "skipped", "reason": "not_yet"}
    st = s.get(ProductJob, STATE_KEY)
    last = dict(st.result or {}) if st is not None else {}
    today = now.date()
    if last.get("day") == today.isoformat():
        return {"status": "skipped", "reason": "checked_today"}
    try:
        d = digest(s)
    except Exception as e:
        s.rollback()
        log.exception("notify digest failed")
        d = {"n": -1, "error": f"{type(e).__name__}: {str(e)[:160]}"}
    sent_day = date.fromisoformat(last["sent_day"]) if last.get("sent_day") else None
    if d["n"] < 0:
        res = {"status": "failed", "error": d["error"]}
    elif d["n"] == 0:
        res = {"status": "skipped", "reason": "nothing_to_do"}
    elif (
        d["hash"] == last.get("hash")
        and sent_day is not None
        and (today - sent_day).days < RESEND_UNCHANGED_DAYS
    ):
        res = {"status": "skipped", "reason": "unchanged"}
    else:
        r = send(render(d), client=client)
        res = {"status": "sent" if r["ok"] else "failed", **r, "n": d["n"]}
        if r["ok"]:
            last.update(sent_day=today.isoformat(), hash=d["hash"])
        else:
            log.warning("notify failed: %s", r.get("error"))
    last.update(day=today.isoformat(), last=res)
    if st is None:
        st = ProductJob(key=STATE_KEY, status="done", result={})
        s.add(st)
    st.status = "done"
    st.error = res.get("error") if res["status"] == "failed" else None
    st.result = json.loads(json.dumps(last, default=str))
    st.updated_at = datetime.now(UTC)
    s.commit()
    return res


def last_state(s: Session) -> dict:
    st = s.get(ProductJob, STATE_KEY)
    return dict(st.result or {}) if st is not None else {}
