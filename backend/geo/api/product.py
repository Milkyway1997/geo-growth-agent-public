"""产品 API：对象、资料、问题、运行、指标、样本。供工作台使用。"""

from __future__ import annotations

import logging
import threading
import uuid
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import Query as QueryParam
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy import Integer, func, select

from geo.api.app_auth import auth
from geo.api.uploads import ImageUploadRoute, image_bytes
from geo.jobs.errors import failure_summary
from geo.metrics.core import (
    citation_coverage_rate,
    non_brand_mention_rate,
    non_brand_recommendation_rate,
    sampling_coverage,
)
from geo.model_gateway.gateway import ModelGateway
from geo.observations.executor import sample_records
from geo.queries.service import build_recommendation, families_count
from geo.storage.db import session_scope
from geo.storage.models import (
    PlannedSample,
    PromptRevision,
    Query,
    QueryFamily,
    QuerySet,
    QuerySetItem,
    Run,
    Subject,
    Surface,
)
from geo.subjects import catalog
from geo.subjects.service import active_knowledge, ingest_website

log = logging.getLogger("geo.api")
router = APIRouter(prefix="/api", dependencies=[Depends(auth)])


class _JobView:
    """兼容旧读取方式的只读视图：进度已落 product_job 表（P0-2 持久化），不再放进程内 dict。"""

    def get(self, key: str, default=None):
        from geo.jobs import product_jobs as PJ

        j = PJ.get_job(key)
        return j if j is not None else default

    def __getitem__(self, key: str):
        from geo.jobs import product_jobs as PJ

        j = PJ.get_job(key)
        if j is None:
            raise KeyError(key)
        return j

    def __contains__(self, key: str) -> bool:
        from geo.jobs import product_jobs as PJ

        return PJ.get_job(key) is not None

    def __iter__(self):
        from geo.jobs import product_jobs as PJ

        return iter(PJ.all_jobs())

    def items(self):
        from geo.jobs import product_jobs as PJ

        return PJ.all_jobs().items()

    def keys(self):
        from geo.jobs import product_jobs as PJ

        return PJ.all_jobs().keys()

    def __len__(self) -> int:
        from geo.jobs import product_jobs as PJ

        return len(PJ.all_jobs())


_jobs = _JobView()  # 兼容旧引用；真实进度在 product_job 表


def _subject_or_404(s, sid: uuid.UUID) -> Subject:
    sub = s.get(Subject, sid)
    if sub is None:
        raise HTTPException(404, "对象不存在")
    return sub


def _require_website(sub: Subject, action: str) -> str:
    """没有官网的对象（如本地门店）不报异常，只给出可执行的原因（员工可改用手工资料）。"""
    website = (sub.website or "").strip()
    if not website:
        raise HTTPException(
            400,
            f"该对象还没有官网地址，无法{action}；"
            "请先补充官网，或直接用「员工补充 / 修正」手工录入事实",
        )
    return website


def _nonempty(value: str) -> str:
    value = value.strip()
    if not value or "\x00" in value:
        raise ValueError("请填写有效内容")
    return value


RequiredText = Annotated[str, AfterValidator(_nonempty)]


class SubjectIn(BaseModel):
    name: RequiredText
    website: str | None = Field(default=None, max_length=256, pattern=r"^[^\x00]*$")
    region: str | None = Field(default=None, max_length=64, pattern=r"^[^\x00]*$")
    kind: RequiredText = Field(default="business", max_length=32)
    business_type: str | None = None


@router.get("/subjects")
def list_subjects() -> list[dict]:
    with session_scope() as s:
        return catalog.subjects(s)


@router.post("/subjects")
def create_subject(body: SubjectIn) -> dict:
    """员工在工作台新建推广对象（企业/门店/产品/服务）；同名对象不允许重复创建。"""
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(422, "对象名称不能为空")
    if len(name) > 128:
        raise HTTPException(422, "对象名称过长（最多 128 字符）")
    website = (body.website or "").strip() or None
    from geo.knowledge.public_http import same_site

    if website and not same_site(website, website):
        raise HTTPException(
            422, "请使用标准的 http:// 或 https:// 官网地址，不要包含账号信息。无官网可留空"
        )
    if body.business_type:
        from geo.channels.registry import load

        if body.business_type not in load()["business_types"]:
            raise HTTPException(422, "business_type 不合法")
    with session_scope() as s:
        result = catalog.create(
            s,
            name=name,
            website=website,
            region=(body.region or "").strip() or None,
            kind=body.kind,
            business_type=body.business_type,
        )
        if result is None:
            raise HTTPException(409, f"已存在同名对象：{name}")
        return result


@router.get("/subjects/{sid}/knowledge")
def subject_knowledge(sid: uuid.UUID, category: str | None = None) -> list[dict]:
    with session_scope() as s:
        _subject_or_404(s, sid)
        return [
            {
                "id": str(k.id),
                "category": k.category,
                "title": k.title,
                "content": k.content,
                "source_type": k.source_type,
                "source_ref": k.source_ref,
                "quote": k.source_quote,
                "updated_at": k.updated_at.isoformat(),
            }
            for k in active_knowledge(s, sid, category)
        ]


class KnowledgeIn(BaseModel):
    category: RequiredText = Field(max_length=32)
    title: RequiredText = Field(max_length=200)
    content: RequiredText
    supersedes: uuid.UUID | None = None


@router.post("/subjects/{sid}/knowledge")
def add_subject_knowledge(sid: uuid.UUID, body: KnowledgeIn) -> dict:
    """员工导入/修正：明确的用户修正优先于旧记忆，旧条目保留（5.2）。"""
    from geo.subjects.service import KnowledgeConflict, KnowledgeNotFound, add_knowledge

    with session_scope() as s:
        _subject_or_404(s, sid)
        try:
            k = add_knowledge(
                s,
                sid,
                body.category,
                body.title,
                body.content,
                "user_correction" if body.supersedes else "staff_import",
                supersedes=body.supersedes,
            )
        except KnowledgeNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except KnowledgeConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"id": str(k.id)}


@router.get("/subjects/{sid}/queries")
def subject_queries(sid: uuid.UUID) -> dict:
    with session_scope() as s:
        _subject_or_404(s, sid)
        qs = s.scalar(
            select(QuerySet).where(QuerySet.subject_id == sid).order_by(QuerySet.version.desc())
        )
        if qs is None:
            return {"version": None, "items": [], "counts": {}}
        rows = s.execute(
            select(QuerySetItem, PromptRevision, Query, QueryFamily)
            .join(PromptRevision, PromptRevision.id == QuerySetItem.prompt_revision_id)
            .join(Query, Query.id == PromptRevision.query_id)
            .join(QueryFamily, QueryFamily.id == Query.family_id)
            .where(
                QuerySetItem.query_set_id == qs.id,
                Query.subject_id == sid,
                QueryFamily.subject_id == sid,
            )
            .order_by(QuerySetItem.panel, QuerySetItem.position)
        ).all()
        items = [
            {
                "prompt_revision_id": str(p.id),
                "panel": i.panel,
                "keyword": q.keyword,
                "prompt": p.prompt,
                "intent": q.intent,
                "eligible": q.recommendation_eligible,
                "reason": p.reason,
                "priority": p.priority,
                "family": f.label,
                "family_id": str(f.id),
                "region": q.region,
                "d_estimated": bool((p.factors or {}).get("d_estimated")),
            }
            for i, p, q, f in rows
        ]
        return {
            "version": qs.version,
            "note": qs.note,
            **families_count(s, qs),
            "items": items,
            "counts": dict(Counter(x["panel"] for x in items)),
        }


def _spawn(key: str, fn) -> None:
    from geo.jobs import product_jobs as PJ

    if not PJ.start_job(key):
        return  # 已有同 key 作业在跑：不重复启动（竞态下最多一个线程）

    def run():
        error, status = None, "done"
        try:
            result = fn()
            if (
                key.startswith("retrieval:")
                and isinstance(result, dict)
                and result.get("status") in ("partial", "skipped")
            ):
                status = result["status"]
        except Exception as exc:  # noqa: BLE001 - report any task failure without private details
            error = failure_summary(exc)
        try:
            PJ.finish_job(key, "failed" if error else status, error)
        except Exception as exc:  # noqa: BLE001 - protect the worker thread boundary
            # A failed receipt must not turn into a second execution or a raw thread traceback.
            log.error("job status save failed (%s)", failure_summary(exc))

    threading.Thread(target=run, daemon=True, name=f"job-{key}").start()


@router.get("/surfaces")
def list_surfaces() -> list[dict]:
    """可用的消费端及其状态：未经登录实测的平台标记 not_ready，界面不可选。"""
    from geo.platforms import registry as R

    out = [
        {
            "key": "qwen_web",
            "name": "千问网页版",
            "track": "consumer",
            "ready": True,
            "reason": None,
        }
    ]
    for k, v in R.specs().items():
        if v.get("kind") == "manual":
            continue  # 真人提问回收不在自动采样里选（见 /manual-surfaces）
        row = {"key": k, "name": v["name"], "track": v.get("track") or "consumer"}
        try:
            R.assert_ready(k)
            out.append({**row, "ready": True, "reason": None})
        except R.SurfaceNotReady as e:
            out.append({**row, "ready": False, "reason": str(e)})
    return out


@router.get("/subjects/{sid}/source-breadth")
def subject_source_breadth(sid: uuid.UUID) -> dict:
    from geo.planning.sources import source_breadth

    with session_scope() as s:
        return source_breadth(s, _subject_or_404(s, sid))


@router.get("/subjects/{sid}/competitors")
def subject_competitors(sid: uuid.UUID) -> dict:
    """竞品份额（只读缓存，不调用模型）；补抽取用 POST …/competitors/refresh。"""
    from geo.evaluation.competitors import share

    with session_scope() as s:
        out = share(s, _subject_or_404(s, sid))
        out["job"] = _jobs.get(f"competitors:{sid}")
        out["verify_job"] = _jobs.get(f"entity_check:{sid}")
        return out


