"""对象字段继承（1.2）：inherit / replace / clear 三态。
- 子对象缺省（字段不存在）→ 继承；但只继承父对象明确允许共享的字段（profile.shared_fields）
- 子对象给值 → replace；{"__clear__": true} → clear（本对象不使用）
- 列表默认替换，不合并；返回最终值及其来源对象，便于追溯。营业时间/联系方式/设备/服务范围默认不共享。"""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from geo.storage.models import Subject

CLEAR = {"__clear__": True}


def resolve_profile(s: Session, sub: Subject) -> dict[str, dict]:
    parent = s.get(Subject, sub.parent_subject_id) if sub.parent_subject_id else None
    shared = set((parent.profile or {}).get("shared_fields", [])) if parent else set()
    out: dict[str, dict] = {}
    for k, v in (sub.profile or {}).items():
        if k == "shared_fields":
            continue
        if v == CLEAR:
            out[k] = {"value": None, "source": str(sub.id), "mode": "clear"}
        else:
            out[k] = {"value": v, "source": str(sub.id), "mode": "replace"}
    if parent:
        for k, v in (parent.profile or {}).items():
            if k in shared and k not in out:
                out[k] = {"value": v, "source": str(parent.id), "mode": "inherit"}
    return out


def set_parent(s: Session, sub: Subject, parent_id: uuid.UUID | None) -> None:
    if parent_id == sub.id:
        raise ValueError("对象不能是自己的父对象")
    if parent_id and s.get(Subject, parent_id) is None:
        raise ValueError("父对象不存在")
    sub.parent_subject_id = parent_id
