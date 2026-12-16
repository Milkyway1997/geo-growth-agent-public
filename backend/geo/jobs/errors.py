"""Public failure summaries. Exception messages, causes and tracebacks can include private data."""

from __future__ import annotations

import re

from sqlalchemy.exc import SQLAlchemyError

_DEFAULTS = {
    "Exception": "任务执行失败，请联系负责人核对任务记录",
    "RuntimeError": "任务执行失败，请核对任务状态",
    "ValueError": "输入或配置未通过校验",
    "SQLAlchemyError": "数据库操作失败，请核对任务是否已完成",
    "TimeoutError": "请求超时，请先核对执行结果",
    "ConnectionError": "网络连接失败，请检查服务可用性",
    "ModelError": "模型请求失败，请核对模型配置",
    "SearchError": "检索请求失败，请核对检索配置",
    "SurfaceNotReady": "平台未就绪，请核对适配与授权状态",
    "BudgetExceeded": "预算或用量账本校验未通过，请核对供应商账单",
    "MissingUsage": "模型用量缺失，已暂停计费调用，请核对供应商账单",
    "WriteRefused": "已拒绝写入，请核对目标权限和发布条件",
    "AgentPublishError": "发布未完成，请核对账号、素材和发布守卫",
    "NoRecommendation": "还没有问题推荐，请先生成推荐",
}
_PROVIDER = {
    "auth": "凭据未配置或已失效，请核对平台授权",
    "config": "服务配置无效，请核对模型与接口",
    "refusal": "模型拒答，请核对问题或资料",
    "network": "服务连接失败，请检查网络",
    "rate_limit": "服务限流，请稍后再试",
    "insufficient_quota": "供应商额度不足，请核对用量上限",
    "balance": "检索账户余额不足，请核对费用上限",
    "invalid_response": "服务返回格式无效，请核对模型与接口",
}
# Agent 发布自己的停止原因（本地代码，不含外部文本）：告诉人下一步做什么。
AGENT_HINTS = {
    "publish_busy": "该副账号窗口或这篇内容正在被另一项发布使用，请稍后再试",
    "lock_unavailable": "无法隔离发布操作，已停止；请检查本机运行目录权限",
    "identity_changed": "上次未完成的尝试与现在的内容、账号或渠道设置不同：请在发布窗口核对后点“放弃这次尝试”，再重新发布",
    "queue_changed": "排队期间内容、账号或开关有变化，请刷新后重新发布",
    "operation_changed": "发布记录在执行中被改动，已停止（未提交）；请刷新核对",
    "editor_changed": "执行中浏览器被接管或离开了编辑页，已停止（未提交）；请核对窗口后重新发布",
    "pending_submit": "有一篇已点发布、结果还没核实的内容：请先在那一篇点“重新核对”",
    "existing_receipt": "这篇已有其他版本的发布回执，不能覆盖",
    "draft_changed": "平台上的草稿与当前内容或账号不符，请在平台核对草稿",
    "wrong_profile": "浏览器窗口与副账号不匹配，请重新打开登录窗口",
    "browser_not_enabled": "该副账号还没授权浏览器发布：在「发布计划」页⓪内容渠道账号里，把这个副账号的发布方式改为“浏览器（Agent 发布）”",
    "declaration_unknown": "请先在「发布计划」页⓪内容渠道账号里核实该副账号的 AI 标注要求（需要/不需要）",
    "unverified_skill": "该渠道的 Agent 发布技能还没经实测核对，请先用半自动发布",
    "wrong_target": "账号或渠道与内容不符，请核对副账号",
    "wrong_editor": "渠道的编辑器地址与写入目标不一致，请核对渠道配置",
    "invalid_editor": "渠道的编辑器地址无效，请核对渠道配置",
    "invalid_steps": "渠道的发布步骤配置无效，请核对渠道配置",
    "package_not_ok": "图文包未通过检查，请重新生成图文包",
    "missing_item": "找不到待发布内容",
    "guard": "发布守卫未通过（频率、声明或内容门槛），请在内容页查看原因",
    "nothing_pending": "没有未完成的发布尝试",
    "already_clicked": "这次已点过发布/存草稿，不能放弃，只能核对回执",
}
# Only the local classification is retained. Parameters and provider text never follow it.
_HINTS = {
    "subject_has_no_website": "对象没有官网地址，请先补充官网",
    "对象没有官网": "对象没有官网地址，请先补充官网",
    "还没有可判读的真实采样": "请先在监测与证据完成一次可判读的真实采样",
    "官网事实抽取失败": "官网事实抽取失败，请核对模型配置",
    "候选生成失败": "候选问题未通过校验，请检查资料与模型配置",
    "内容模型未返回可解析 JSON": "内容模型返回格式无效，请检查模型配置",
    "已拒绝写入": _DEFAULTS["WriteRefused"],
    "no_package": "请先生成该渠道当前版本的图文包",
    "image_missing": "请重新选择当前对象的有效素材",
    "no_secondary_account": "请先配置可用的副账号",
    "ai_label_unconfigured": "请核对渠道的 AI 声明设置",
    "今日 token 已达全局上限": "今日 token 已达全局上限，已暂停新的计费调用",
    "今日估算费用已达上限": "今日估算费用已达上限，已暂停新的计费调用",
    "今日搜索次数已达上限": "今日搜索次数已达上限，已暂停检索",
    "已有计费请求在途": "已有计费请求在途，请等待回执或核对供应商账单",
    **AGENT_HINTS,
}