@router.post("/subjects/{sid}/competitors/refresh")
def subject_competitors_refresh(sid: uuid.UUID) -> dict:
    from geo.evaluation.competitors import actions_from_factors, refresh

    with session_scope() as s:
        _subject_or_404(s, sid)

    def work():
        with session_scope() as s:
            sub = s.get(Subject, sid)
            refresh(s, sub, ModelGateway(), checkpoint=True)
            actions_from_factors(s, sub)  # 推荐理由缺口 → 补资料/真实评价行动（去重）
            s.commit()

    _spawn(f"competitors:{sid}", work)
    return {"started": True}


@router.post("/subjects/{sid}/competitors/verify")
def verify_competitors(sid: uuid.UUID) -> dict:
    """用官方搜索 API 核实 AI 推荐的商家是否存在（只查未核实的，每次最多 20 个，按次计费）。"""
    from geo.evaluation.entity_check import verify
    from geo.retrieval.search import available

    with session_scope() as s:
        _subject_or_404(s, sid)
    if why := available():
        raise HTTPException(422, f"搜索核实不可用：{why}")
    key = f"entity_check:{sid}"
    if (_jobs.get(key) or {}).get("status") == "running":
        raise HTTPException(409, "正在核实")

    def work():
        with session_scope() as s:
            return verify(s, _subject_or_404(s, sid))

    _spawn(key, work)
    return {"job": key}


@router.get("/subjects/{sid}/page-types")
def subject_page_types(sid: uuid.UUID) -> dict:
    """AI 引用的页面类型（按来源标题粗分类）：按平台与问题族，附每类该做什么。"""
    from geo.evaluation.page_types import summary

    with session_scope() as s:
        return summary(s, _subject_or_404(s, sid))


@router.get("/subjects/{sid}/calibration")
def subject_calibration(sid: uuid.UUID, days: int = 14) -> dict:
    """双轨校准：同期同题 API 轨道 vs 消费端（网页/真人）的提及一致率与来源域名重合度。"""
    from geo.evaluation.calibration import calibration

    with session_scope() as s:
        return calibration(s, _subject_or_404(s, sid), max(1, min(days, 60)))


@router.get("/manual-surfaces")
def manual_surfaces_list() -> list[dict]:
    from geo.observations.manual import manual_surfaces

    return [{"key": k, "name": v["name"]} for k, v in manual_surfaces().items()]


class ManualRunIn(BaseModel):
    surface: str
    n: int = Field(default=6, ge=1, le=12)


@router.post("/subjects/{sid}/manual-runs")
def manual_run_create(sid: uuid.UUID, body: ManualRunIn) -> dict:
    """生成真人提问题单（零自动化）：负责人/员工在自己的 App 里问，回到这里登记回答。"""
    from geo.observations import manual as M

    with session_scope() as s:
        sub = _subject_or_404(s, sid)
        try:
            run = M.create_run(s, sub, body.surface, body.n)
        except M.ManualError as e:
            raise HTTPException(422, str(e)) from e
        return {"run_id": str(run.id), "items": M.items(s, run)}


@router.get("/runs/{rid}/manual")
def manual_run_items(rid: uuid.UUID) -> dict:
    from geo.observations import manual as M

    with session_scope() as s:
        run = s.get(Run, rid)
        if run is None or run.purpose != "manual":
            raise HTTPException(404, "不是真人提问题单")
        its = M.items(s, run)
        sf = s.scalar(
            select(Surface)
            .join(PlannedSample, PlannedSample.surface_id == Surface.id)
            .where(PlannedSample.run_id == rid)
        )
        return {
            "run_id": str(rid),
            "status": run.status,
            "surface": sf.name if sf else None,
            "items": its,
        }


class ManualAnswerIn(BaseModel):
    answer_text: str = Field(min_length=5, max_length=20000)
    source_urls: str = Field(default="", max_length=10000)
    new_conversation: bool = True
    sources_complete: bool = False


@router.post("/runs/{rid}/manual/{pid}")
def manual_run_answer(rid: uuid.UUID, pid: uuid.UUID, body: ManualAnswerIn) -> dict:
    from geo.observations import manual as M

    with session_scope() as s:
        run = s.get(Run, rid)
        if run is None or run.purpose != "manual":
            raise HTTPException(404, "不是真人提问题单")
        try:
            at = M.record(
                s,
                ModelGateway(),
                run,
                pid,
                body.answer_text,
                body.source_urls,
                body.new_conversation,
                body.sources_complete,
            )
        except M.ManualError as e:
            raise HTTPException(409, str(e)) from e
        s.commit()
        return {
            "valid": at.is_valid,
            "protocol_match": at.protocol_match,
            "judgment": at.judgment,
            "citations": len(at.citations or []),
            "run_status": run.status,
        }


@router.post("/runs/{rid}/manual-close")
def manual_run_close(rid: uuid.UUID) -> dict:
    from geo.observations import manual as M

    with session_scope() as s:
        run = s.get(Run, rid)
        if run is None or run.purpose != "manual":
            raise HTTPException(404, "不是真人提问题单")
        r = M.close(s, run)
        s.commit()
        return r


@router.get("/todo")
def todo_list(subject_id: uuid.UUID | None = None) -> dict:
    """需要人做的事（从系统真实状态算出；只读）：登录与验证、Key 与账号、真实资料与照片、
    在平台点发布并登记链接、真人提问登记。不传 subject_id 只给平台级的事项。"""
    from geo.ops.todo import todos

    with session_scope() as s:
        sub = _subject_or_404(s, subject_id) if subject_id else None
        return todos(s, sub)


@router.get("/notify")
def notify_state() -> dict:
    """每日待办推送的配置与最近一次结果（不回显 Webhook 地址）。"""
    from geo.ops.notify import config, last_state

    with session_scope() as s:
        return {**config(), "state": last_state(s)}


@router.post("/notify/test")
def notify_test() -> dict:
    """立即把当前待办发一次到群机器人（用于确认配置；不影响每日推送节奏）。"""
    from geo.ops.notify import config, digest, render, send

    if not config()["configured"]:
        raise HTTPException(422, "未配置 GEO_NOTIFY_WEBHOOK（在根目录 .env 里填群机器人地址）")
    with session_scope() as s:
        d = digest(s)
    r = send(render(d) if d["n"] else "GEO 增长平台：推送配置成功。现在没有需要人做的事。")
    if not r["ok"]:
        raise HTTPException(502, f"发送失败：{r['error']}")
    return {**r, "n": d["n"]}


@router.get("/pacing")
def pacing_state() -> list[dict]:
    """各消费端账号的提问节奏状态：冷却到何时、会话休息、本会话已问几题（参数见 config/surfaces.yaml pacing）。"""
    from geo.platforms import pacing
    from geo.platforms import registry as R

    rows = [("qwen_web", "qwen", "千问网页版")] + [
        (k, v["profile"], v["name"]) for k, v in R.specs().items() if v.get("kind") != "manual"
    ]
    return [{"key": k, "name": n, **pacing.describe(pf, k)} for k, pf, n in rows]


@router.post("/pacing/{profile}/clear-cooldown")
def pacing_clear(profile: str) -> dict:
    """真人在窗口里处理完验证后，手动解除冷却（不清除题间间隔与会话休息）。"""
    from geo.platforms import pacing

    pacing.clear_cooldown(profile)
    return {"ok": True}


class HoldIn(BaseModel):
    note: str = Field(min_length=4, max_length=300)


@router.post("/pacing/{profile}/hold")
def pacing_hold(profile: str, body: HoldIn) -> dict:
    """负责人手动把某账号设为保护停用（例如平台提示违规、准备申诉）。"""
    from geo.platforms import pacing

    pacing.hold(profile, f"负责人停用：{body.note}")
    return {"ok": True}


@router.post("/pacing/{profile}/release-hold")
def pacing_release(profile: str, body: HoldIn) -> dict:
    """负责人确认账号已恢复正常后解除保护停用（必须写明依据，留痕）。不解除配置里的 disabled_reason。"""
    from geo.platforms import pacing

    if not pacing.state(profile).get("hold"):
        raise HTTPException(409, "该账号不在保护停用状态")
    pacing.release_hold(profile, body.note)
    return {"ok": True}


@router.get("/jobs/{key}")
def job_status(key: str) -> dict:
    return _jobs.get(key) or {"status": "none", "error": None}


@router.post("/subjects/{sid}/ingest")
def ingest(sid: uuid.UUID) -> dict:
    with session_scope() as s:
        _require_website(_subject_or_404(s, sid), "读取官网")

    def work():
        with session_scope() as s:
            ingest_website(s, _subject_or_404(s, sid), ModelGateway(), max_pages=10)

    _spawn(f"ingest:{sid}", work)
    return {"job": f"ingest:{sid}"}


@router.post("/subjects/{sid}/recommend")
def recommend(sid: uuid.UUID, rebuild_fixed: bool = False, note: str | None = None) -> dict:
    """生成/刷新推荐。刷新：固定面板沿用并补缺位，探索位更新。
    rebuild_fixed=true：整体重建固定面板（业务有明确调整时用，前后趋势会断开），需写理由 note。"""
    if rebuild_fixed and not (note or "").strip():
        raise HTTPException(422, "重建固定面板会让前后趋势不可比，请在 note 里写明理由")

    def work():
        with session_scope() as s:
            build_recommendation(
                s,
                _subject_or_404(s, sid),
                ModelGateway(),
                rebuild_fixed=rebuild_fixed,
                note=f"rebuild：{note.strip()[:200]}" if rebuild_fixed and note else None,
            )

    _spawn(f"recommend:{sid}", work)
    return {"job": f"recommend:{sid}"}


def _unique_surfaces(keys: list[str]) -> list[str]:
    if not keys or any(not k.strip() for k in keys) or len(set(keys)) != len(keys):
        raise ValueError("请选择至少一个平台且不能重复")
    return keys


SurfaceSelection = Annotated[list[str], AfterValidator(_unique_surfaces)]


class RunIn(BaseModel):
    replicates: int = Field(default=2, ge=1, le=5)
    n_queries: int = Field(default=6, ge=1, le=30)
    purpose: Literal["acceptance", "operations", "experiment"] = "acceptance"
    surfaces: SurfaceSelection = ["qwen_web"]


