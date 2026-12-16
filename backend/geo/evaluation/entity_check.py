"""AI 推荐的商家是否真实存在：用官方搜索 API 查“名称 + 地区”，看名称有没有出现在搜索结果的标题或摘要里。

设计依据：
- 实测 AI 会编造录音棚。把编造的商家当成竞品去分析、写进给客户的月报，会误导选题，也有损可信度。

口径：
- found：结果的标题或摘要里有这个名称，附一条证据链接。
- not_found：有结果但都对不上，或者没有结果。只能说明“搜不到”，可能是编造的，也可能是很小、没上网的店，所以界面写“搜不到（可能是编造的）”，不写“编造”。
- 查询失败不落库，下次再查。不把失败当成“搜不到”。
- 只查还没有被别的证据核实过的名称（出现在该回答的来源里，或被 ≥2 个平台点名），每次最多 20 个，60 天内不重复查。
- 搜不到的商家**仍然计入**可见度份额：AI 确实把它推荐给了用户，这本身就是我们输掉的推荐位。
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.storage.models import EntityCheck, Subject

ENTITY_CHECK_VERSION = "entity-check-v1"
MAX_PER_RUN = 20
TTL = timedelta(days=60)
_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)


def _flat(t: str) -> str:
    return _PUNCT.sub("", (t or "").lower())


def name_in(name: str, key: str, text: str) -> bool:
    """名称（去标点）或规范化键（≥3 字）出现在文字里。"""
    t = _flat(text)
    full = _flat(re.sub(r"[（(][^）)]{0,30}[）)]", "", name))
    if len(full) >= 2 and full in t:
        return True
    return len(key) >= 3 and _flat(key) in t


def checks(s: Session, sub: Subject) -> dict[str, EntityCheck]:
    return {
        c.key: c for c in s.scalars(select(EntityCheck).where(EntityCheck.subject_id == sub.id))
    }


def verify(
    s: Session, sub: Subject, client: httpx.Client | None = None, max_n: int = MAX_PER_RUN
) -> dict:
    from geo.evaluation.competitors import share
    from geo.model_gateway.usage import BudgetExceeded
    from geo.retrieval.search import SearchError, available, search_api

    if why := available():
        return {"status": "skipped", "reason": why}
    have = checks(s, sub)
    now = datetime.now(UTC)
    todo = [
        c
        for c in share(s, sub)["competitors"]
        if not c["verified"] and (c["key"] not in have or now - have[c["key"]].checked_at > TTL)
    ][:max_n]
    out = {"status": "done", "checked": 0, "found": 0, "not_found": 0, "failed": 0}
    for c in todo:
        # 同类服务商查“名称 地区”；工具/平台类（若传入）只查名称
        q = (
            c["name"]
            if c.get("kind") not in (None, "service")
            else f"{c['name']} {sub.region or ''}".strip()
        )
        try:
            res = search_api(q, count=10, client=client, context=f"entity:{str(sub.id)[:8]}")
        except BudgetExceeded as e:
            out["stopped"] = str(e)
            break
        except SearchError as e:
            out["failed"] += 1
            if e.kind in ("auth", "balance"):
                out["stopped"] = str(e)
                break
            continue
        hit = next(
            (
                r
                for r in res
                if name_in(c["name"], c["key"], f"{r['title']} {r.get('snippet') or ''}")
            ),
            None,
        )
        row = have.get(c["key"]) or EntityCheck(
            subject_id=sub.id, key=c["key"], name=c["name"][:200]
        )
        row.query, row.checked_at = q[:200], now
        row.status = "found" if hit else "not_found"
        row.evidence = {"url": hit["url"], "title": hit["title"]} if hit else {"results": len(res)}
        s.add(row)
        s.flush()
        out["checked"] += 1
        out[row.status] += 1
    return out
