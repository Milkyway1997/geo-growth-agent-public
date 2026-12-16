"""检索轨道（track=retrieval）：用官方搜索 API 看“客户的问题”在候选来源里能不能搜到我们。

设计依据：
- AI 联网回答先检索、再从候选里挑来源。检索排序比改写技巧更重要（C-SEO Bench）。
- 发布后 7/14 天的回答层变化样本少、测不准；“发的内容有没有进入候选池”出信号更早，是**先行指标**。
- 同时给出“检索候选里常见的站点”，作为选渠道的第二个依据（第一个是 AI 回答实际展示的来源）。

接口：DeepSeek Search API `POST /v1/tools/search`（官方文档 api-docs.deepseek.com/zh-cn/guides/search）。
- 返回 title、url、snippet、site_name、date、authority（-1 到 4）、rerank_score（0 到 3）。
- 每千次成功请求 5 元；失败、空结果、超时不计费；每账号 100 QPS。
- 平台允许的程序化接入，与网页账号无关。

口径：
- 只回答“候选池里有没有、排第几”，不是“AI 引用了”，也不进 consumer/api_answer 指标。
- 失败的查询记 unknown，不算“没搜到”（分母 known_n 只含成功的）。
- 每个问题族每次只查一条（固定面板的那条），不重复采样。
- 不伪造定位：`localization` 要求填 IP，我们不填。地区已经写在问题里。
"""

from __future__ import annotations

import os
import time
import uuid
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlparse

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from geo.model_gateway import usage
from geo.observations.citations import hostname
from geo.publish.evidence import VerifiedPublication, content_key, norm_url, verified_publications
from geo.storage.models import (
    ModelUsage,
    PromptRevision,
    Publication,
    Query,
    QueryFamily,
    QuerySet,
    QuerySetItem,
    RetrievalCheck,
    Subject,
)

RETRIEVAL_VERSION = "retrieval-v3"
PROVIDER = "deepseek_search"
COUNT = 20  # 每次取前 20 条候选
DEFAULT_DAILY_CAP = 300  # 每日搜索次数上限（budget.yaml daily_search_calls 可调低）
WEEKLY_GAP = timedelta(days=6)
# Persist stable reason codes, never provider text. Later reads must reconstruct the batch stop.
_STOP_REASONS = {
    "budget": "检索已停止，请核对预算上限、用量账本和供应商回执",
    "auth": "检索已停止，请核对服务凭据和授权",
    "balance": "检索已停止，请核对供应商余额",
}
_ERRORS = {
    **_STOP_REASONS,
    "not_attempted": "本批已停止，该问题族未执行",
    "network": "检索服务连接失败",
    "rate_limit": "检索服务限流",
    "invalid_response": "检索返回格式异常",
    "http": "检索服务返回错误",
    "unknown": "检索未完成",
}


def _error_code(error: str | None) -> str:
    # Legacy entries include a diagnostic after the code. Do not echo it.
    code = (error or "").partition(":")[0]
    return code if code in _ERRORS else "unknown"


class SearchError(Exception):
    def __init__(self, kind: str, message: str, status: int | None = None):
        super().__init__(message)
        self.kind, self.status = kind, status


def _provider() -> tuple[str, str]:
    from geo.model_gateway.gateway import load_config

    p = load_config()["providers"]["deepseek"]
    key = os.environ.get(p["api_key_env"])
    if not key:
        raise SearchError("auth", f"未配置 {p['api_key_env']}")
    base = (os.environ.get(p["base_url_env"]) or p["base_url_default"]).rstrip("/")
    return base.removesuffix("/v1"), key


def available() -> str | None:
    """检索轨道能不能跑；不能时返回原因（只看 Key 有没有配置，不读取值）。"""
    try:
        _provider()
    except SearchError as e:
        return str(e)
    return None


def searches_today(s: Session) -> int:
    return int(
        s.scalar(
            select(func.count())
            .select_from(ModelUsage)
            .where(
                ModelUsage.purpose == "retrieval",
                ModelUsage.created_at >= usage.today_start(),
                ModelUsage.context.is_distinct_from(usage.INFLIGHT),
            )
        )
        or 0
    )