@router.post("/subjects/{sid}/runs")
def create_run(sid: uuid.UUID, body: RunIn) -> dict:
    """规划并在后台执行：默认 6 个问题 × 千问 × 2 次（7.5 小样本验收）。"""
    from geo.observations.executor import run_all_surfaces
    from geo.observations.service import NoRecommendation, start_run
    from geo.platforms.registry import SurfaceNotReady, is_manual_key

    if any(is_manual_key(k) for k in body.surfaces or []):
        raise HTTPException(422, "真人提问平台不能自动采样：请用“真人提问回收”题单")
    with session_scope() as s:
        sub = _subject_or_404(s, sid)
        try:
            run = start_run(s, sub, body.n_queries, body.replicates, body.purpose, body.surfaces)
        except NoRecommendation as e:
            raise HTTPException(409, str(e)) from e
        except SurfaceNotReady as e:
            raise HTTPException(409, str(e)) from e
        rid = run.id

    def work():
        with session_scope() as s:
            r = s.get(Run, rid)
            sub = s.get(Subject, r.subject_id)
            run_all_surfaces(s, r, ModelGateway(), sub)
            s.commit()
            try:  # 监测结果 → 行动（失败不影响已保存的监测证据）
                from geo.actions.service import actions_from_run, actions_from_sources

                actions_from_run(s, r, sub)
                actions_from_sources(s, r, sub)
                from geo.planning.sources import actions_from_profile

                actions_from_profile(s, sub)  # 平台来源画像缺口 → 行动
            except Exception as exc:  # noqa: BLE001 - preserve committed evidence, omit traceback
                log.error("actions_from_run failed (%s)", failure_summary(exc))

    _spawn(f"run:{rid}", work)
    return {"run_id": str(rid)}


@router.get("/subjects/{sid}/runs")
def list_runs(sid: uuid.UUID) -> list[dict]:
    with session_scope() as s:
        out = []
        from geo.jobs.product_jobs import jobs_by_key

        rows = s.execute(
            select(
                Run,
                func.count(PlannedSample.id),
                func.count(PlannedSample.id).filter(PlannedSample.status != "planned"),
                func.count(PlannedSample.id).filter(PlannedSample.status == "failed"),
            )
            .outerjoin(PlannedSample, PlannedSample.run_id == Run.id)
            .where(Run.subject_id == sid)
            .group_by(Run.id)
            .order_by(Run.created_at.desc(), Run.id)
        ).all()
        jobs = jobs_by_key(s, [f"run:{r.id}" for r, _, _, _ in rows])
        for r, total, done, failed in rows:
            out.append(
                {
                    "id": str(r.id),
                    "purpose": r.purpose,
                    "status": r.status,
                    "planned": total,
                    "finished": done,
                    "failed": failed,
                    "created_at": r.created_at.isoformat(),
                    "job": jobs.get(f"run:{r.id}"),
                    "pause": (r.snapshot or {}).get("pause") if r.status == "paused" else None,
                    # 复测基线的时点：pre_publication（发布前）| post_publication（发布后 d0）
                    "phase": (r.snapshot or {}).get("phase")
                    if r.purpose == "retest_base"
                    else None,
                }
            )
        return out


def _metric_dict(m) -> dict:
    d = asdict(m)
    d["interval"] = list(m.interval) if m.interval else None
    return d


@router.get("/runs/{rid}/metrics")
def run_metrics(rid: uuid.UUID) -> dict:
    with session_scope() as s:
        run = s.get(Run, rid)
        if run is None:
            raise HTTPException(404)
        recs = sample_records(s, run)
        planned = len(recs)
        by_surface = _metrics_by_surface(recs, s.get(Subject, run.subject_id).website)
        return {
            "run_id": str(rid),
            "purpose": run.purpose,
            "planned_count": planned,
            "n_queries": len({r.query_id for r in recs}),
            "n_families": len({r.family_id for r in recs}),
            "n_surfaces": len({r.surface_key for r in recs}),
            "sampling_coverage": sampling_coverage(recs, planned),
            "metrics": next(iter(by_surface.values()))["metrics"] if len(by_surface) == 1 else [],
            "refusal": _refusal_by_surface([r for r in recs if r.data_origin == "live"]),
            "by_surface": by_surface,
        }


def _metrics_by_surface(recs, website: str | None = None) -> dict:
    """各平台分开算（不同平台的回答不是同一总体，不混一个分母）。多平台 run 仅返回分组值。"""
    from geo.observations.sources import own_site_metric

    out: dict = {}
    for sk in sorted({r.surface_key for r in recs}):
        sub = [r for r in recs if r.surface_key == sk]
        out[sk] = {
            "planned_count": len(sub),
            "sampling_coverage": sampling_coverage(sub, len(sub)),
            "metrics": [
                _metric_dict(non_brand_mention_rate(sub)),
                _metric_dict(non_brand_recommendation_rate(sub, "all")),
                _metric_dict(citation_coverage_rate(sub)),
                _metric_dict(own_site_metric(sub, website)),
            ],
        }
    return out


def _refusal_by_surface(recs) -> dict:
    """问题质量指标：平台拒答率＝拒答 / 拿到完整回答的样本（失败、超时、未发出的不在分母里）。
    拒答在提及/推荐指标里记 unknown，不算未命中；拒答率高说明问题措辞或账号状态有问题。"""
    out: dict = {}
    for r in recs:
        d = out.setdefault(r.surface_key, {"answered": 0, "refused": 0})
        if (
            r.acquisition_status == "complete"
            and getattr(r, "turn_finished", True)
            and r.text_complete
        ):
            d["answered"] += 1
            d["refused"] += bool(r.refused)
    for d in out.values():
        d["rate"] = round(d["refused"] / d["answered"], 3) if d["answered"] else None
    return out


@router.get("/runs/{rid}/samples")
def run_samples_detail(rid: uuid.UUID) -> list[dict]:
    with session_scope() as s:
        out = []
        from geo.observations.citations import normalize_citations
        from geo.observations.executor import sample_rows

        run = s.get(Run, rid)
        if run is None:
            raise HTTPException(404)
        frozen = {
            it["prompt_revision_id"]: it
            for it in (run.snapshot or {}).get("items", [])
            if it.get("prompt_revision_id")
        }
        for ps, pr, q, key, _, ats in sample_rows(s, rid):
            v = next((a for a in ats if a.is_valid), None)
            links, intact = normalize_citations(v.citations if v else [])
            out.append(
                {
                    "planned_id": str(ps.id),
                    "prompt": pr.prompt,
                    "surface": key,
                    "intent": frozen.get(str(pr.id), {}).get("intent", q.intent),
                    "panel": ps.panel,
                    "replicate": ps.replicate_index,
                    "status": ps.status,
                    "attempts": len(ats),
                    "answer": v.answer_text
                    if v
                    else (
                        ats[-1].answer_text
                        if ats and (ats[-1].error or "").startswith("judge_")
                        else None
                    ),
                    "citations": links,
                    "citations_complete": v.citations_complete if v and intact else None,
                    "sources_total": next(
                        (
                            e.get("header_total")
                            for e in (v.evidence_refs or [])
                            if isinstance(e, dict) and e.get("kind") == "sources_panel"
                        ),
                        None,
                    )
                    if v
                    else None,
                    "protocol_match": v.protocol_match if v else None,
                    "judgment": v.judgment if v else None,
                    "error": (ats[-1].error if ats and not v else None),
                    "observed_config": v.observed_config if v else {},
                }
            )
        return out


@router.get("/jobs")
def jobs() -> dict:
    from geo.jobs import product_jobs as PJ

    return PJ.all_jobs()


@router.post("/subjects/{sid}/audit")
def start_audit(sid: uuid.UUID) -> dict:
    from geo.seo.service import run_audit

    with session_scope() as s:
        _require_website(_subject_or_404(s, sid), "检查站点")

    def work():
        with session_scope() as s:
            run_audit(s, _subject_or_404(s, sid))

    _spawn(f"audit:{sid}", work)
    return {"job": f"audit:{sid}"}


@router.get("/subjects/{sid}/audit")
def latest_audit(sid: uuid.UUID) -> dict:
    from geo.storage.models import SiteAudit

    with session_scope() as s:
        a = s.scalar(
            select(SiteAudit)
            .where(SiteAudit.subject_id == sid)
            .order_by(SiteAudit.created_at.desc())
        )
        job = _jobs.get(f"audit:{sid}")
        if a is None:
            return {"audit": None, "job": job}
        return {
            "audit": {
                "id": str(a.id),
                "root": a.root,
                "version": a.audit_version,
                "created_at": a.created_at.isoformat(),
                "pages": a.pages,
                "findings": a.findings,
                "sitemap_urls": a.sitemap_urls,
            },
            "job": job,
        }


@router.get("/subjects/{sid}/actions")
def list_actions(sid: uuid.UUID) -> list[dict]:
    from geo.storage.models import Action

    with session_scope() as s:
        rows = s.scalars(
            select(Action).where(Action.subject_id == sid).order_by(Action.score.desc())
        )
        return [
            {
                "id": str(a.id),
                "kind": a.kind,
                "target": a.target,
                "title": a.title,
                "observation": a.observation,
                "judgment": a.judgment,
                "judgment_status": a.judgment_status,
                "steps": a.steps,
                "done_criteria": a.done_criteria,
                "evidence": a.evidence,
                "factors": a.factors,
                "score": a.score,
                "effort": a.effort,
                "status": a.status,
                "seen_count": a.seen_count,
                "last_seen": a.last_seen.isoformat(),
            }
            for a in rows
        ]


class ActionPatch(BaseModel):
    status: str


@router.patch("/actions/{aid}")
def patch_action(aid: uuid.UUID, body: ActionPatch) -> dict:
    from geo.storage.models import Action

    if body.status not in ("open", "in_progress", "done", "dismissed"):
        raise HTTPException(422, "状态无效")
    with session_scope() as s:
        a = s.get(Action, aid)
        if a is None:
            raise HTTPException(404)
        if a.status == "superseded":
            raise HTTPException(
                409, "该行动属于已归档的旧计划，不能手动改状态；请在新计划下重新排期"
            )
        a.status = body.status
        return {"ok": True}


@router.get("/runs/{rid}/sources")
def run_sources(rid: uuid.UUID) -> dict:
    from geo.observations.sources import source_gap
    from geo.storage.models import Run

    with session_scope() as s:
        run = s.get(Run, rid)
        if run is None:
            raise HTTPException(404)
        return source_gap(s, rid, s.get(Subject, run.subject_id))


