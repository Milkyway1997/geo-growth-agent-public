"""全局用量账本。额度检查与面板共享日汇总；缺失的回执不能按免费调用处理。"""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import yaml
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

PATH = Path(
    os.environ.get("GEO_BUDGET", Path(__file__).resolve().parents[3] / "config" / "budget.yaml")
)
UNKNOWN = "usage_unknown"
INFLIGHT = "usage_inflight"
SEARCH_PRICE_CNY = 0.005  # 检索轨道（DeepSeek Search API）5 元/千次，只计成功且有结果的调用


class BudgetExceeded(Exception):
    pass


class MissingUsage(BudgetExceeded):
    """已记下用量未知的回执。当日后续计费调用应停止。"""


@dataclass
class _Claim:
    key: UUID
    settled: bool = False


# 只在当前同步调用内关联回执。真正的互斥依据是 PostgreSQL 中已提交的占位。
_claim: ContextVar[_Claim | None] = ContextVar("usage_claim", default=None)


def limits() -> dict:
    return yaml.safe_load(PATH.read_text(encoding="utf-8")) or {}


def today_start() -> datetime:
    # Resolve the offset at local midnight. A fixed offset captured now
    # can be an hour off on daylight saving transition days.
    return datetime.now().replace(hour=0, minute=0, second=0, microsecond=0, fold=0).astimezone()


def _totals(s) -> dict:
    from geo.storage.models import ModelUsage

    pending = ModelUsage.context == INFLIGHT
    recorded = ModelUsage.context.is_distinct_from(INFLIGHT)
    tokens, calls, searches, unknown, held = s.execute(
        select(
            func.coalesce(func.sum(ModelUsage.total_tokens).filter(recorded), 0),
            func.count(ModelUsage.id).filter(recorded),
            func.count(ModelUsage.id).filter(recorded, ModelUsage.purpose == "retrieval"),
            func.count(ModelUsage.id).filter(ModelUsage.context == UNKNOWN),
            func.count(ModelUsage.id).filter(pending),
        ).where(or_(ModelUsage.created_at >= today_start(), pending))
    ).one()
    return {
        "tokens": int(tokens),
        "calls": calls,
        "search_calls": searches,
        "unknown_calls": unknown,
        "pending_calls": held,
    }


def used_today(s) -> dict:
    totals = _totals(s)
    return {"tokens": totals["tokens"], "calls": totals["calls"]}


def budget_snapshot(s, lim: dict) -> dict:
    """一次聚合，避免并发记账时用不同快照判断两个上限。0 是明确停用。"""
    totals = _totals(s)
    tokens = totals["tokens"]
    cap, cny = lim.get("daily_tokens"), lim.get("daily_cny")
    price = lim.get("price_per_million_tokens_cny")
    valid = all(
        v is None or (type(v) in (int, float) and math.isfinite(v) and v >= 0)
        for v in (cap, cny, price)
    )
    cost = totals["search_calls"] * Decimal(str(SEARCH_PRICE_CNY))
    if valid and price:
        cost += tokens * Decimal(str(price)) / 1_000_000
    reason = None
    if not valid or (cap is None and (cny is None or not price)):
        reason = "预算配置无效或缺少有效上限，暂停计费调用"
    elif totals["pending_calls"]:
        reason = "已有计费请求在途，请稍后再试。若任务已中断，请先核对供应商账单"
    elif totals["unknown_calls"]:
        reason = "今日存在缺失或异常的模型用量，请先核对账本，暂停计费调用"
    elif cap is not None and tokens >= cap:
        reason = f"今日 token 已达全局上限 {tokens}/{cap}；暂停新的计费调用，非计费工作继续"
    elif cny is not None and cost >= Decimal(str(cny)):
        reason = f"今日估算费用已达上限 {cost:.2f}/{cny} 元；暂停新的计费调用，非计费工作继续"
    return {**totals, "cost_cny": float(cost), "block_reason": reason}


def cost_today(s) -> float:
    return budget_snapshot(s, limits())["cost_cny"]