def _check_budget(s: Session, lim: dict | None = None, snap: dict | None = None) -> None:
    lim = usage.limits() if lim is None else lim
    cap = lim.get("daily_search_calls", DEFAULT_DAILY_CAP)
    if type(cap) is not int or cap < 0:
        raise usage.BudgetExceeded("每日搜索次数配置无效，暂停检索")
    if (searches_today(s) if snap is None else snap["search_calls"]) >= cap:
        raise usage.BudgetExceeded(f"今日搜索次数已达上限 {cap}；检索轨道暂停，明天继续")
    snap = snap or usage.budget_snapshot(s, lim)
    if reason := snap["block_reason"]:
        raise usage.BudgetExceeded(reason)
    # 有结果的检索单价已知，余额不足一笔就不发。十进制比较允许正好用尽。
    cost = Decimal(str(snap["cost_cny"])) + Decimal(str(usage.SEARCH_PRICE_CNY))
    if lim.get("daily_cny") is not None and cost > Decimal(str(lim["daily_cny"])):
        raise usage.BudgetExceeded("今日估算费用余额不足一次检索，检索轨道暂停")


def search_api(
    query: str,
    count: int = COUNT,
    client: httpx.Client | None = None,
    *,
    context: str | None = None,
) -> list[dict]:
    """调一次官方搜索 API，返回规范化的候选列表（带 rank）。"""
    base, key = _provider()
    body = {"query": query.strip()[:128], "count": count}
    with usage.billable(
        "retrieval", "deepseek", "search-api", rejected=SearchError, check=_check_budget
    ):
        results = _request(base, key, body, client)
        # 非空结果即产生费用。正文损坏或业务分类失败也不能漏记。
        _record_call(len(results), context)
    return _normalize(results)


def _request(base: str, key: str, body: dict, client: httpx.Client | None) -> list[dict]:
    c = client or httpx.Client(timeout=30)
    try:
        r = c.post(
            f"{base}/v1/tools/search",
            json=body,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
        raise SearchError("network", type(e).__name__) from None
    except httpx.HTTPError:
        raise usage.BudgetExceeded("检索请求结果未知，请先核对供应商账单") from None
    finally:
        if client is None:
            c.close()
    if r.status_code != 200:
        if r.status_code in (408, 504):
            raise usage.BudgetExceeded("检索请求超时，请先核对供应商账单")
        kind = {401: "auth", 402: "balance", 429: "rate_limit"}.get(r.status_code, "http")
        raise SearchError(kind, f"检索服务返回 HTTP {r.status_code}", r.status_code)
    try:
        results = r.json()["results"]
    except (KeyError, ValueError, TypeError):
        raise usage.BudgetExceeded("检索回执不完整，请先核对供应商账单") from None
    if not isinstance(results, list):
        raise usage.BudgetExceeded("检索回执不完整，请先核对供应商账单")
    return results


def _normalize(results: list[dict]) -> list[dict]:
    out = []
    for i, x in enumerate(results, start=1):
        if not isinstance(x, dict) or not hostname(x.get("url"), url=True):
            raise SearchError("invalid_response", "检索候选条目缺少有效 URL")
        if any(x.get(k) is not None and not isinstance(x[k], str) for k in ("title", "snippet")):
            raise SearchError("invalid_response", "检索候选条目的正文格式错误")
        out.append(
            {
                "rank": i,
                "url": x.get("url") or "",
                "title": (x.get("title") or "")[:200],
                "site_name": x.get("site_name"),
                "date": x.get("date"),
                "authority": x.get("authority"),
                "rerank_score": x.get("rerank_score"),
                "snippet": (x.get("snippet") or "")[:240],
            }
        )
    return out


def _record_call(n_results: int, context: str | None) -> None:
    """成功且有结果才计费（官方口径）；记在用量账本里，和模型调用一起看。"""
    if n_results <= 0:
        return
    usage.record(
        "retrieval",
        SimpleNamespace(
            provider="deepseek",
            model="search-api",
            usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0, total_tokens=0),
            latency_ms=0,
            used_fallback=False,
        ),
        context=context,
    )


def site_root(url: str) -> str:
    h = (urlparse(url if "//" in url else "//" + url).hostname or "").lower().removeprefix("www.")
    parts = h.split(".")
    if len(parts) >= 3 and parts[-2] in ("com", "net", "org", "gov", "edu") and parts[-1] == "cn":
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else h


def site_key(url: str) -> tuple[str, str | None]:
    """候选站点的归类键：认得出的渠道用渠道 key（公众号 mp.weixin.qq.com ≠ 腾讯新闻），否则用站点根域名。"""
    from geo.channels.registry import channel_of

    host = hostname(url)
    if not host:
        return "", None
    ch = channel_of(host)
    return (ch, ch) if ch else (site_root(url), None)