@router.get("/targets")
def list_targets() -> list[dict]:
    import yaml

    from geo.publish.targets import PATH

    cfg = yaml.safe_load(PATH.read_text(encoding="utf-8"))["targets"]
    return [
        {
            "key": k,
            "name": v["name"],
            "environment": v["environment"],
            "kind": v.get("kind", "cms_api"),
            "writable": v.get("kind", "cms_api") == "cms_api"
            and (v["environment"] == "test" or v.get("production_write_enabled") is True),
            "declaration": v.get("declaration", {}).get("requirement_status", "unknown"),
        }
        for k, v in cfg.items()
    ]


@router.post("/actions/{aid}/draft")
def draft_for_action(aid: uuid.UUID) -> dict:
    from geo.content.generate import draft_content
    from geo.storage.models import Action

    with session_scope() as s:
        if s.get(Action, aid) is None:
            raise HTTPException(404)

    def work():
        with session_scope() as s:
            a = s.get(Action, aid)
            draft_content(s, ModelGateway(), a, s.get(Subject, a.subject_id))

    _spawn(f"draft:{aid}", work)
    return {"job": f"draft:{aid}"}


@router.get("/subjects/{sid}/content")
def list_content(sid: uuid.UUID) -> dict:
    from collections import defaultdict

    from sqlalchemy import and_

    from geo.content.quality import plan_archived_block, publish_block
    from geo.jobs.product_jobs import content_jobs
    from geo.learning.trace import trace_many
    from geo.planning.service import latest_plan
    from geo.storage.models import Action, ContentItem, ContentVersion, Publication

    with session_scope() as s:
        cp = latest_plan(s, sid)
        current_action_ids = {
            str(it.get("action_id"))
            for it in ((cp.items if cp else None) or [])
            if it.get("action_id")
        }
        receipts = defaultdict(list)
        for pub in s.scalars(
            select(Publication)
            .join(ContentItem, Publication.item_id == ContentItem.id)
            .where(ContentItem.subject_id == sid)
        ):
            receipts[pub.item_id].append(pub)
        traces = trace_many(
            s,
            sid,
            [p for pubs in receipts.values() for p in pubs if not p.target_key.startswith("test")],
        )
        rows = s.execute(
            select(ContentItem, ContentVersion, Action.status)
            .outerjoin(
                ContentVersion,
                and_(
                    ContentVersion.item_id == ContentItem.id,
                    ContentVersion.version == ContentItem.current_version,
                ),
            )
            .outerjoin(Action, and_(Action.id == ContentItem.action_id, Action.subject_id == sid))
            .where(ContentItem.subject_id == sid)
            .order_by(ContentItem.created_at.desc(), ContentItem.id)
        )
        out = []
        for it, v, action_status in rows:
            inconsistent = it.action_id is not None and action_status is None
            # 只有“随旧计划归档（action.status=superseded）”的内容默认隐藏；
            # 非计划行动（listing/other 等）、无计划阶段、在途（in_progress）、done/dismissed 以及
            # 直接挂在行动之外的内容都不算旧计划归档（审查 P1-3：避免误伤与口径矛盾）。
            archived = action_status == "superseded"
            blk = publish_block(it.status, v.check_report if v else None)
            if inconsistent:
                blk = "action_subject_mismatch：请核对关联行动的所属对象"
            elif archived:
                blk = blk or plan_archived_block(action_status)
            out.append(
                {
                    "id": str(it.id),
                    "action_id": str(it.action_id) if it.action_id and not inconsistent else None,
                    "status": it.status,
                    "version": it.current_version,
                    "brief": it.brief,
                    "title": v.title if v else None,
                    "body_html": v.body_html if v else None,
                    "meta_description": v.meta_description if v else None,
                    "claims": v.claims if v else [],
                    "check_report": v.check_report if v else {},
                    # 内容层面是否可发（与发布接口同一口径；旧稿/门槛未过的 ready 不显示“可发布”）
                    "publish_block": blk,
                    "archived": archived,
                    "in_current_plan": bool(
                        not archived
                        and not inconsistent
                        and (it.action_id is None or str(it.action_id) in current_action_ids)
                    ),
                    "action_status": action_status,
                    "origin": v.content_origin if v else None,
                    "publications": [
                        {
                            "target": p.target_key,
                            "remote_state": p.remote_state,
                            "verification": p.verification,
                            "url": p.remote_url,
                            "remote_id": p.remote_id,
                            "published_version": p.published_version,
                            # 发布之后，AI 回答的展示来源里有没有出现这篇（只扫已有样本，不额外提问）
                            "ai_trace": traces.get(p.id),
                            "declaration": {
                                k: p.declaration.get(k)
                                for k in (
                                    "requirement_status",
                                    "actual_result",
                                    "methods",
                                    "evidence_ref",
                                )
                            },
                        }
                        for p in receipts[it.id]
                    ],
                }
            )
        return {"items": out, "jobs": content_jobs(s, sid)}


class PublishBody(BaseModel):
    target: str


@router.post("/content/{cid}/publish")
def publish_content(cid: uuid.UUID, body: PublishBody) -> dict:
    from geo.content.quality import plan_archived_block, publish_block
    from geo.publish.publisher import publish_item
    from geo.publish.targets import WriteRefused, assert_writable, load_target
    from geo.storage.models import Action, ContentItem, ContentVersion

    with session_scope() as s:
        it = s.get(ContentItem, cid)
        if it is None:
            raise HTTPException(404)
        slug, ver = f"c-{it.id.hex[:10]}", it.current_version
        # 同步预检（回归 P0/P1）：目标只读/未启用、内容没过门槛 → 直接 422，不建任务、不写意图
        try:
            t = load_target(body.target)
            assert_writable(t)
            if t.kind == "read_only":
                raise WriteRefused(f"target_is_read_only:{t.key}")
            if t.kind != "cms_api":
                raise WriteRefused(f"target_kind_not_supported:{t.kind}")
        except WriteRefused as e:
            raise HTTPException(422, f"已拒绝写入：{e.reason}") from e
        v = s.scalar(
            select(ContentVersion).where(
                ContentVersion.item_id == cid, ContentVersion.version == ver
            )
        )
        if why := publish_block(it.status, v.check_report if v else None):
            raise HTTPException(422, f"内容不可发布：{why}")
        if it.action_id:
            act = s.get(Action, it.action_id)
            if arch := plan_archived_block(act.status if act is not None else None):
                raise HTTPException(422, f"内容不可发布：{arch}")
        if t.environment != "test" and v is not None:
            from geo.publish.guard import check_cms_target_allowed

            if why := check_cms_target_allowed(s, it, v, t.key, t.declaration):
                raise HTTPException(422, "发布守卫未通过：" + "；".join(why))
    key = f"publish:{cid}:{body.target}"  # 一个目标一个任务键，不同目标互不覆盖
    if _jobs.get(key, {}).get("status") == "running":
        raise HTTPException(409, "该内容正在发布到这个目标")

    def work():
        with session_scope() as s:
            try:
                publish_item(s, s.get(ContentItem, cid), ver, body.target, slug)
            except WriteRefused as e:
                raise RuntimeError(f"已拒绝写入：{e.reason}") from e

    _spawn(key, work)
    return {"job": key}


@router.get("/usage")
def usage_today() -> dict:
    from sqlalchemy import func

    from geo.model_gateway import usage
    from geo.storage.models import ModelUsage

    lim = usage.limits()
    with session_scope() as s:
        used = usage.budget_snapshot(s, lim)
        by = s.execute(
            select(
                ModelUsage.purpose,
                ModelUsage.model,
                func.count(),
                func.sum(ModelUsage.total_tokens),
                func.avg(ModelUsage.latency_ms),
                func.sum(func.cast(ModelUsage.used_fallback, Integer)),
            )
            .where(
                ModelUsage.created_at >= usage.today_start(),
                ModelUsage.context.is_distinct_from(usage.INFLIGHT),
            )
            .group_by(ModelUsage.purpose, ModelUsage.model)
            .order_by(func.sum(ModelUsage.total_tokens).desc())
        ).all()
    from geo.retrieval.search import DEFAULT_DAILY_CAP

    price = lim.get("price_per_million_tokens_cny")
    search_cap = lim.get("daily_search_calls", DEFAULT_DAILY_CAP)
    return {
        "tokens_used": used["tokens"],
        "calls": used["calls"],
        "daily_tokens": lim.get("daily_tokens"),
        "daily_cny": lim.get("daily_cny"),
        "search_calls": used["search_calls"],
        "pending_calls": used["pending_calls"],
        "unknown_calls": used["unknown_calls"],
        "daily_search_calls": search_cap if type(search_cap) is int and search_cap >= 0 else None,
        "cost_cny": round(used["cost_cny"], 4) if price else None,
        "cost_note": "未配置单价，费用未折算"
        if not price
        else f"按 {price} 元/百万 token 估算，缺失用量未计入，以供应商账单为准",
        "blocked": used["block_reason"] is not None,
        "block_reason": used["block_reason"],
        "by_purpose": [
            {
                "purpose": r[0],
                "model": r[1],
                "calls": r[2],
                "tokens": int(r[3] or 0),
                "avg_latency_ms": int(r[4] or 0),
                "fallbacks": int(r[5] or 0),
            }
            for r in by
        ],
    }


class ScheduleIn(BaseModel):
    kind: str
    interval_minutes: int
    n_queries: int = Field(default=6, ge=1, le=30)
    replicates: int = Field(default=2, ge=1, le=5)
    surfaces: SurfaceSelection = ["qwen_web"]
    rotate: bool = False  # 每次问近 7 天该平台问得最少的题：每天一部分，一周覆盖全面板


