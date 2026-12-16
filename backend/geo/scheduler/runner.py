"""调度线程：周期 tick，把到期计划展开为实际工作（站点审计 / 监测 / 复测）。"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager

from geo.jobs.errors import failure_summary
from geo.storage.db import session_scope
from geo.storage.models import Schedule, ScheduleFire, Subject

PREPUB_SWEEP_S = 300  # 调度每 30 秒一轮；可发布内容每 5 分钟扫一次就够（Agent 发布入口会当场补建）

log = logging.getLogger("geo.scheduler")


def dispatch(sc: Schedule, fire: ScheduleFire) -> dict:
    from geo.model_gateway.gateway import ModelGateway

    with session_scope() as s:
        sub = s.get(Subject, sc.subject_id)
        if sc.kind == "audit":
            from geo.seo.service import run_audit

            if not sub.website:
                raise ValueError("subject_has_no_website")  # 记为失败并写明原因，不当作“检查通过”
            rec, acts = run_audit(s, sub)
            return {"audit_id": str(rec.id), "findings": len(rec.findings), "actions": acts}
        if sc.kind == "monitor":
            from geo.actions.service import actions_from_run, actions_from_sources
            from geo.observations.executor import run_all_surfaces
            from geo.observations.service import start_run
            from geo.platforms.registry import unavailable

            want = sc.params.get("surfaces")
            if want is not None and (not want or len(set(want)) != len(want)):
                return {"skipped": True, "reason": "invalid_surfaces"}
            bad = unavailable(want)
            if want and len(bad) == len(want):
                # 平台都不可用（如 API Key 未配置）：记为跳过并写明原因，不建空运行、不当作“监测正常”
                return {"skipped": True, "unavailable": bad}
            ok_keys = [k for k in want or [] if k not in {b["surface"] for b in bad}] or None
            run = start_run(
                s,
                sub,
                sc.params.get("n_queries", 6),
                sc.params.get("replicates", 2),
                "scheduled",
                ok_keys,
                rotate=bool(sc.params.get("rotate")),
            )
            s.commit()
            st = run_all_surfaces(s, run, ModelGateway(), sub)
            s.commit()
            actions_from_run(s, run, sub)
            actions_from_sources(s, run, sub)
            from geo.planning.sources import actions_from_profile

            actions_from_profile(s, sub)  # 平台来源画像缺口 → 行动
            return {"run_id": str(run.id), **st, **({"unavailable": bad} if bad else {})}
        if sc.kind == "review":
            return weekly_review(s, sub, ModelGateway())
    raise ValueError(f"unsupported schedule kind {sc.kind}")


AUTO_DRAFT_MAX = 3  # 每次复盘最多自动起草几篇（与对象每周跨渠道发布上限一致）


def top_up_fixed_panel(s, sub: Subject, gw) -> dict | None:
    """固定面板少于配额：周复盘时自动“刷新”补缺位。
    刷新沿用已有固定题、只补空位（不替换，前后可比）；资料不够补不齐就如实记下，下周再试。"""
    from sqlalchemy import func, select

    from geo.queries.service import QUOTA, build_recommendation
    from geo.storage.models import QuerySet, QuerySetItem

    def n_fixed(qs) -> int:
        return s.scalar(
            select(func.count())
            .select_from(QuerySetItem)
            .where(QuerySetItem.query_set_id == qs.id, QuerySetItem.panel == "fixed")
        )

    qs = s.scalar(
        select(QuerySet).where(QuerySet.subject_id == sub.id).order_by(QuerySet.version.desc())
    )
    need = sum(QUOTA.values())
    if qs is None or (before := n_fixed(qs)) >= need:
        return None
    try:
        with s.begin_nested():  # 失败只回滚这一步（保存点），不影响调用方未提交的工作
            nq = build_recommendation(
                s, sub, gw, note=f"周复盘自动补齐固定题（原 {before}/{need}）"
            )
        return {"before": before, "after": n_fixed(nq), "need": need, "version": nq.version}
    except Exception as e:  # noqa: BLE001  补不齐不影响复盘其余步骤
        return {"before": before, "need": need, "error": failure_summary(e)}


def weekly_review(s, sub: Subject, gw, draft: bool = True) -> dict:
    """周复盘（自动化闭环的“想”这一步）：补抽竞品与推荐理由 → 理由缺口/来源缺口生成行动（去重）→
    本周还没有发布计划就生成一份 → 给计划条目自动起草内容并生成该渠道图文包（只起草、检查，不发布；
    发布仍由真人在副账号完成并登记链接）。只读已有采样，不提问；模型调用受每日预算约束。"""
    from sqlalchemy import select

    from geo.evaluation.competitors import actions_from_factors, refresh
    from geo.planning.service import current_question_data_ready, generate_plan, week_of
    from geo.planning.sources import actions_from_profile
    from geo.storage.models import ContentPlan

    out: dict = {"fixed_panel": top_up_fixed_panel(s, sub, gw)}
    s.commit()  # 独立保存问题版本，补抽取的部分成功不应被后续预算中断回滚
    out["extracted"] = refresh(s, sub, gw, max_new=40, checkpoint=True)
    s.commit()
    out["factor_actions"] = actions_from_factors(s, sub)
    out["source_actions"] = actions_from_profile(s, sub)
    s.commit()  # 先提交前面的行动，检索失败回滚时不连带
    try:  # 检索轨道（先行指标）：Key 已配置才跑，每周一次；失败不影响复盘其余步骤
        from geo.retrieval.search import weekly as retrieval_weekly

        out["retrieval"] = retrieval_weekly(s, sub)
        s.commit()
    except Exception as e:  # noqa: BLE001
        s.rollback()
        out["retrieval"] = {"status": "failed", "reason": failure_summary(e)}
    if os.environ.get("GEO_RETRIEVAL_WEEKLY") == "1":
        if out["retrieval"].get("stopped") or out["retrieval"]["status"] == "failed":
            # Both operations use the same search account and budget.
            out["entity_check"] = {"status": "skipped", "reason": "本轮检索已停止"}
        else:
            try:
                from geo.evaluation.entity_check import verify

                out["entity_check"] = verify(s, sub)
                s.commit()
            except Exception as e:  # noqa: BLE001 - preserve the committed retrieval batch
                s.rollback()
                out["entity_check"] = {"status": "failed", "reason": failure_summary(e)}
    wk = week_of()
    have = s.scalar(
        select(ContentPlan).where(
            ContentPlan.subject_id == sub.id, ContentPlan.week == wk, ContentPlan.status == "active"
        )
    )
    empty_but_data_ready = bool(
        have is not None
        and (have.basis or {}).get("no_current_data")
        and current_question_data_ready(s, sub)
    )
    if have is not None and not empty_but_data_ready:
        out["plan"] = {"week": wk, "status": "exists", "id": str(have.id)}
    else:
        try:
            cp = generate_plan(s, sub, week=wk)
            out["plan"] = {
                "week": wk,
                "status": "created",
                "id": str(cp.id),
                "items": len(cp.items),
            }
        except ValueError as e:  # 还没有可判读的采样：写明原因，不算失败
            out["plan"] = {"week": wk, "status": "skipped", "reason": failure_summary(e)}
    s.commit()
    if draft and out["plan"]["status"] != "skipped":
        plan = s.get(ContentPlan, uuid.UUID(out["plan"]["id"]))
        if (plan.basis or {}).get("account_missing"):
            out["drafts"] = "skipped：没有登记可用的副账号，计划只是建议，不自动起草"
        else:
            out["drafts"] = auto_draft(s, sub, gw, plan)
    return out


def auto_draft(s, sub: Subject, gw, plan) -> list[dict]:
    """计划条目还没有内容的：起草（事实检查 + 编辑审稿）；通过检查的生成该渠道图文包。逐条提交，单条失败不影响其他。"""
    from sqlalchemy import select

    from geo.content.generate import draft_content
    from geo.publish.package import formats, save_package
    from geo.storage.models import Action, ContentItem

    res = []
    for it in (plan.items or [])[:AUTO_DRAFT_MAX]:
        aid = it.get("action_id")
        act = s.get(Action, uuid.UUID(aid)) if aid else None
        if act is None:
            continue
        if s.scalar(select(ContentItem).where(ContentItem.action_id == act.id)) is not None:
            res.append({"action_id": aid, "status": "exists"})
            continue
        try:
            item = draft_content(s, gw, act, sub)
            r = {"action_id": aid, "status": item.status, "content_id": str(item.id)}
            if item.status == "ready" and it.get("channel") in formats():
                pkg = save_package(s, gw, item, it["channel"])
                r["package_ok"] = bool(pkg.get("ok"))
            s.commit()
        except Exception as e:  # noqa: BLE001 单条失败记录原因，继续下一条
            s.rollback()
            r = {"action_id": aid, "status": "error", "error": failure_summary(e)}
        res.append(r)
    return res


@contextmanager
def _log_failure(operation: str):
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - keep the scheduler alive without exposing tracebacks
        log.error("%s failed (%s)", operation, failure_summary(exc))


class SchedulerThread:
    def __init__(self, every_s: float = 30.0):
        self.every_s, self._stop = every_s, threading.Event()
        self._last_prepub = float("-inf")
        self._t = threading.Thread(target=self._loop, daemon=True, name="scheduler")

    def start(self) -> None:
        self._t.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        import os

        from geo.scheduler.service import tick

        while not self._stop.wait(self.every_s):
            with _log_failure("scheduler tick"), session_scope() as s:
                tick(s, dispatch)
            if os.environ.get("GEO_AUTO_RESUME") == "1":
                with _log_failure(
                    "resume paused run"
                ):  # 冷却/会话休息结束的暂停采样：续跑一个（慢节奏，同账号串行）
                    from geo.observations.executor import resume_paused

                    with session_scope() as s:
                        rid = resume_paused(s)
                    if rid:
                        log.info("resumed paused run %s", rid)
            with _log_failure(
                "notify digest"
            ):  # 每日待办推送（配置了群机器人才发；到点、有待办、有变化才发）
                from geo.ops.notify import maybe_send

                with session_scope() as s:
                    maybe_send(s)
            auto_retest = os.getenv("GEO_AUTO_RETEST") == "1"
            baseline = os.getenv("GEO_RETEST_API_BASELINE") == "1"
            if auto_retest and baseline and time.monotonic() - self._last_prepub >= PREPUB_SWEEP_S:
                self._last_prepub = time.monotonic()
                with _log_failure("pre-publication baselines"):  # 可发布内容先采发布前基线
                    from geo.planning.loop import ensure_prepub_baselines

                    with session_scope() as s:
                        ensure_prepub_baselines(s)
            if auto_retest or baseline:
                with _log_failure(
                    "retest processing"
                ):  # 闭环：到期复测 → 对比 → 效果记忆（一次推进一个，复测占用浏览器）
                    from geo.planning.loop import process_due_retests

                    with session_scope() as s:
                        process_due_retests(
                            s, collect_baselines=baseline, prepub_only=not auto_retest
                        )