def own_index(s: Session, sub: Subject) -> dict:
    """我方可识别的链接：已发布到真实渠道的内容（按平台内容 ID）+ 官网域名。"""
    now = datetime.now(UTC)
    pubs = {
        content_key(p.url): str(p.id)
        for p in verified_publications(s, sub.id)
        if p.search_since and p.search_since <= now
    }
    site = norm_url(sub.website or "").split("/")[0]
    return {"pubs": pubs, "site": site}


def _verified_hits(
    raw: object, at: datetime, by_id: dict[str, VerifiedPublication], site: str = ""
) -> list[dict]:
    """Validate stored ownership against the current subject, receipt, URL and search time."""
    if not isinstance(raw, list):
        return []
    hits = []
    for hit in raw:
        if not isinstance(hit, dict) or type(hit.get("rank")) is not int or hit["rank"] <= 0:
            continue
        url = hit.get("url")
        if not hostname(url, url=True):
            continue
        if hit.get("kind") == "website" and site and norm_url(url).split("/")[0] == site:
            hits.append(
                {"rank": hit["rank"], "url": url, "kind": "website", "publication_id": None}
            )
        elif hit.get("kind") == "publication":
            pub = by_id.get(str(hit.get("publication_id")))
            if (
                pub
                and pub.search_since
                and at >= pub.search_since
                and content_key(url) == content_key(pub.url)
            ):
                hits.append(
                    {
                        "rank": hit["rank"],
                        "url": url,
                        "kind": "publication",
                        "publication_id": str(pub.id),
                    }
                )
    return hits


def classify(results: list[dict], idx: dict) -> list[dict]:
    out = []
    for r in results:
        if not hostname(r.get("url"), url=True):
            continue
        k = content_key(r["url"])
        if k in idx["pubs"]:
            out.append(
                {
                    "rank": r["rank"],
                    "url": r["url"],
                    "kind": "publication",
                    "publication_id": idx["pubs"][k],
                }
            )
        elif idx["site"] and norm_url(r["url"]).split("/")[0] in (
            idx["site"],
            "www." + idx["site"],
        ):
            out.append(
                {"rank": r["rank"], "url": r["url"], "kind": "website", "publication_id": None}
            )
    return out


def panel_queries(s: Session, sub: Subject) -> list[tuple[uuid.UUID, uuid.UUID, str]]:
    """最新问题集的固定面板：每个问题族一条 (family_id, prompt_revision_id, 问题)。"""
    qs = s.scalar(
        select(QuerySet)
        .where(QuerySet.subject_id == sub.id)
        .order_by(QuerySet.version.desc())
        .limit(1)
    )
    if qs is None:
        return []
    rows = s.execute(
        select(Query.family_id, PromptRevision.id, PromptRevision.prompt)
        .select_from(QuerySetItem)
        .join(PromptRevision, PromptRevision.id == QuerySetItem.prompt_revision_id)
        .join(Query, Query.id == PromptRevision.query_id)
        .join(QueryFamily, QueryFamily.id == Query.family_id)
        .where(
            QuerySetItem.query_set_id == qs.id,
            QuerySetItem.panel == "fixed",
            Query.subject_id == sub.id,
            QueryFamily.subject_id == sub.id,
        )
        .order_by(QuerySetItem.position)
    ).all()
    seen, out = set(), []
    for fam, rev, prompt in rows:
        if fam in seen:
            continue
        seen.add(fam)
        out.append((fam, rev, prompt))
    return out


def check_subject(
    s: Session, sub: Subject, client: httpx.Client | None = None, limit: int | None = None
) -> dict:
    """对固定面板每个问题族查一次，落库；返回本批汇总。Key 没配、预算到了都会如实返回原因。"""
    from geo.model_gateway.usage import BudgetExceeded

    if why := available():
        return {"status": "skipped", "reason": why}
    if limit is not None and (type(limit) is not int or limit <= 0):
        return {"status": "skipped", "reason": "检索数量必须为正整数"}
    qs = panel_queries(s, sub)[:limit]
    if not qs:
        return {"status": "skipped", "reason": "还没有问题集"}
    now = datetime.now(UTC)
    batch = f"{now:%G-W%V}:{uuid.uuid4().hex[:8]}"
    idx = own_index(s, sub)
    stopped = None
    context = f"retrieval:{str(sub.id)[:8]}"
    checks = []
    for fam, rev, prompt in qs:
        row = RetrievalCheck(
            subject_id=sub.id,
            batch=batch,
            provider=PROVIDER,
            family_id=fam,
            prompt_revision_id=rev,
            query=prompt,
            created_at=datetime.now(UTC),
        )
        checks.append(row)
        if stopped:
            row.status, row.error = "failed", "not_attempted"
            continue
        try:
            try:
                res = search_api(prompt, client=client, context=context)
            except SearchError as e:
                if e.kind != "rate_limit":
                    raise
                time.sleep(float(os.environ.get("GEO_RETRIEVAL_BACKOFF", "5")))  # 按返回退避一次
                res = search_api(prompt, client=client, context=context)
            row.status, row.results, row.own = "done", res, classify(res, idx)
        except BudgetExceeded:
            row.status, row.error = "failed", "budget"
            stopped = _STOP_REASONS[row.error]
        except SearchError as e:
            row.status, row.error = "failed", e.kind if e.kind in _ERRORS else "unknown"
            stopped = _STOP_REASONS.get(row.error)
    # Network I/O can outlive the subject. Lock only for the final, atomic panel write.
    owner = s.scalar(
        select(Subject.id).where(Subject.id == sub.id).with_for_update(read=True, key_share=True)
    )
    if not owner:
        return {
            "status": "skipped",
            "reason": "对象已经删除，未保存检索结果",
            **({"stopped": stopped} if stopped else {}),
        }
    s.add_all(checks)
    s.flush()
    return summary(s, sub, batch)