@router.get("/subjects/{sid}/schedules")
def list_schedules(sid: uuid.UUID) -> list[dict]:
    from geo.platforms import registry as R
    from geo.scheduler.service import schedules_with_latest

    with session_scope() as s:
        out = []
        for sc, last in schedules_with_latest(s, sid):
            out.append(
                {
                    "id": str(sc.id),
                    "kind": sc.kind,
                    "interval_minutes": sc.interval_minutes,
                    "enabled": sc.enabled,
                    "next_at": sc.next_at.isoformat(),
                    "params": sc.params,
                    # 计划建好后平台变得不可用（Key 被删/停用）：列表如实显示，到点会跳过
                    "unavailable": R.unavailable((sc.params or {}).get("surfaces"))
                    if sc.kind == "monitor"
                    else [],
                    "last": {
                        "at": last.scheduled_at.isoformat(),
                        "status": last.status,
                        "result": last.result,
                    }
                    if last
                    else None,
                }
            )
        return out


@router.post("/subjects/{sid}/schedules")
def create_schedule(sid: uuid.UUID, body: ScheduleIn) -> dict:
    from datetime import UTC, datetime, timedelta

    from geo.storage.models import Schedule

    if body.kind not in ("audit", "monitor", "review"):
        raise HTTPException(422, "kind 只能是 audit、monitor 或 review（周复盘）")
    if body.interval_minutes < 5:
        raise HTTPException(422, "间隔至少 5 分钟")
    if body.kind == "review" and body.interval_minutes < 1440:
        raise HTTPException(422, "周复盘间隔至少 1440 分钟")
    if body.kind == "monitor":
        from geo.platforms import registry as R

        for k in body.surfaces:
            if R.is_manual_key(k):
                raise HTTPException(422, "真人提问平台不能做周期自动采样")
            if R.track_of(k) == "consumer" and body.interval_minutes < 1440:
                # 网页端账号保护：周期监测至少每天一次，实际提问仍受每日额度/时段/间隔约束
                raise HTTPException(422, "网页端周期监测间隔至少 1440 分钟（账号保护）")
        if bad := R.unavailable(body.surfaces):
            # 平台现在不可用（缺 Key/未核对/停用）：不建计划，免得显示“启用”到点却失败（回归场景 O3）
            raise HTTPException(
                422, "平台不可用：" + "；".join(f"{b['surface']}（{b['reason']}）" for b in bad)
            )
    with session_scope() as s:
        _subject_or_404(s, sid)
        sc = Schedule(
            subject_id=sid,
            kind=body.kind,
            interval_minutes=body.interval_minutes,
            params={
                "n_queries": body.n_queries,
                "replicates": body.replicates,
                "surfaces": body.surfaces,
                "rotate": body.rotate,
            },
            next_at=datetime.now(UTC) + timedelta(minutes=body.interval_minutes),
        )
        s.add(sc)
        s.flush()
        return {"id": str(sc.id)}


@router.post("/subjects/{sid}/schedules/standard")
def create_standard_schedules(sid: uuid.UUID) -> dict:
    """一键标准节奏（已有同类计划的跳过）：配置的 API 每天轮转 8 题（需 Key）、周复盘每 7 天、
    站点审计每 30 天（有官网才建）。网页端监测不在标准节奏里（账号保护：由负责人按需单独添加）。"""
    from datetime import UTC, datetime, timedelta

    from geo.observations.retest import API_SURFACE
    from geo.platforms import registry as R
    from geo.storage.models import Schedule

    if R.track_of(API_SURFACE) != "api_answer":
        raise HTTPException(422, "GEO_API_SURFACES requires an API surface")
    api_bad = R.unavailable([API_SURFACE])
    api_why = (
        f"{R.specs()[API_SURFACE]['name']} Key 未配置"
        if api_bad and ("Key" in api_bad[0]["reason"] or "KEY" in api_bad[0]["reason"])
        else (api_bad[0]["reason"] if api_bad else "")
    )
    created, skipped = [], []
    with session_scope() as s:
        # Concurrent clicks must see the previous transaction's newly-created schedules.
        sub = s.scalar(select(Subject).where(Subject.id == sid).with_for_update())
        if sub is None:
            raise HTTPException(404, "对象不存在")
        have = s.scalars(select(Schedule).where(Schedule.subject_id == sid)).all()

        def exists(kind: str, api: bool = False) -> bool:
            return any(
                h.kind == kind
                and (not api or API_SURFACE in ((h.params or {}).get("surfaces") or []))
                for h in have
            )

        wanted = [
            (
                "monitor",
                1440,
                {"n_queries": 8, "replicates": 1, "surfaces": [API_SURFACE], "rotate": True},
                True,
            ),
            ("review", 10080, {}, False),
            ("audit", 43200, {}, False),
        ]
        for i, (kind, minutes, params, api) in enumerate(wanted):
            name = {"monitor": "API 监测（轮转）", "review": "周复盘", "audit": "站点审计"}[kind]
            if exists(kind, api):
                why = "已有同类计划"
                if api and api_bad:
                    # 之前（缺 Key 时）建的计划：如实说明它现在不可用，不只说“已有”（回归场景 P6）
                    why += f"，但{api_why}：到点会跳过，配置好后自动生效"
                skipped.append({"kind": kind, "name": name, "reason": why})
                continue
            if api and api_bad:
                skipped.append({"kind": kind, "name": name, "reason": api_why})
                continue
            if kind == "audit" and not sub.website:
                skipped.append({"kind": kind, "name": name, "reason": "没有官网"})
                continue
            s.add(
                Schedule(
                    subject_id=sid,
                    kind=kind,
                    interval_minutes=minutes,
                    params=params,
                    # 错开首次触发：监测 10 分钟后、复盘 1 小时后（先有数据再复盘）、审计 2 小时后
                    next_at=datetime.now(UTC) + timedelta(minutes=(10, 60, 120)[i]),
                )
            )
            created.append({"kind": kind, "name": name, "interval_minutes": minutes})
        s.flush()
    return {"created": created, "skipped": skipped}


@router.patch("/schedules/{sid}")
def toggle_schedule(sid: uuid.UUID, enabled: bool) -> dict:
    from geo.storage.models import Schedule

    with session_scope() as s:
        sc = s.get(Schedule, sid)
        if sc is None:
            raise HTTPException(404)
        sc.enabled = enabled
        return {"ok": True}


@router.get("/subjects/{sid}/report/monthly.md")
def subject_monthly_report(sid: uuid.UUID, days: int = QueryParam(30, ge=7, le=92)):
    """对外月报：各平台可见度（问题族配对对比上期）、竞品对标、信源覆盖与缺口、发布与复测、数据质量、下期计划。"""
    from fastapi.responses import PlainTextResponse

    from geo.reports_monthly import build_monthly_report

    with session_scope() as s:
        return PlainTextResponse(
            build_monthly_report(s, _subject_or_404(s, sid), days),
            media_type="text/markdown; charset=utf-8",
        )


@router.get("/subjects/{sid}/report.md")
def export_report(sid: uuid.UUID):
    from fastapi.responses import PlainTextResponse

    from geo.reports import build_report

    with session_scope() as s:
        return PlainTextResponse(
            build_report(s, _subject_or_404(s, sid)), media_type="text/markdown; charset=utf-8"
        )


@router.post("/runs/{rid}/refill")
def refill_run(rid: uuid.UUID) -> dict:
    from geo.observations.executor import refill_failed, run_all_surfaces

    with session_scope() as s:
        run = s.get(Run, rid, with_for_update=True)
        if run is None:
            raise HTTPException(404)
        if run.purpose == "manual":
            raise HTTPException(409, "真人题单只能在真人提问页登记，不能自动补采")
        if run.status == "running":
            raise HTTPException(409, "本轮正在执行，请等待运行完成")
        from geo.observations.retest import is_pre_publication
        from geo.planning.loop import prepub_claim_valid

        if is_pre_publication(run) and (
            run.status == "cancelled" or not prepub_claim_valid(s, run)
        ):
            raise HTTPException(409, "发布前采样已失效，请检查计划与发布状态")
        n = refill_failed(s, run)
        left = (
            s.query(PlannedSample).filter_by(run_id=rid, status="planned").count()
        )  # 含重启中断后尚未执行的单元
        sid = run.subject_id
        if left:
            run.status = "running"
    if left == 0:
        return {"refilled": 0, "remaining": 0}

    def work():
        with session_scope() as s:
            r = s.get(Run, rid)
            run_all_surfaces(s, r, ModelGateway(), s.get(Subject, sid))

    _spawn(f"run:{rid}", work)
    return {"refilled": n, "remaining": left, "run_id": str(rid)}


# ---------------- 渠道层（地图/点评/外卖/短视频/电商…） ----------------
class ListingIn(BaseModel):
    status: str = "present"  # present | absent | unknown
    url: str | None = None
    name: str | None = None
    address: str | None = None
    phone: str | None = None
    hours: str | None = None
    rating: str | None = None
    review_count: int | None = None
    note: str | None = None


@router.get("/subjects/{sid}/channels")
def channels_overview(sid: uuid.UUID) -> dict:
    from geo.channels.service import overview

    with session_scope() as s:
        sub = s.get(Subject, sid)
        if sub is None:
            raise HTTPException(404)
        return overview(s, sub)


@router.put("/subjects/{sid}/channels/{key}")
def channels_put(sid: uuid.UUID, key: str, body: ListingIn) -> dict:
    from geo.channels.service import upsert_listing

    if body.status not in ("present", "absent", "unknown"):
        raise HTTPException(422, "status")
    with session_scope() as s:
        sub = s.get(Subject, sid)
        if sub is None:
            raise HTTPException(404)
        try:
            # exclude_unset：只有用户显式提供的字段才更新；显式 null 用于清除旧值
            upsert_listing(s, sub, key, **body.model_dump(exclude_unset=True))
        except ValueError:
            raise HTTPException(404, "unknown_channel") from None
    return {"ok": True}


class BizType(BaseModel):
    business_type: str


@router.put("/subjects/{sid}/business-type")
def set_business_type(sid: uuid.UUID, body: BizType) -> dict:
    from geo.channels.registry import load

    if body.business_type not in load()["business_types"]:
        raise HTTPException(422, "business_type")
    with session_scope() as s:
        sub = s.get(Subject, sid)
        if sub is None:
            raise HTTPException(404)
        sub.profile = {**(sub.profile or {}), "business_type": body.business_type}
    return {"ok": True}