def hint_for(code: str) -> str | None:
    """本地停止原因（如 AgentPublishError 的前缀码）对应的人话提示。"""
    for prefix, hint in _HINTS.items():
        if code.startswith(prefix):
            return hint
    return None


_PUBLIC_MESSAGES = set(_DEFAULTS.values()) | set(_PROVIDER.values()) | set(_HINTS.values())
_CREDENTIAL = re.compile(r"未配置 (?:DEEPSEEK|OPENAI|ANTHROPIC|XAI|GEMINI|DASHSCOPE)_API_KEY")


def _summary(kind: str, message: str) -> str:
    if kind not in _DEFAULTS:
        kind = "Exception"
    detail = _DEFAULTS[kind]
    if message in _PUBLIC_MESSAGES or _CREDENTIAL.fullmatch(message):
        detail = message
    elif (
        kind == "RuntimeError"
        and re.fullmatch(r"[a-z]{3,4}", message)
        and not re.search(r"key|pwd|pass|auth|api|user|mail|sid|uid|pin|otp|tok|url|sql", message)
    ):
        # Legacy short fault codes only. Never accept arbitrary sentences or identifiers.
        detail = message
    elif kind == "RuntimeError" and "个页面的事实抽取都失败" in message:
        detail = _HINTS["官网事实抽取失败"]
    elif "未配置" in message and "API_KEY" in message:
        detail = _PROVIDER["auth"]
    elif kind in ("ModelError", "SearchError"):
        detail = _PROVIDER.get(message.partition(":")[0], detail)
    else:
        for prefix, hint in _HINTS.items():
            if message.startswith(prefix):
                detail = hint
                break
    return f"{kind}: {detail}"


def failure_summary(exc: Exception) -> str:
    """Do not call __str__ on external exceptions or expose arbitrary class names."""
    if isinstance(exc, SQLAlchemyError):
        return _summary("SQLAlchemyError", "")
    kind = type(exc).__name__
    if kind in {"ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout"}:
        kind = "TimeoutError"
    if kind in {"ConnectError", "ReadError", "WriteError"}:
        kind = "ConnectionError"
    if kind not in _DEFAULTS:
        return _summary("Exception", "")
    args = exc.args
    message = args[0] if len(args) == 1 and type(args[0]) is str else ""
    if kind in ("ModelError", "SearchError"):
        code = getattr(exc, "kind", None)
        message = code if type(code) is str else ""
    return _summary(kind, message)


def public_error(value: object) -> str:
    """Apply the same policy to legacy errors on read without rewriting history."""
    if not isinstance(value, str):
        return _summary("Exception", "")
    kind, sep, msg = value.partition(": ")
    return _summary(kind, msg) if sep else _summary("Exception", value)