def latest_batch(s: Session, sub: Subject) -> str | None:
    return s.scalar(
        select(RetrievalCheck.batch)
        .where(RetrievalCheck.subject_id == sub.id, RetrievalCheck.provider == PROVIDER)
        .order_by(RetrievalCheck.created_at.desc(), RetrievalCheck.batch.desc())
        .limit(1)
    )


def summary(s: Session, sub: Subject, batch: str | None = None) -> dict:
    batch = batch or latest_batch(s, sub)
    base = {"version": RETRIEVAL_VERSION, "provider": PROVIDER, "track": "retrieval"}
    if not batch:
        return {**base, "status": "none", "reason": available()}
    rows = s.scalars(
        select(RetrievalCheck)
        .where(
            RetrievalCheck.subject_id == sub.id,
            RetrievalCheck.provider == PROVIDER,
            RetrievalCheck.batch == batch,
        )
        .order_by(RetrievalCheck.created_at, RetrievalCheck.id)
    ).all()
    if not rows:
        return {**base, "status": "none", "reason": "未找到本对象的该批检索记录"}
    errors = {r.id: _error_code(r.error) for r in rows if r.status != "done"}
    stopped = next((_STOP_REASONS[code] for code in errors.values() if code in _STOP_REASONS), None)
    labels = dict(
        s.execute(
            select(QueryFamily.id, QueryFamily.label).where(
                QueryFamily.subject_id == sub.id,
                QueryFamily.id.in_([r.family_id for r in rows if r.family_id]),
            )
        ).all()
    )
    done = [r for r in rows if r.status == "done"]
    verified, site = {}, ""
    if any(r.own for r in done):
        verified = {str(p.id): p for p in verified_publications(s, sub.id)}
        site = norm_url(sub.website or "").split("/")[0]
    owned = {
        r.id: _verified_hits(r.own, r.created_at, verified, site) if r.status == "done" else []
        for r in rows
    }
    pos = [r for r in done if owned[r.id]]
    sites: dict[str, dict] = defaultdict(
        lambda: {"families": 0, "ranks": [], "authority": [], "channel": None}
    )
    pubs: dict[str, dict] = {}
    for r in done:
        seen = set()
        for x in r.results:
            root, ch = site_key(x["url"])
            if not root:
                continue
            sites[root]["channel"] = ch
            sites[root]["ranks"].append(x["rank"])
            if isinstance(x.get("authority"), int) and x["authority"] >= 0:
                sites[root]["authority"].append(x["authority"])
            if root not in seen:
                seen.add(root)
                sites[root]["families"] += 1
        seen_pubs = set()
        for o in owned[r.id]:
            if o["kind"] == "publication":
                pid = str(o["publication_id"])
                p = pubs.setdefault(pid, {"families": 0, "best_rank": None})
                if pid not in seen_pubs:
                    p["families"] += 1
                    seen_pubs.add(pid)
                p["best_rank"] = min(o["rank"], p["best_rank"] or o["rank"])
    top_sites = sorted(
        (
            {
                "site": k,
                "channel": v["channel"],  # 渠道 key（认得出时）：可直接对照发布计划
                "families": v["families"],
                "share": round(v["families"] / len(done), 3) if done else None,
                "avg_rank": round(sum(v["ranks"]) / len(v["ranks"]), 1),
                "authority": round(sum(v["authority"]) / len(v["authority"]), 1)
                if v["authority"]
                else None,
            }
            for k, v in sites.items()
        ),
        key=lambda x: (-x["families"], x["avg_rank"]),
    )[:15]
    return {
        **base,
        "status": "partial" if errors else "done",
        **({"reason": stopped or "有问题族检索失败，结果记为未知"} if errors else {}),
        **({"stopped": stopped} if stopped else {}),
        "batch": batch,
        "checked_at": rows[-1].created_at.isoformat(),
        # 分母口径与其他指标一致：失败的查询是 unknown，不算“没搜到”
        "families": {
            "eligible_n": len(rows),
            "known_n": len(done),
            "unknown_n": len(rows) - len(done),
            "positive_n": len(pos),
        },
        "own_rate": round(len(pos) / len(done), 3) if done else None,
        "by_family": [
            {
                "family": labels.get(r.family_id) or "",
                "query": r.query,
                "status": r.status,
                "error": _ERRORS[errors[r.id]] if r.id in errors else None,
                "best_own_rank": min((o["rank"] for o in owned[r.id]), default=None),
                "own": owned[r.id],
                "top": [
                    {k: x.get(k) for k in ("rank", "title", "url", "site_name")}
                    for x in r.results[:5]
                ],
            }
            for r in rows
        ],
        "publications": pubs,
        "top_sites": top_sites,
        "kinds": dict(Counter(o["kind"] for r in done for o in owned[r.id])),
        "note": "检索轨道是先行指标：只说明我方链接有没有进入搜索候选、排第几，不等于被 AI 引用；"
        "失败及停止后未执行的查询均记为未知。每个问题族每次只查一条。",
    }


