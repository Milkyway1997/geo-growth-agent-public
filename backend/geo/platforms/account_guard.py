"""账号保护：识别平台的封禁/禁言/违规提示。

只看“提示类”短文本（弹窗、toast、输入框占位、很短的回答），不看长回答——长回答里讨论“违反规定”不是封禁提示。
命中后由采样流程把该账号置为“保护停用”（pacing.hold），停止一切自动提问，等负责人处理。
"""

from __future__ import annotations

import re

RESTRICTED = re.compile(
    r"(账号|帐号|账户|您|你)[^。\n]{0,16}(违反|违规|封禁|封号|禁言|冻结|限制使用|暂停使用|已被限制|功能受限|异常行为|风险)"
    r"|(违反|违背)[^。\n]{0,10}(用户协议|社区规范|使用规范|服务条款|平台规则|相关规定|服务协议)"
    r"|(禁言|封禁|封号)(中|至|期间|时长|处理)"
    r"|account[^.\n]{0,20}(suspended|banned|restricted|disabled|violat)",
    re.IGNORECASE,
)
NOTICE_MAX = 300


def restricted_notice(*texts: str | None) -> str | None:
    """在提示类短文本里找封禁/禁言/违规提示；返回命中的片段。"""
    for t in texts:
        t = (t or "").strip()
        if not t or len(t) > NOTICE_MAX:
            continue
        if m := RESTRICTED.search(t):
            return t[:120] if len(t) <= 120 else m.group(0)
    return None