def check_budget() -> None:
    """只读检查。真正发起计费请求必须通过 billable。"""
    from geo.storage.db import session_scope

    try:
        with session_scope() as s:
            reason = budget_snapshot(s, limits())["block_reason"]
    except Exception:  # noqa: BLE001
        raise BudgetExceeded("用量账本或预算配置不可用，暂停计费调用") from None
    if reason:
        raise BudgetExceeded(reason)


@contextmanager
def billable(
    purpose: str,
    provider: str,
    model: str,
    *,
    rejected: type[Exception],
    used_fallback: bool = False,
    check: Callable[[Session, dict, dict], None] | None = None,
) -> Iterator[None]:
    """同一账本一次只放行一笔。检查和占位在短事务内完成，HTTP 期间不占用账本连接。

    正常回执由 record 原位冲销。只对明确的供应商拒绝或空结果释放未用占位。
    不确定是否已执行、进程中断或写入失败时保留，核账前不按超时自动放行。
    """
    from geo.storage.db import session_scope
    from geo.storage.models import ModelUsage

    key = uuid4()
    try:
        with session_scope() as s:
            # 独立双整数命名空间，避免与业务单整数 advisory lock 冲突。
            if not s.scalar(select(func.pg_try_advisory_xact_lock(0x47454F, 1))):
                raise BudgetExceeded("其他请求正在校验额度，请稍后再试")
            lim = limits()
            snap = budget_snapshot(s, lim)
            if check:
                check(s, lim, snap)
            if reason := snap["block_reason"]:
                raise BudgetExceeded(reason)
            s.add(
                ModelUsage(
                    id=key,
                    purpose=purpose,
                    provider=provider,
                    model=model,
                    context=INFLIGHT,
                    used_fallback=used_fallback,
                )
            )
    except BudgetExceeded:
        raise
    except Exception:  # noqa: BLE001
        raise BudgetExceeded("用量账本或预算配置不可用，暂停计费调用") from None

    claim = _Claim(key)
    token = _claim.set(claim)
    release = False
    try:
        yield
    except rejected:
        release = True
        raise
    else:
        release = True
    finally:
        _claim.reset(token)
        if release and not claim.settled:
            try:
                with session_scope() as s:
                    s.execute(
                        delete(ModelUsage).where(
                            ModelUsage.id == key, ModelUsage.context == INFLIGHT
                        )
                    )
            except (SQLAlchemyError, OSError, RuntimeError):
                raise BudgetExceeded("释放计费占位失败，请先核对用量账本") from None


def record(purpose: str, res, context: str | None = None) -> None:
    from geo.storage.db import session_scope
    from geo.storage.models import ModelUsage

    unknown = purpose != "retrieval" and not res.usage.total_tokens
    claim = _claim.get()
    try:
        with session_scope() as s:
            if claim is None:
                row = ModelUsage(purpose=purpose)
                s.add(row)
            else:
                row = s.get(ModelUsage, claim.key, with_for_update=True)
                if row is None or row.context != INFLIGHT or row.purpose != purpose:
                    raise BudgetExceeded("计费占位与回执不符，请先核对供应商账单")
                row.created_at = func.now()  # 保持按回执入账日累计，跨午夜也不能漏记。
            row.provider, row.model = res.provider, res.model
            row.prompt_tokens = res.usage.prompt_tokens
            row.completion_tokens = res.usage.completion_tokens
            row.total_tokens = res.usage.total_tokens
            row.latency_ms = res.latency_ms
            row.used_fallback = row.used_fallback or res.used_fallback
            row.context = UNKNOWN if unknown else context
        if claim is not None:
            claim.settled = True
    except (SQLAlchemyError, OSError, RuntimeError):
        # 不在日志中打印 DB 错误与绑定参数。
        raise BudgetExceeded("用量账本写入失败，暂停当前任务，请核对供应商账单") from None
    if unknown:
        raise MissingUsage("模型用量缺失或异常，已暂停计费调用，请核对供应商账单")