def publication_presences(
    s: Session,
    subject_id: uuid.UUID,
    live: list[VerifiedPublication],
    *,
    end: datetime | None = None,
) -> dict[uuid.UUID, dict]:
    """One latest batch for this subject and provider. Never fall back past a failed batch."""
    by_id = {str(pub.id): pub for pub in live if pub.subject_id == subject_id}
    if not by_id:
        return {}
    filters = [RetrievalCheck.subject_id == subject_id, RetrievalCheck.provider == PROVIDER]
    if end is not None:
        filters.append(RetrievalCheck.created_at < end)
    latest = (
        select(RetrievalCheck.batch)
        .where(*filters)
        .order_by(RetrievalCheck.created_at.desc(), RetrievalCheck.batch.desc())
        .limit(1)
        .correlate(None)
        .scalar_subquery()
    )
    query = (
        select(RetrievalCheck.created_at, RetrievalCheck.own)
        .where(*filters, RetrievalCheck.batch == latest, RetrievalCheck.status == "done")
        .order_by(RetrievalCheck.created_at)
    )
    checked = []
    ranks = defaultdict(list)
    for at, raw in s.execute(query):
        checked.append(at)
        best = {}
        for hit in _verified_hits(raw, at, by_id):
            pid = str(hit["publication_id"])
            best[pid] = min(best.get(pid, hit["rank"]), hit["rank"])
        for pid, rank in best.items():
            ranks[pid].append(rank)
    out = {}
    for pid, pub in by_id.items():
        if not pub.search_since:
            continue
        count = len(checked) - bisect_left(checked, pub.search_since)
        if count:
            out[pub.id] = {
                "checked_at": checked[-1].isoformat(),
                "families_checked": count,
                "families_in_candidates": len(ranks[pid]),
                "best_rank": min(ranks[pid], default=None),
            }
    return out


def publication_presence(s: Session, subject_id, pub: Publication) -> dict | None:
    """No result means no verified URL or no successful check since registration."""
    live = verified_publications(s, subject_id, [pub.id])
    return publication_presences(s, subject_id, live).get(pub.id)


def weekly(s: Session, sub: Subject, client: httpx.Client | None = None) -> dict:
    """周复盘调用：Key 已配置且距上次检查满 6 天才跑。"""
    if os.environ.get("GEO_RETRIEVAL_WEEKLY") != "1":
        return {"status": "skipped", "reason": "GEO_RETRIEVAL_WEEKLY=0"}
    last = s.scalar(
        select(func.max(RetrievalCheck.created_at)).where(
            RetrievalCheck.subject_id == sub.id,
            RetrievalCheck.provider == PROVIDER,
        )
    )
    if last is not None and datetime.now(UTC) - last < WEEKLY_GAP:
        return {"status": "skipped", "reason": f"上次检查在 {last:%m-%d}，每周一次"}
    out = check_subject(s, sub, client=client)
    return {
        k: out.get(k)
        for k in ("status", "reason", "batch", "families", "own_rate", "stopped")
        if k in out
    }
