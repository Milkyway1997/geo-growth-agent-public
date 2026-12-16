"""自建测试 CMS（S4 验收用的真实远端）：独立进程、独立持久化（sqlite 文件），有草稿/发布/撤回、公开页面、
幂等键、按外部引用查询、平台 AI 声明字段，以及仅用于演练的故障注入（X-Fault 头）。
它是一个真实的、会保存内容的系统，不是 Mock；但它不是任何业务官网。"""

from __future__ import annotations

import html
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

DB = Path(
    os.environ.get("TESTCMS_DB", Path(__file__).resolve().parents[3] / "runtime" / "testcms.db")
)
_lock = threading.Lock()
app = FastAPI(title="Test CMS")


def _db() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute(
        """create table if not exists article(
        id text primary key, client_ref text, slug text unique, title text, body_html text, meta_description text,
        state text, version integer, ai_declared integer default 0, created_at real, updated_at real, history text default '[]')"""
    )
    c.execute("create table if not exists idem(key text primary key, article_id text)")
    return c


class ArticleIn(BaseModel):
    client_ref: str | None = None
    slug: str
    title: str
    body_html: str
    meta_description: str = ""


class ArticlePatch(BaseModel):
    title: str | None = None
    body_html: str | None = None
    meta_description: str | None = None


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["ai_declared"] = bool(d["ai_declared"])
    d.pop("history", None)
    return d


def _fault(request: Request, point: str) -> None:
    """演练用：X-Fault: drop_after_<point> 表示服务端已提交变更，但响应丢失（返回 502）。"""
    if request.headers.get("x-fault") == f"drop_after_{point}":
        raise HTTPException(502, "injected: response lost after commit")


@app.post("/api/articles")
def create(
    a: ArticleIn, request: Request, idempotency_key: str | None = Header(default=None)
) -> dict:
    with _lock, _db() as c:
        if idempotency_key:
            hit = c.execute(
                "select article_id from idem where key=?", (idempotency_key,)
            ).fetchone()
            if hit:
                return _row(c.execute("select * from article where id=?", (hit[0],)).fetchone())
        if c.execute("select 1 from article where slug=?", (a.slug,)).fetchone():
            raise HTTPException(409, "slug exists")
        aid, now = str(uuid.uuid4()), time.time()
        c.execute(
            "insert into article(id,client_ref,slug,title,body_html,meta_description,state,version,created_at,updated_at) "
            "values(?,?,?,?,?,?,?,?,?,?)",
            (
                aid,
                a.client_ref,
                a.slug,
                a.title,
                a.body_html,
                a.meta_description,
                "draft",
                1,
                now,
                now,
            ),
        )
        if idempotency_key:
            c.execute("insert into idem values(?,?)", (idempotency_key, aid))
        c.commit()
        _fault(request, "create")
        return _row(c.execute("select * from article where id=?", (aid,)).fetchone())


@app.get("/api/articles")
def find(client_ref: str | None = None, slug: str | None = None) -> list[dict]:
    with _lock, _db() as c:
        q, args = "select * from article where 1=1", []
        if client_ref:
            q, args = q + " and client_ref=?", [*args, client_ref]
        if slug:
            q, args = q + " and slug=?", [*args, slug]
        return [_row(r) for r in c.execute(q, args)]


@app.get("/api/articles/{aid}")
def get(aid: str) -> dict:
    with _lock, _db() as c:
        r = c.execute("select * from article where id=?", (aid,)).fetchone()
        if not r:
            raise HTTPException(404)
        return _row(r)


@app.patch("/api/articles/{aid}")
def update(aid: str, p: ArticlePatch, request: Request) -> dict:
    with _lock, _db() as c:
        r = c.execute("select * from article where id=?", (aid,)).fetchone()
        if not r:
            raise HTTPException(404)
        hist = json.loads(r["history"])
        hist.append(
            {
                "version": r["version"],
                "title": r["title"],
                "body_html": r["body_html"],
                "meta_description": r["meta_description"],
            }
        )
        new = {k: v for k, v in p.model_dump().items() if v is not None}
        sets = ", ".join(f"{k}=?" for k in new)
        c.execute(
            f"update article set {sets}, version=version+1, updated_at=?, history=? where id=?",
            [*new.values(), time.time(), json.dumps(hist, ensure_ascii=False), aid],
        )
        c.commit()
        _fault(request, "update")
        return _row(c.execute("select * from article where id=?", (aid,)).fetchone())


def _set_state(aid: str, state: str, request: Request) -> dict:
    with _lock, _db() as c:
        if not c.execute("select 1 from article where id=?", (aid,)).fetchone():
            raise HTTPException(404)
        c.execute("update article set state=?, updated_at=? where id=?", (state, time.time(), aid))
        c.commit()
        _fault(request, state)
        return _row(c.execute("select * from article where id=?", (aid,)).fetchone())


@app.post("/api/articles/{aid}/publish")
def publish(aid: str, request: Request) -> dict:
    return _set_state(aid, "published", request)


@app.post("/api/articles/{aid}/unpublish")
def unpublish(aid: str, request: Request) -> dict:
    return _set_state(aid, "unpublished", request)


class Declaration(BaseModel):
    ai_generated: bool = True


@app.put("/api/articles/{aid}/declaration")
def declare(aid: str, d: Declaration) -> dict:
    """平台的 AI 内容声明控件：设置后公开页面显示平台标识，GET 返回 ai_declared。"""
    with _lock, _db() as c:
        if not c.execute("select 1 from article where id=?", (aid,)).fetchone():
            raise HTTPException(404)
        c.execute("update article set ai_declared=? where id=?", (int(d.ai_generated), aid))
        c.commit()
        return _row(c.execute("select * from article where id=?", (aid,)).fetchone())


@app.get("/p/{slug}", response_class=HTMLResponse)
def page(slug: str) -> HTMLResponse:
    with _lock, _db() as c:
        r = c.execute("select * from article where slug=?", (slug,)).fetchone()
    if not r or r["state"] != "published":
        return HTMLResponse("<h1>404</h1>", status_code=404)
    badge = '<p class="ai-label">本内容由人工智能生成（平台标识）</p>' if r["ai_declared"] else ""
    return HTMLResponse(
        f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>{html.escape(r["title"])}</title>'
        f'<meta name="description" content="{html.escape(r["meta_description"] or "")}">'
        f'<link rel="canonical" href="/p/{html.escape(slug)}"></head><body><h1>{html.escape(r["title"])}</h1>{badge}'
        f"<article>{r['body_html']}</article></body></html>"
    )


@app.exception_handler(HTTPException)
async def _h(_: Request, e: HTTPException) -> JSONResponse:
    return JSONResponse({"detail": e.detail}, status_code=e.status_code)