@router.get("/runs/{rid}/channel-exposure")
def channel_exposure(rid: uuid.UUID) -> dict:
    from geo.channels.service import exposure
    from geo.storage.models import Run

    with session_scope() as s:
        run = s.get(Run, rid)
        if run is None:
            raise HTTPException(404)
        return exposure(s, rid, s.get(Subject, run.subject_id))


@router.post("/subjects/{sid}/channels/actions")
def channels_actions(sid: uuid.UUID, run_id: uuid.UUID | None = None) -> dict:
    from geo.channels.service import MonitoringRunNotFound, actions_from_channels

    with session_scope() as s:
        sub = s.get(Subject, sid)
        if sub is None:
            raise HTTPException(404)
        try:
            return actions_from_channels(s, sub, run_id)
        except MonitoringRunNotFound as exc:
            raise HTTPException(404, "未找到该对象的常规监测记录") from exc


@router.get("/subjects/{sid}/memory")
def effect_memory(sid: uuid.UUID) -> dict:
    """效果记忆：历史“行动→复测”的配对结果汇总，以及评分里的 L 如何被学习/为何仍是先验。"""
    from geo.learning.memory import memory_summary

    with session_scope() as s:
        _subject_or_404(s, sid)
        return memory_summary(s, sid)


# ---------------- 内容渠道账号与发布守卫 ----------------
class AccountIn(BaseModel):
    channel_key: str
    handle: str
    mode: str = "semi"
    role: str = "secondary"
    verified_entity: bool = False
    weekly_cap: int = 3
    declaration_status: str = "unknown"
    status: str = "active"
    note: str | None = None


@router.get("/subjects/{sid}/channel-accounts")
def list_accounts(sid: uuid.UUID) -> list[dict]:
    from geo.storage.models import ChannelAccount

    with session_scope() as s:
        _subject_or_404(s, sid)
        return [
            {
                "id": str(a.id),
                "channel_key": a.channel_key,
                "handle": a.handle,
                "role": a.role,
                "verified_entity": a.verified_entity,
                "mode": a.mode,
                "status": a.status,
                "weekly_cap": a.weekly_cap,
                "declaration_status": a.declaration_status,
                "note": a.note,
            }
            for a in s.scalars(select(ChannelAccount).where(ChannelAccount.subject_id == sid))
        ]


@router.put("/subjects/{sid}/channel-accounts")
def put_account(sid: uuid.UUID, body: AccountIn) -> dict:
    from geo.channels.registry import load
    from geo.storage.models import ChannelAccount

    if body.channel_key not in load()["channels"]:
        raise HTTPException(422, "unknown_channel")
    if body.role not in ("main", "secondary"):
        raise HTTPException(422, "role 只能是 main 或 secondary")
    if body.mode not in ("api", "semi", "browser") or body.status not in (
        "active",
        "login_required",
        "paused",
    ):
        raise HTTPException(422, "mode/status 不合法")
    if body.declaration_status not in ("required", "not_required", "unknown"):
        raise HTTPException(422, "declaration_status 不合法")
    if not 0 <= body.weekly_cap <= 14:
        raise HTTPException(422, "weekly_cap 需在 0–14")
    with session_scope() as s:
        _subject_or_404(s, sid)
        a = s.scalar(
            select(ChannelAccount).where(
                ChannelAccount.subject_id == sid,
                ChannelAccount.channel_key == body.channel_key,
                ChannelAccount.handle == body.handle,
            )
        )
        if a is None:
            a = ChannelAccount(subject_id=sid, channel_key=body.channel_key, handle=body.handle)
            s.add(a)
        a.role, a.verified_entity = body.role, body.verified_entity
        a.mode, a.status, a.weekly_cap, a.declaration_status, a.note = (
            body.mode,
            body.status,
            body.weekly_cap,
            body.declaration_status,
            body.note,
        )
    return {"ok": True}


@router.get("/content/{cid}/guard")
def content_guard(cid: uuid.UUID, channel_key: str, account_id: uuid.UUID | None = None) -> dict:
    """发布前守卫：返回不满足的原因（空列表＝可发布）和实际检查的账号。
    同一渠道有多个账号时可用 account_id 指定；不指定时优先副账号。"""
    from geo.publish.guard import AccountPickError, account_out, check_publish_allowed, pick_account
    from geo.storage.models import ContentItem, ContentVersion

    with session_scope() as s:
        item = s.get(ContentItem, cid)
        if item is None:
            raise HTTPException(404)
        ver = s.scalar(
            select(ContentVersion)
            .where(ContentVersion.item_id == cid)
            .order_by(ContentVersion.version.desc())
        )
        try:
            acct = pick_account(s, item.subject_id, channel_key, account_id)
        except AccountPickError as e:
            raise HTTPException(422, str(e)) from e
        why = check_publish_allowed(s, item, ver, acct)
        return {"allowed": not why, "reasons": why, "account": account_out(acct)}


@router.post("/content/{cid}/package")
def content_package(cid: uuid.UUID, channel_key: str) -> dict:
    """生成并检查指定渠道的图文包（不发布）。检查不通过会列出问题。"""
    from geo.publish.package import PackageConflict, formats, save_package
    from geo.storage.models import ContentItem

    if channel_key not in formats():
        raise HTTPException(422, f"该渠道没有图文格式配置：{channel_key}")
    with session_scope() as s:
        item = s.get(ContentItem, cid)
        if item is None:
            raise HTTPException(404)
        # 保存最近一次图文包（登记发布时用它回读核对：核对的是实际要发的文字）
        try:
            return save_package(s, ModelGateway(), item, channel_key)
        except PackageConflict as exc:
            raise HTTPException(409, str(exc)) from exc


class MainPosts(BaseModel):
    posts: list[dict]  # [{"title": "...", "text": "摘要或正文"}]


@router.put("/subjects/{sid}/main-posts")
def put_main_posts(sid: uuid.UUID, body: MainPosts) -> dict:
    """登记主账号近期发布的内容（标题+摘要即可），副账号发布前会与之比对，避免复制主账号内容。"""
    with session_scope() as s:
        sub = _subject_or_404(s, sid)
        posts = [
            {"title": str(p.get("title", ""))[:200], "text": str(p.get("text", ""))[:3000]}
            for p in body.posts[:200]
        ]
        sub.profile = {**(sub.profile or {}), "main_account_posts": posts}
    return {"ok": True, "count": len(posts)}


# ---- 闭环：信源归因 → 周计划 → 半自动发布登记 → 自动复测 → 效果记忆 ----


@router.get("/subjects/{sid}/attribution")
def get_attribution(sid: uuid.UUID, surface: str | None = None) -> dict:
    """按问题族的信源归因：平台回答这类问题时展示哪些渠道（最近几次真实采样）。"""
    from geo.planning.attribution import attribution_report

    with session_scope() as s:
        return attribution_report(s, _subject_or_404(s, sid), surface)


@router.get("/subjects/{sid}/retrieval")
def get_retrieval(sid: uuid.UUID) -> dict:
    """检索轨道（先行指标）：客户的问题在官方搜索 API 的候选结果里，我方发布内容/官网排第几；
    以及候选里常见的站点。不是 AI 引用。"""
    from geo.retrieval.search import summary

    with session_scope() as s:
        out = summary(s, _subject_or_404(s, sid))
        out["job"] = _jobs.get(f"retrieval:{sid}")
        return out


@router.post("/subjects/{sid}/retrieval")
def run_retrieval(sid: uuid.UUID) -> dict:
    """立即跑一次检索检查（固定面板每个问题族一条；按次计费，受每日搜索次数上限约束）。"""
    from geo.retrieval.search import available, check_subject

    with session_scope() as s:
        _subject_or_404(s, sid)
    if why := available():
        raise HTTPException(422, f"检索轨道不可用：{why}")
    key = f"retrieval:{sid}"
    if (_jobs.get(key) or {}).get("status") == "running":
        raise HTTPException(409, "检索检查正在进行")

    def work():
        with session_scope() as s:
            return check_subject(s, _subject_or_404(s, sid))

    _spawn(key, work)
    return {"job": key}


class PlanIn(BaseModel):
    max_items: int | None = Field(default=None, ge=1, le=30)


@router.post("/subjects/{sid}/plan")
def make_content_plan(sid: uuid.UUID, body: PlanIn | None = None) -> dict:
    """生成本周精准发布计划（同周重新生成会替换旧计划；同输入同结果）。"""
    from datetime import UTC, timedelta

    from geo.planning.service import generate_plan, latest_plan, lock_plan, plan_out, week_of

    with session_scope() as s:
        sub = _subject_or_404(s, sid)
        lock_plan(s, sub)
        cur = latest_plan(s, sid)
        if (  # 并发/重复点击：几秒前刚生成的同周计划直接返回（同输入同结果），不再建一份
            cur is not None
            and cur.week == week_of()
            and cur.created_at
            and datetime.now(UTC) - cur.created_at < timedelta(seconds=10)
            and (cur.basis or {}).get("max_items") == (body.max_items if body else None)
        ):
            return plan_out(cur)
        try:
            cp = generate_plan(s, sub, max_items=(body.max_items if body else None))
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return plan_out(cp)


@router.get("/subjects/{sid}/plan")
def get_content_plan(sid: uuid.UUID) -> dict:
    from geo.planning.service import latest_plan, plan_out, plan_stale_reason

    with session_scope() as s:
        sub = _subject_or_404(s, sid)
        cp = latest_plan(s, sid)
        stale = plan_stale_reason(s, sub, cp)
        return {"plan": plan_out(cp), "stale": stale}


class ManualPubIn(BaseModel):
    channel_key: str
    url: str = Field(max_length=500)
    title: str | None = Field(default=None, max_length=300)  # 实际发布的标题（用图文包的标题）
    body: str | None = Field(
        default=None, max_length=20000
    )  # 选填，须与已审核正文一致，节选至少 16 字
    ai_label_applied: bool = False  # 是否已按平台功能标注 AI 生成
    account_id: uuid.UUID | None = None  # 同一渠道有多个副账号时指定用的是哪个
    published_at: datetime | None = None  # 实际发布时间（补录旧内容时填；留空=现在）


