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
}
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
