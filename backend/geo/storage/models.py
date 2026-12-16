"""持久模型（3.5）：task 是唯一业务状态来源；task_step 与状态更新同事务提交。"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, validates


class TaskStatus(enum.StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    RETRY_WAIT = "retry_wait"
    PAUSED = "paused"
    WAITING_USER = "waiting_user"
    WAITING_EXTERNAL = "waiting_external"
    VERIFYING = "verifying"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL = {TaskStatus.SUCCEEDED, TaskStatus.PARTIAL, TaskStatus.FAILED, TaskStatus.CANCELLED}


class Base(DeclarativeBase):
    pass


def _id() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def _now() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class Task(Base):
    __tablename__ = "task"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )  # S1 演示可空
    goal: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default=TaskStatus.QUEUED, index=True)
    status_reason: Mapped[str | None] = mapped_column(Text)
    spec: Mapped[dict] = mapped_column(JSONB, default=dict)  # 目标、允许写入目标、资源档
    result: Mapped[dict | None] = mapped_column(JSONB)
    run_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_owner: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, default=0)  # 乐观版本检查
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TaskExecution(Base):
    __tablename__ = "task_execution"
    id: Mapped[uuid.UUID] = _id()
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("task.id"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32), default="running")
    stop_reason: Mapped[str | None] = mapped_column(String(64))
    usage: Mapped[dict] = mapped_column(JSONB, default=dict)  # steps / tokens / cost
    checkpoint: Mapped[dict | None] = mapped_column(
        JSONB
    )  # 目标、下一步、会话、当前 URL、未核对操作
    started_at: Mapped[datetime] = _now()
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("task_id", "attempt"),)

    @validates("stop_reason")
    def _short_stop_reason(self, _key: str, reason: str | None) -> str | None:
        # task.status_reason 保留详细原因。执行记录的 varchar(64) 溢出会回滚整个状态变更。
        return reason[:64] if reason is not None else None


class TaskStep(Base):
    __tablename__ = "task_step"
    id: Mapped[uuid.UUID] = _id()
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("task.id"), index=True)
    execution_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("task_execution.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(32))  # model | tool | note
    summary: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)  # 摘要与结果引用，不放凭据
    created_at: Mapped[datetime] = _now()
    __table_args__ = (UniqueConstraint("execution_id", "seq"),)


class OperationRecord(Base):
    """外部副作用先记录再执行（10.5）；status 不明时先核对。"""

    __tablename__ = "operation_record"
    id: Mapped[uuid.UUID] = _id()
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("task.id"), index=True)
    execution_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("task_execution.id"))
    tool: Mapped[str] = mapped_column(String(64))
    target: Mapped[str | None] = mapped_column(String(256))
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    status: Mapped[str] = mapped_column(
        String(32)
    )  # planned | succeeded | needs_verification | ...
    request_summary: Mapped[dict] = mapped_column(JSONB, default=dict)
    result: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _now()


class Subject(Base):
    """推广对象：企业、门店、产品、服务（S2 起业务任务绑定 subject_id）。"""

    __tablename__ = "subject"
    id: Mapped[uuid.UUID] = _id()
    name: Mapped[str] = mapped_column(String(128), unique=True)
    kind: Mapped[str] = mapped_column(String(32), default="business")
    website: Mapped[str | None] = mapped_column(String(256))
    region: Mapped[str | None] = mapped_column(String(64))
    profile: Mapped[dict] = mapped_column(JSONB, default=dict)
    parent_subject_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("subject.id"))
    created_at: Mapped[datetime] = _now()


class KnowledgeItem(Base):
    """业务知识（5.1）：对象、内容、来源、更新时间、适用时间。不设审批状态。
    被新版本取代的条目用 superseded_by 指向新条目，历史保留。"""

    __tablename__ = "knowledge_item"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    category: Mapped[str] = mapped_column(
        String(32), index=True
    )  # service/product/region/contact/hours/price/case/qualification/audience/other
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text)
    source_type: Mapped[str] = mapped_column(
        String(32)
    )  # website | staff_import | user_correction | agent
    source_ref: Mapped[str | None] = mapped_column(String(512))  # URL 或文件名
    source_quote: Mapped[str | None] = mapped_column(Text)  # 来源原文片段，供核对
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class QueryFamily(Base):
    """问题族：同一需求的不同表达（6.2）。统计时按问题族计数，不按条数。"""

    __tablename__ = "query_family"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    label: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = _now()


class Query(Base):
    """一条问题（身份稳定，文本版本在 PromptRevision）。"""

    __tablename__ = "query"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    family_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("query_family.id"), index=True)
    keyword: Mapped[str] = mapped_column(String(200))
    intent: Mapped[str] = mapped_column(String(32))
    recommendation_eligible: Mapped[bool]  # 提问前确定，随版本保存（6.4）
    region: Mapped[str | None] = mapped_column(String(64))
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = _now()


class PromptRevision(Base):
    """实际发给平台的原文与版本；改文本即新版本，旧运行保留旧版本。"""

    __tablename__ = "prompt_revision"
    id: Mapped[uuid.UUID] = _id()
    query_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("query.id"), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    prompt: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String(32))
    priority: Mapped[float | None]
    factors: Mapped[dict] = mapped_column(JSONB, default=dict)
    algo_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = _now()
    __table_args__ = (UniqueConstraint("query_id", "revision"),)


class QuerySet(Base):
    """某一时刻的推荐快照：固定面板 + 探索面板，带版本号。"""

    __tablename__ = "query_set"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    __table_args__ = (UniqueConstraint("subject_id", "version"),)


class QuerySetItem(Base):
    __tablename__ = "query_set_item"
    id: Mapped[uuid.UUID] = _id()
    query_set_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("query_set.id"), index=True)
    prompt_revision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompt_revision.id"))
    panel: Mapped[str] = mapped_column(String(16))  # fixed | exploration
    position: Mapped[int] = mapped_column(Integer)


class Surface(Base):
    """实际产品入口（如千问网页版）。轨道 consumer/api_answer/retrieval/first_party 分开（7.1）。"""

    __tablename__ = "surface"
    id: Mapped[uuid.UUID] = _id()
    key: Mapped[str] = mapped_column(String(64), unique=True)  # qwen_web, deepseek_web ...
    name: Mapped[str] = mapped_column(String(128))
    track: Mapped[str] = mapped_column(String(16), default="consumer")
    status: Mapped[str] = mapped_column(
        String(32), default="login_required"
    )  # ready/login_required/...
    capabilities: Mapped[dict] = mapped_column(JSONB, default=dict)


class Connection(Base):
    """稳定的账号身份 + 入口。换实际账号必须新建 connection；匿名也是明确的连接记录（7.4）。"""

    __tablename__ = "connection"
    id: Mapped[uuid.UUID] = _id()
    surface_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("surface.id"), index=True)
    account_label: Mapped[str] = mapped_column(String(128))  # 账号显示名或 anonymous，不存凭据
    login_mode: Mapped[str] = mapped_column(String(32), default="business_account")
    profile: Mapped[str | None] = mapped_column(
        String(64)
    )  # 浏览器 profile 名（引用，不含 Cookie）
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("surface_id", "account_label"),)


class StandardConfig(Base):
    """带版本的标准观测配置（7.2）。"""

    __tablename__ = "standard_config"
    id: Mapped[uuid.UUID] = _id()
    surface_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("surface.id"), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    config: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = _now()
    __table_args__ = (UniqueConstraint("surface_id", "revision"),)


class Run(Base):
    __tablename__ = "run"
    __table_args__ = (Index("ix_run_subject_created", "subject_id", "created_at"),)
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"))
    query_set_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("query_set.id"))
    purpose: Mapped[str] = mapped_column(String(16))  # acceptance | operations | experiment
    data_origin: Mapped[str] = mapped_column(String(16), default="live")  # live | fixture
    replicates: Mapped[int] = mapped_column(Integer, default=1)
    snapshot: Mapped[dict] = mapped_column(
        JSONB, default=dict
    )  # 问题版本、意图资格、面板、配置版本
    status: Mapped[str] = mapped_column(String(16), default="planned")
    created_at: Mapped[datetime] = _now()


class PlannedSample(Base):
    """计划样本单元：统计分母的基本单位。技术重试在 SampleAttempt，不增加分母。"""

    __tablename__ = "planned_sample"
    id: Mapped[uuid.UUID] = _id()
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("run.id"), index=True)
    prompt_revision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompt_revision.id"))
    surface_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("surface.id"))
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("connection.id"))
    standard_config_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("standard_config.id"))
    replicate_index: Mapped[int] = mapped_column(Integer)
    panel: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="planned")  # planned|done|failed
    __table_args__ = (
        UniqueConstraint(
            "run_id",
            "prompt_revision_id",
            "surface_id",
            "connection_id",
            "standard_config_id",
            "replicate_index",
            name="uq_sample_key",
        ),
    )


class SampleAttempt(Base):
    """一次技术尝试；同一单元只确认一个有效结果（is_valid），失败与重试保留。"""

    __tablename__ = "sample_attempt"
    id: Mapped[uuid.UUID] = _id()
    planned_sample_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("planned_sample.id"), index=True
    )
    attempt_no: Mapped[int] = mapped_column(Integer)
    acquisition_status: Mapped[str] = mapped_column(String(16))  # complete | partial | failed
    response_kind: Mapped[str | None] = mapped_column(String(32))
    turn_finished: Mapped[bool | None]
    text_complete: Mapped[bool | None]
    citations_complete: Mapped[bool | None]
    protocol_match: Mapped[str | None] = mapped_column(String(16))
    requested_config: Mapped[dict] = mapped_column(JSONB, default=dict)
    observed_config: Mapped[dict] = mapped_column(JSONB, default=dict)
    answer_text: Mapped[str | None] = mapped_column(Text)
    citations: Mapped[list] = mapped_column(JSONB, default=list)  # displayed_citation 列表
    evidence_refs: Mapped[list] = mapped_column(JSONB, default=list)
    judgment: Mapped[dict | None] = mapped_column(JSONB)  # 判读结果（含证据片段、judge_version）
    error: Mapped[str | None] = mapped_column(Text)
    is_valid: Mapped[bool] = mapped_column(default=False)
    started_at: Mapped[datetime] = _now()
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("planned_sample_id", "attempt_no"),)


class Action(Base):
    """优化行动（9.5）：证据、判断、目标、步骤、完成条件、评分。同一指纹只有一条，重复发现更新证据与紧迫性。"""

    __tablename__ = "action"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(32), unique=True)
    kind: Mapped[str] = mapped_column(String(32))
    target: Mapped[str] = mapped_column(String(512))
    cluster: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(300))
    observation: Mapped[str] = mapped_column(Text)  # 观察到了什么
    judgment: Mapped[str] = mapped_column(
        Text
    )  # 最可能的问题；confirmed | hypothesis 在 judgment_status
    judgment_status: Mapped[str] = mapped_column(String(16), default="hypothesis")
    steps: Mapped[list] = mapped_column(JSONB, default=list)  # 执行步骤
    done_criteria: Mapped[str] = mapped_column(Text)  # 怎么判断完成/有效
    evidence: Mapped[list] = mapped_column(JSONB, default=list)
    factors: Mapped[dict] = mapped_column(JSONB, default=dict)  # B G C U L
    score: Mapped[float] = mapped_column(default=0.0)
    effort: Mapped[dict] = mapped_column(JSONB, default=dict)  # minutes / E / estimated
    status: Mapped[str] = mapped_column(
        String(16), default="open"
    )  # open | in_progress | done | dismissed | superseded（旧计划归档，自动；用户不可手动设）
    seen_count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen: Mapped[datetime] = _now()
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SiteAudit(Base):
    """一次站点审计快照：抓取页面摘要 + 带证据的发现。"""

    __tablename__ = "site_audit"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    root: Mapped[str] = mapped_column(String(256))
    audit_version: Mapped[str] = mapped_column(String(32))
    pages: Mapped[list] = mapped_column(JSONB, default=list)
    findings: Mapped[list] = mapped_column(JSONB, default=list)
    sitemap_urls: Mapped[int] = mapped_column(Integer, default=0)
    diag: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = _now()


class ContentItem(Base):
    """内容任务：由行动或员工布置产生，带 ContentBrief；正文按版本保存。"""

    __tablename__ = "content_item"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    action_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("action.id"))
    kind: Mapped[str] = mapped_column(
        String(32), default="faq"
    )  # service_page | faq | article | ...
    brief: Mapped[dict] = mapped_column(
        JSONB, default=dict
    )  # audience/purpose/channel/target_question/added_value/source_refs
    current_version: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="draft")
    created_at: Mapped[datetime] = _now()


class ContentVersion(Base):
    __tablename__ = "content_version"
    __table_args__ = (UniqueConstraint("item_id", "version", name="uq_content_version"),)
    id: Mapped[uuid.UUID] = _id()
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("content_item.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(300))
    body_html: Mapped[str] = mapped_column(Text)
    meta_description: Mapped[str] = mapped_column(String(400), default="")
    claims: Mapped[list] = mapped_column(
        JSONB, default=list
    )  # 关键主张及依据（knowledge_item id + 原文引用）
    check_report: Mapped[dict] = mapped_column(JSONB, default=dict)
    content_origin: Mapped[str] = mapped_column(String(16), default="ai_generated")
    created_at: Mapped[datetime] = _now()


class Publication(Base):
    """远端发布状态（与 task 状态分开，10.5）。"""

    __tablename__ = "publication"
    __table_args__ = (UniqueConstraint("item_id", "target_key", name="uq_publication_target"),)
    id: Mapped[uuid.UUID] = _id()
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("content_item.id"), index=True)
    target_key: Mapped[str] = mapped_column(String(64))
    slug: Mapped[str] = mapped_column(String(200))
    remote_id: Mapped[str | None] = mapped_column(String(128))
    remote_url: Mapped[str | None] = mapped_column(String(512))
    remote_state: Mapped[str] = mapped_column(String(16), default="not_created")
    verification: Mapped[str] = mapped_column(String(16), default="pending")
    published_version: Mapped[int | None] = mapped_column(Integer)
    declaration: Mapped[dict] = mapped_column(JSONB, default=dict)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = _now()


class PublishOperation(Base):
    """远端变更前先记录意图；完成后补实际远端 ID/结果。进程中断后据此核对，不重复创建。"""

    __tablename__ = "publish_operation"
    id: Mapped[uuid.UUID] = _id()
    publication_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("publication.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # create | update | publish | unpublish
    phase: Mapped[str] = mapped_column(String(16), default="prepare")
    target_version: Mapped[int] = mapped_column(Integer)
    expected_outcome: Mapped[dict] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(
        String(16), default="intent"
    )  # intent | done | failed | unknown
    result: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = _now()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Retest(Base):
    """复测链：原问题 → 行动 → 内容/改动 → 远端结果 → 复测。立即小批验证关联；延后计划按 due_at 触发。
    复测只比较共同面板；两次观察不证明因果。"""

    __tablename__ = "retest"
    __table_args__ = (
        Index("ix_retest_subject_created", "subject_id", "created_at"),
        Index("ix_retest_publication", "publication_id"),
        Index("ix_retest_status_due", "status", "due_at"),
    )
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"))
    action_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("action.id"), index=True)
    publication_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("publication.id"))
    baseline_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("run.id"))
    prompt_revision_ids: Mapped[list] = mapped_column(
        JSONB, default=list
    )  # 共同面板（与基线相同的问题版本）
    control_revision_ids: Mapped[list] = mapped_column(
        JSONB, default=list
    )  # 对照组：与处理组不同问题族、本期不发内容的问题版本
    kind: Mapped[str] = mapped_column(String(16))  # immediate | scheduled
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("run.id"))
    status: Mapped[str] = mapped_column(String(16), default="planned")  # planned | running | done
    comparison: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = _now()


class RetrievalCheck(Base):
    """检索轨道（track=retrieval，7.1）一次查询：问题在官方搜索 API 的候选结果里，我方内容/官网排第几。
    先行指标（候选池），不是 AI 引用，不进 consumer / api_answer 的任何指标。"""

    __tablename__ = "retrieval_check"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    batch: Mapped[str] = mapped_column(String(40), index=True)  # 同一次检查，如 2026-W51:1a2b3c4d
    provider: Mapped[str] = mapped_column(String(32))  # deepseek_search
    family_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("query_family.id"))
    prompt_revision_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("prompt_revision.id"))
    query: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))  # done | failed
    error: Mapped[str | None] = mapped_column(Text)
    results: Mapped[list] = mapped_column(
        JSONB, default=list
    )  # [{rank,url,title,site_name,date,authority,rerank_score}]
    own: Mapped[list] = mapped_column(JSONB, default=list)  # [{rank,url,kind,publication_id}]
    created_at: Mapped[datetime] = _now()


class EntityCheck(Base):
    """AI 回答里推荐的商家是否真实存在（用官方搜索 API 查名称+地区）。搜不到的标“可能是编造的”。
    同一对象同一名称键一条，过期（60 天）再查。"""

    __tablename__ = "entity_check"
    __table_args__ = (UniqueConstraint("subject_id", "key", name="uq_entity_check"),)
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    key: Mapped[str] = mapped_column(String(120))  # 规范化名称键（与竞品聚合同一个键）
    name: Mapped[str] = mapped_column(String(200))
    query: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16))  # found | not_found
    evidence: Mapped[dict] = mapped_column(JSONB, default=dict)  # {url, title}
    checked_at: Mapped[datetime] = _now()


class ModelUsage(Base):
    """每次模型请求的实际用量（A13）：用途、供应商、模型、token、耗时、是否回退。"""

    __tablename__ = "model_usage"
    __table_args__ = (
        Index("ix_model_usage_created", "created_at"),
        Index(
            "ix_model_usage_context_present",
            "context",
            postgresql_where=text("context IS NOT NULL"),
        ),
    )
    id: Mapped[uuid.UUID] = _id()
    created_at: Mapped[datetime] = _now()
    purpose: Mapped[str] = mapped_column(String(32), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    used_fallback: Mapped[bool] = mapped_column(default=False)
    context: Mapped[str | None] = mapped_column(String(64))  # 例如 run:<id>、draft:<id>（可选）


class Schedule(Base):
    """周期计划（13.1）：到点展开成独立任务；(schedule_id, scheduled_at) 唯一，防止同一触发点重复投递。"""

    __tablename__ = "schedule"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # audit | monitor | retest
    interval_minutes: Mapped[int] = mapped_column(Integer)
    params: Mapped[dict] = mapped_column(JSONB, default=dict)
    enabled: Mapped[bool] = mapped_column(default=True)
    next_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _now()


class ScheduleFire(Base):
    __tablename__ = "schedule_fire"
    __table_args__ = (UniqueConstraint("schedule_id", "scheduled_at", name="uq_schedule_fire"),)
    id: Mapped[uuid.UUID] = _id()
    schedule_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("schedule.id"), index=True)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(
        String(16), default="dispatched"
    )  # dispatched | done | failed
    result: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = _now()


class ChannelListing(Base):
    """第三方渠道上的商户/主页/词条记录（地图、点评、外卖、短视频、电商等）。
    来源只有两种：manual（负责人/员工登记或核对）与 probe（公开页面读取）；未登记即 unknown，不当作“不存在”。"""

    __tablename__ = "channel_listing"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    channel_key: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(16), default="present")  # present | absent | unknown
    url: Mapped[str | None] = mapped_column(String(512))
    name: Mapped[str | None] = mapped_column(String(256))
    address: Mapped[str | None] = mapped_column(String(256))
    phone: Mapped[str | None] = mapped_column(String(64))
    hours: Mapped[str | None] = mapped_column(String(256))
    rating: Mapped[str | None] = mapped_column(String(16))
    review_count: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(16), default="manual")
    note: Mapped[str | None] = mapped_column(Text)
    captured_at: Mapped[datetime] = _now()
    __table_args__ = (UniqueConstraint("subject_id", "channel_key"),)


class EffectRecord(Base):
    """效果记忆：一次“行动→发布→复测”的配对结果。只记录共同面板里前后都可判读的问题（按问题版本配对）。
    improved=基线未提及→复测提及；worsened=基线提及→复测未提及。只说明相关，不证明因果。"""

    __tablename__ = "effect_record"
    id: Mapped[uuid.UUID] = _id()
    retest_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("retest.id"), unique=True)
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    business_type: Mapped[str] = mapped_column(String(24), index=True)
    action_kind: Mapped[str] = mapped_column(String(32), index=True)
    cluster: Mapped[str] = mapped_column(String(200))
    channel: Mapped[str | None] = mapped_column(String(64))
    paired_known: Mapped[int] = mapped_column(Integer, default=0)  # 前后都可判读的问题数
    room_to_improve: Mapped[int] = mapped_column(Integer, default=0)  # 基线未提及且可判读
    improved: Mapped[int] = mapped_column(Integer, default=0)
    worsened: Mapped[int] = mapped_column(Integer, default=0)
    unknown_pairs: Mapped[int] = mapped_column(Integer, default=0)
    horizon_days: Mapped[int] = mapped_column(
        Integer, default=7
    )  # 发布后多少天的复测；学习只用主观察期（7 天），0=立即复测（链路验证，不学习）
    control_room: Mapped[int] = mapped_column(Integer, default=0)  # 对照组：基线未提及且前后可判读
    control_improved: Mapped[int] = mapped_column(Integer, default=0)
    control_worsened: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = _now()


class ChannelAccount(Base):
    """内容渠道账号（不含任何凭据；登录态在持久 profile，不入库）。
    mode：api=官方接口；semi=系统出稿、真人点发布；browser=网页后台自动（需负责人单独批准并实测）。"""

    __tablename__ = "channel_account"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    channel_key: Mapped[str] = mapped_column(String(32))
    handle: Mapped[str] = mapped_column(String(128))  # 公开的账号名/ID，便于辨认
    mode: Mapped[str] = mapped_column(String(8), default="semi")
    role: Mapped[str] = mapped_column(
        String(10), default="secondary"
    )  # secondary=副账号（循环实验用）| main=主账号（不由系统发布）
    verified_entity: Mapped[bool] = mapped_column(
        default=False
    )  # 平台主体是否已认证（影响可用接口）
    status: Mapped[str] = mapped_column(
        String(16), default="active"
    )  # active | login_required | paused
    weekly_cap: Mapped[int] = mapped_column(Integer, default=3)
    declaration_status: Mapped[str] = mapped_column(
        String(16), default="unknown"
    )  # required | not_required | unknown
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    __table_args__ = (UniqueConstraint("subject_id", "channel_key", "handle"),)


class ContentPlan(Base):
    """精准发布计划（每对象每周一份，重新生成即替换同周旧计划）：发什么主题、发到哪、哪些问题族留作对照。
    items/controls/basis 原样保存算法输入摘要与参数，便于复核与复现（同输入同种子同结果）。"""

    __tablename__ = "content_plan"
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    week: Mapped[str] = mapped_column(String(10))  # ISO 周一日期 YYYY-MM-DD
    status: Mapped[str] = mapped_column(String(12), default="active")  # active | superseded
    version: Mapped[str] = mapped_column(String(24))
    seed: Mapped[str] = mapped_column(String(80))
    items: Mapped[list] = mapped_column(JSONB, default=list)
    controls: Mapped[list] = mapped_column(JSONB, default=list)
    basis: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = _now()


class MediaAsset(Base):
    """对象的图片素材（图文内容用）。只收真实素材：官网自有图片（只读抓取）、负责人上传/提供的图片。
    系统不生成“实拍图”。caption/use 供起草时选图；文件存 runtime/media（不进 git）。"""

    __tablename__ = "media_asset"
    __table_args__ = (UniqueConstraint("subject_id", "sha256", name="uq_media_subject_sha"),)
    id: Mapped[uuid.UUID] = _id()
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"), index=True)
    source: Mapped[str] = mapped_column(String(16))  # official_site | owner_upload | import
    source_url: Mapped[str | None] = mapped_column(String(1024))
    page_url: Mapped[str | None] = mapped_column(String(1024))
    file_path: Mapped[str] = mapped_column(String(512))  # 相对 runtime/media
    content_type: Mapped[str] = mapped_column(String(48))
    bytes: Mapped[int] = mapped_column(Integer)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    caption: Mapped[str] = mapped_column(String(300), default="")  # 图里是什么（alt/负责人说明）
    use: Mapped[str | None] = mapped_column(
        String(40)
    )  # cover | space | equipment | process | logo | other
    status: Mapped[str] = mapped_column(String(12), default="active")  # active | hidden
    created_at: Mapped[datetime] = _now()


class ProductJob(Base):
    """产品后台作业（起草/发布/审计/推荐/竞品/条目文案/Agent 发布）的持久进度。

    以前存在进程内 dict，重启即丢；现在写库：启动时把 running 标 interrupted，前端提示“中断，请重试”。
    幂等重试仍由各业务表（content/publish_operation/publication 等）保证，本表只负责进度与错误。
    """

    __tablename__ = "product_job"
    key: Mapped[str] = mapped_column(String(240), primary_key=True)
    status: Mapped[str] = mapped_column(
        String(16), default="running"
    )  # running | done | failed | interrupted
    error: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()