@router.post("/content/{cid}/manual-publication")
def register_manual_pub(cid: uuid.UUID, body: ManualPubIn) -> dict:
    """半自动发布登记：真人在副账号发布后登记链接；系统未登录回读核对，通过才安排复测。"""
    from geo.publish.manual import ManualPublishError, register_manual_publication
    from geo.storage.models import ContentItem

    with session_scope() as s:
        it = s.get(ContentItem, cid)
        if it is None:
            raise HTTPException(404)
        try:
            pub = register_manual_publication(
                s,
                it,
                body.channel_key,
                body.url.strip(),
                body.title,
                body.body,
                body.ai_label_applied,
                account_id=body.account_id,
                published_at=body.published_at,
            )
        except ManualPublishError as e:
            raise HTTPException(422, str(e)) from e
        return _pub_out(s, pub)


@router.post("/publications/{pid}/recheck")
def recheck_publication(pid: uuid.UUID) -> dict:
    from geo.publish.manual import recheck
    from geo.storage.models import Publication

    with session_scope() as s:
        pub = s.get(Publication, pid)
        if pub is None or not pub.remote_url:
            raise HTTPException(404)
        if (pub.declaration or {}).get("mode") not in ("semi", "agent"):
            raise HTTPException(409, "只有半自动登记/Agent 发布的记录用这个接口重新核对")
        return _pub_out(s, recheck(s, pub))


def _pub_out(s, pub) -> dict:
    from geo.storage.models import Retest

    d = pub.declaration or {}
    rts = s.scalars(select(Retest).where(Retest.publication_id == pub.id)).all()
    return {
        "id": str(pub.id),
        "channel": pub.target_key,
        "url": pub.remote_url,
        "remote_state": pub.remote_state,
        "verification": pub.verification,
        "readback": d.get("readback"),
        "guard_violations": d.get("guard_violations", []),
        "retests": [
            {
                "kind": r.kind,
                "due_at": r.due_at.isoformat() if r.due_at else None,
                "status": r.status,
            }
            for r in rts
        ],
        "note": "已发布≠已收录≠已被 AI 引用；回读通过才安排复测。",
    }


@router.get("/subjects/{sid}/loop")
def loop_status(sid: uuid.UUID) -> dict:
    """闭环状态：每个发布的复测进度与配对结果（处理组 vs 对照组）。"""
    from geo.learning.history import timeline

    with session_scope() as s:
        _subject_or_404(s, sid)
        return {
            "retests": timeline(s, sid),
            "note": "同平台、同版本、同配置的有效结果配对。只有通过检查的主观察期记录进入学习，变化差仅作描述。",
        }


@router.get("/subjects/{sid}/trends")
def subject_trends(sid: uuid.UUID, limit: int = 20, surface: str | None = None) -> dict:
    """多轮趋势：只用**固定面板**（24 个固定问题，跨轮可比；探索位每轮会变），每个点带样本数与区间。
    不同轮次抽到的问题数可能不同；样本太少（可判读 <5）的点标注 too_few，不据此下结论。
    一条线只画一个平台（不同平台不是同一总体）：未指定时取样本最多的平台。"""
    from geo.channels.service import exposure_for_records

    with session_scope() as s:
        sub = _subject_or_404(s, sid)
        runs = list(
            s.scalars(
                select(Run)
                .where(
                    Run.subject_id == sid,
                    Run.data_origin == "live",
                    Run.purpose.notin_(("retest", "retest_base")),
                    Run.status.in_(["done", "partial"]),
                )
                .order_by(Run.created_at.desc())
                .limit(min(max(limit, 1), 60))
            )
        )[::-1]
        per_run = [(run, [r for r in sample_records(s, run) if r.panel == "fixed"]) for run in runs]
        counts: dict[str, int] = {}
        for _, recs in per_run:
            for r in recs:
                counts[r.surface_key] = counts.get(r.surface_key, 0) + 1
        chosen = surface if surface in counts else max(counts, key=counts.get, default=None)
        points = []
        for run, recs in per_run:
            recs = [r for r in recs if r.surface_key == chosen]
            if not recs:
                continue
            ms = [
                _metric_dict(non_brand_mention_rate(recs)),
                _metric_dict(non_brand_recommendation_rate(recs, "all")),
                _metric_dict(citation_coverage_rate(recs)),
            ]
            for m in ms:
                m["too_few"] = (m.get("known_n") or 0) < 5
            ex = exposure_for_records(run.id, sub, recs)
            points.append(
                {
                    "run_id": str(run.id),
                    "date": run.created_at.isoformat() if run.created_at else None,
                    "purpose": run.purpose,
                    "n_queries": len({r.query_id for r in recs}),
                    "n_families": len({r.family_id for r in recs}),
                    "metrics": ms,
                    "channels": [
                        {
                            "channel": c["channel"],
                            "name": c["name"],
                            "answer_share": c["answer_share"],
                        }
                        for c in ex["channels"][:6]
                        if c["answers"]
                    ],
                    "channel_answers_checked": ex["answers_checked"],
                }
            )
        return {
            "points": points,
            "surface": chosen,
            "surfaces": [
                {"key": k, "samples": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])
            ],
            "note": "只用固定面板、一次只看一个平台；每点的问题数可能不同。同族重复时按问题族重采样，样本少时区间覆盖率可能不足。"
            "两点之间的差异不等于发布的效果——发布效果看“发布计划”页的处理组/对照组对比。",
        }


# ---------------- 素材库（图文内容用的真实图片） ----------------
class MediaIn(BaseModel):
    filename: str = ""
    data_b64: str
    caption: str = Field(default="", max_length=300)
    use: str | None = None


class MediaPatch(BaseModel):
    caption: str | None = Field(default=None, max_length=300)
    use: str | None = None
    status: Literal["active", "hidden"] | None = None


@router.get("/subjects/{sid}/media")
def list_media(sid: uuid.UUID) -> list[dict]:
    from geo.content.media import asset_out, assets

    with session_scope() as s:
        _subject_or_404(s, sid)
        return [asset_out(a) for a in assets(s, sid, active_only=False)]


_uploads = APIRouter(route_class=ImageUploadRoute)


@_uploads.post("/subjects/{sid}/media")
def upload_media(sid: uuid.UUID, body: MediaIn) -> dict:
    """负责人上传真实图片（base64）。只收真实素材；说明（caption）写清图里是什么，起草时据此选图。"""
    from geo.content.media import asset_out, store

    data = image_bytes(body.data_b64)
    with session_scope() as s:
        sub = _subject_or_404(s, sid)
        a, why = store(s, sub, data, "owner_upload", body.caption or body.filename, body.use)
        if a is None:
            raise HTTPException(
                422,
                {
                    "too_small": "图片太小（宽高至少 320 像素）",
                    "too_large": "图片超过 12MB",
                    "not_image": "无法识别的图片格式",
                }.get(why, why),
            )
        return {"result": why, **asset_out(a)}


router.include_router(_uploads)


@router.post("/subjects/{sid}/media/collect-site")
def collect_media(sid: uuid.UUID) -> dict:
    """从官网收自有图片（只读抓取，不改官网）。"""
    from geo.content.media import collect_site_images
    from geo.knowledge.site_reader import read_site

    with session_scope() as s:
        sub = _subject_or_404(s, sid)
        if not sub.website:
            raise HTTPException(409, "对象没有官网，无法从官网收图；请上传图片")
        return collect_site_images(s, sub, read_site(sub.website, max_pages=12))


@router.patch("/media/{mid}")
def patch_media(mid: uuid.UUID, body: MediaPatch) -> dict:
    from geo.content.media import USES, asset_out
    from geo.storage.models import MediaAsset

    with session_scope() as s:
        a = s.get(MediaAsset, mid)
        if a is None:
            raise HTTPException(404)
        if body.use is not None and body.use not in USES:
            raise HTTPException(422, f"use 只能是 {', '.join(USES)}")
        for k in ("caption", "use", "status"):
            v = getattr(body, k)
            if v is not None:
                setattr(a, k, v)
        return asset_out(a)


media_files = APIRouter(prefix="/api")


@media_files.get("/media/{mid}/file")
def media_file(mid: uuid.UUID, request: Request):
    """仅接受请求头认证，令牌不经过图片 URL。"""
    from fastapi.responses import FileResponse

    from geo.api.app_auth import auth
    from geo.content.media import file_of
    from geo.storage.models import MediaAsset

    auth(request, request.headers.get("x-token"))
    with session_scope() as s:
        a = s.get(MediaAsset, mid)
        if a is None:
            raise HTTPException(404)
        try:
            path = file_of(a)
        except FileNotFoundError as exc:
            raise HTTPException(404) from exc
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(
            path,
            media_type=a.content_type,
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )


# ---------------- 平台来源画像（各 AI 平台靠哪些渠道回答 → 我们缺席的渠道 → 行动） ----------------
@router.get("/subjects/{sid}/source-profile")
def source_profile(sid: uuid.UUID) -> dict:
    from geo.planning.sources import profile

    with session_scope() as s:
        return profile(s, _subject_or_404(s, sid))


@router.post("/subjects/{sid}/source-profile/actions")
def source_profile_actions(sid: uuid.UUID) -> dict:
    from geo.planning.sources import actions_from_profile

    with session_scope() as s:
        return actions_from_profile(s, _subject_or_404(s, sid))


# ---------------- 条目资料包（认领地图/目录/百科条目时照填的标准写法 + 文案） ----------------
@router.get("/subjects/{sid}/listing-kit")
def listing_kit_get(sid: uuid.UUID) -> dict:
    from geo.channels.listing_kit import kit

    with session_scope() as s:
        out = kit(s, _subject_or_404(s, sid))
    out["job"] = _jobs.get(f"listing-kit:{sid}")
    return out


@router.post("/subjects/{sid}/listing-kit/copy")
def listing_kit_copy(sid: uuid.UUID) -> dict:
    """生成/重写条目文案（模型写 + 价格/联系方式/绝对化/数字/定性陈述核对），后台执行。"""
    from geo.channels.listing_kit import generate_copy

    with session_scope() as s:
        _subject_or_404(s, sid)
    key = f"listing-kit:{sid}"
    if (_jobs.get(key) or {}).get("status") == "running":
        return {"job": _jobs[key]}

    def job():
        with session_scope() as s:
            generate_copy(s, s.get(Subject, sid))

    _spawn(key, job)
    return {"job": _jobs[key]}


# ---------------- Agent 浏览器发布（真人只登录/处理验证；写入开关由负责人在 targets.yaml 设置） ----------------
@router.get("/agent-publish/channels")
def agent_publish_channels() -> dict:
    from geo.publish import agent as A

    out = {}
    for ch, sp in (A.config().get("channels") or {}).items():
        try:
            t = A.target_for(ch)
            tw = {
                "target": t.key,
                "environment": t.environment,
                "write_enabled": t.environment == "test" or t.production_write_enabled,
                "submit_enabled": A._submit_enabled(t),
            }
        except Exception:  # noqa: BLE001
            tw = {"target": None, "write_enabled": False, "submit_enabled": False}
        out[ch] = {"verified": sp.get("verified") is True, "editor_url": sp.get("editor_url"), **tw}
    return out


class AgentPubIn(BaseModel):
    preview: str | None = Field(None, max_length=80)
    channel_key: str
    account_id: uuid.UUID | None = None
    # 发布前基线还在采样时默认先不发（几分钟）。确实要现在发：传 true，复测只能拿发布后参照，仅供诊断。
    skip_baseline_wait: bool = False


class AbandonAttempt(BaseModel):
    channel_key: str
    operation_id: uuid.UUID


def _publish_accounts(s, item, channel, *, login=False):
    from geo.storage.models import ChannelAccount

    return list(
        s.scalars(
            select(ChannelAccount)
            .where(
                ChannelAccount.subject_id == item.subject_id,
                ChannelAccount.channel_key == channel,
                ChannelAccount.role == "secondary",
                ChannelAccount.status.in_(("active", "login_required") if login else ("active",)),
            )
            .order_by(ChannelAccount.created_at, ChannelAccount.id)
        )
    )


def _select_publish_account(s, it, channel, requested, *, login=False):
    choices = _publish_accounts(s, it, channel, login=login)
    if requested is not None and any(a.id == requested for a in choices):
        return requested
    if requested is not None or not choices:
        raise HTTPException(422, "请核对该对象和渠道的可用副账号")
    if len(choices) != 1:
        raise HTTPException(409, "该渠道有多个副账号，请明确选择本次账号")
    return choices[0].id


def _agent_key(cid, ch) -> str:
    return f"agent-publish:{cid}:{ch}"


@router.post("/content/{cid}/agent-publish")
def agent_publish_start(cid: uuid.UUID, body: AgentPubIn) -> dict:
    """开始（或在真人处理完验证后继续）Agent 发布；浏览器操作在后台执行，用 GET 查看进度。"""
    from geo.publish import agent as A
    from geo.publish.targets import WriteRefused
    from geo.storage.models import ContentItem

    key = _agent_key(cid, body.channel_key)
    if (_jobs.get(key) or {}).get("status") == "running":
        raise HTTPException(409, "该内容在这个渠道的 Agent 发布正在进行")
    with session_scope() as s:  # 先在前台做不需要浏览器的检查，失败直接告诉用户
        it = s.get(ContentItem, cid)
        if it is None:
            raise HTTPException(404)
        try:
            A.spec_for(body.channel_key)
            t = A.target_for(body.channel_key)
            from geo.publish.targets import assert_writable

            assert_writable(t)
            selected_id = _select_publish_account(s, it, body.channel_key, body.account_id)
            identity = A.expected_identity(s, it, body.channel_key, account_id=selected_id)
            if not body.account_id or body.preview != identity:
                raise HTTPException(409, "预览已变化，请刷新并重新核对图文包、账号和发布模式")
        except (A.AgentPublishError, WriteRefused) as e:
            raise HTTPException(422, _agent_msg(str(e))) from e
        from geo.storage.models import Publication

        started = s.scalar(
            select(Publication).where(
                Publication.item_id == cid, Publication.target_key == body.channel_key
            )
        )  # 已开始的发布（如等真人验证后继续）不拦
        fresh = started is None or A.abandoned_placeholder(s, started)
        wait = (
            not body.skip_baseline_wait
            and fresh
            and A._submit_enabled(t)
            and _prepub_wait(s, it, body.channel_key)
        )
        s.commit()  # 刚建的发布前基线要留下（下面抛 409 会回滚本会话）
        if wait:
            raise HTTPException(
                409,
                "发布前基线还在采样（API 轨道，通常几分钟）。等它采完再发布，7 天后的复测才能进入效果记忆；"
                "确实要现在发，选“不等基线直接发布”（复测仅供诊断）。",
            )

    def run():
        with session_scope() as s:
            r = A.agent_publish(
                s,
                s.get(ContentItem, cid),
                body.channel_key,
                account_id=selected_id,
                expected_identity=identity,
            )
            from geo.jobs import product_jobs as PJ

            PJ.set_job_result(key, r)

    _spawn(key, run)
    return {"job": key}


def _prepub_wait(s, item, channel) -> bool:
    """可发布内容还没有发布前基线就先建一个（调度线程几分钟内采完）；还在采样时返回 True。"""
    from geo.planning.loop import (
        ensure_prepub_for_item,
        prepub_baseline_state,
        prepub_worker_enabled,
    )
    from geo.storage.models import Action

    if not prepub_worker_enabled() or item.status != "ready" or item.action_id is None:
        return False
    action = s.get(Action, item.action_id)
    if action is None or action.subject_id != item.subject_id or action.target != channel:
        return False
    ensure_prepub_for_item(s, item)
    return prepub_baseline_state(s, action, item=item) == "sampling"


def _agent_msg(e: str) -> str:
    from geo.jobs.errors import hint_for

    if e.startswith("production_write_disabled"):
        return "该渠道的 Agent 发布写入开关未开启（负责人在 config/targets.yaml 设置 production_write_enabled）；现在请用半自动发布"
    if e.startswith("no_target"):
        return "该渠道没有配置 Agent 发布目标；请用半自动发布"
    if e.startswith("guard："):
        return "发布守卫未通过：" + e.removeprefix("guard：")
    if e.startswith("attempt_changed"):
        return "尝试已更新，请刷新后核对"
    return hint_for(e) or "发布状态发生变化，请刷新后核对账号、声明和当前尝试"


@router.post("/content/{cid}/agent-publish/abandon")
def agent_publish_abandon(cid: uuid.UUID, body: AbandonAttempt) -> dict:
    """真人核对窗口后，放弃一次还没点发布/存草稿的尝试；点过的只能核对，不能放弃。"""
    from geo.publish import agent as A
    from geo.storage.models import ContentItem

    if (_jobs.get(_agent_key(cid, body.channel_key)) or {}).get("status") == "running":
        raise HTTPException(409, "该内容在这个渠道的 Agent 发布正在进行")
    with session_scope() as s:
        it = s.get(ContentItem, cid)
        if it is None:
            raise HTTPException(404)
        try:
            return A.abandon_attempt(s, it, body.channel_key, operation_id=body.operation_id)
        except A.AgentPublishError as e:
            raise HTTPException(409, _agent_msg(str(e))) from e


@router.get("/content/{cid}/agent-publish")
def agent_publish_status(
    cid: uuid.UUID, channel_key: str, review_account: uuid.UUID | None = None
) -> dict:
    from geo.publish import agent as A
    from geo.publish.targets import WriteRefused
    from geo.storage.models import ContentItem, Publication

    job = _jobs.get(_agent_key(cid, channel_key)) or {}
    with session_scope() as s:
        item = s.get(ContentItem, cid)
        if item is None:
            raise HTTPException(404)
        pub = s.scalar(
            select(Publication).where(
                Publication.item_id == cid, Publication.target_key == channel_key
            )
        )
        op = A._latest_op(s, pub) if pub else None
        choices = _publish_accounts(s, item, channel_key, login=True)
        previews = {}
        for account in choices:
            if account.status != "active" or job.get("status") == "running":
                continue
            try:
                previews[str(account.id)] = A.approval(
                    s, item, channel_key, account.id, review=review_account == account.id
                )
            except (A.AgentPublishError, WriteRefused) as exc:
                previews[str(account.id)] = {"error": _agent_msg(str(exc))}
        return {
            "job": {k: v for k, v in job.items()},
            "previews": previews,
            "accounts": [
                {"id": str(a.id), "handle": a.handle, "mode": a.mode, "status": a.status}
                for a in choices
            ],
            "operation": (
                {
                    "id": str(op.id),
                    "status": op.status,
                    "phase": op.phase,
                    "last": (op.result or {}).get("last"),
                    "reason": (op.result or {}).get("reason"),
                    "steps": (op.result or {}).get("steps"),
                    # 停下时的形状信息（哪一项、长度/张数），不含表单内容
                    "draft_parts": (op.result or {}).get("draft_parts"),
                    "mismatch": (op.result or {}).get("mismatch"),
                    "expected": op.expected_outcome,
                }
                if op
                else None
            ),
            "publication": _pub_out(s, pub) if pub and pub.remote_url else None,
        }


@router.post("/content/{cid}/agent-publish/login-window")
def agent_publish_login_window(cid: uuid.UUID, body: AgentPubIn) -> dict:
    """打开该副账号专用的浏览器窗口到创作后台，真人在里面登录一次（之后保持登录）。系统不代为登录。"""
    from geo.publish import agent as A
    from geo.publish.guard import AccountPickError, pick_account
    from geo.runners import browser as browser_runner
    from geo.storage.models import ContentItem

    with session_scope() as s:
        it = s.get(ContentItem, cid)
        if it is None:
            raise HTTPException(404)
        try:
            sp = A.spec_for(body.channel_key)
            selected_id = _select_publish_account(
                s, it, body.channel_key, body.account_id, login=True
            )
            acc = pick_account(s, it.subject_id, body.channel_key, selected_id)
        except (A.AgentPublishError, AccountPickError) as e:
            raise HTTPException(422, str(e)) from e
        if acc is None or acc.role != "secondary":
            raise HTTPException(422, "该渠道没有登记副账号")
        prof = A.profile_for(body.channel_key, acc)
    try:
        with A.profile_guard(prof):
            sess = browser_runner.get_session(prof)
            return {"profile": prof, "tabs": sess.open_tabs([sp["editor_url"]])}
    except A.AgentPublishError as exc:
        raise HTTPException(409, "该副账号的浏览器暂不可用，请等待发布核对完成") from exc
