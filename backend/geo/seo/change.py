"""站点级改动的快照、预期结果与局部恢复接口（9.1.1）。
先快照 → 定义 expected_outcome → 改动后回读核对 → 失败时只恢复本次改动涉及的部分。
具体写入由发布适配器实现（S4）；这里只定义契约与核对逻辑，不直接写生产站点。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class Snapshot:
    target: str
    parts: dict[str, str]  # 部分名（如 "title"、"robots.txt"、"body"）→ 改动前内容
    sha: str = ""

    def __post_init__(self):
        self.sha = hashlib.sha256(repr(sorted(self.parts.items())).encode()).hexdigest()[:16]


@dataclass
class ExpectedOutcome:
    """每个条件：部分名 → 校验函数（读回的值 → 是否满足）。"""

    target: str
    checks: dict[str, Callable[[str], bool]]
    description: str = ""
    written: dict[str, str] | None = (
        None  # 本次实际写入的值；恢复前核对当前值仍是它，否则说明别人又改过
    )


@dataclass
class ChangeResult:
    status: str  # verified | failed_restored | failed_restore_incomplete
    mismatched: list[str] = field(default_factory=list)
    restored: list[str] = field(default_factory=list)
    unrestored: list[str] = field(default_factory=list)
    changed_by_others: list[str] = field(default_factory=list)


def verify_and_recover(
    snap: Snapshot,
    expected: ExpectedOutcome,
    read: Callable[[str], str],
    restore: Callable[[str, str], None],
) -> ChangeResult:
    """read(part) 回读远端；restore(part, old) 恢复。只恢复预期涉及且未满足的部分，其余（他人改动）不动。"""
    bad = [p for p, ok in expected.checks.items() if not ok(read(p))]
    if not bad:
        return ChangeResult("verified")
    restored, unrestored, changed = [], [], []
    for p in bad:
        if p not in snap.parts:
            unrestored.append(p)  # 没有改动前快照就不猜
            continue
        if (
            expected.written is not None
            and p in expected.written
            and read(p) != expected.written[p]
        ):
            changed.append(p)  # 当前值已不是本次写入的值：别人又改过，不覆盖
            continue
        restore(p, snap.parts[p])
        (restored if read(p) == snap.parts[p] else unrestored).append(p)
    return ChangeResult(
        "failed_restored" if not (unrestored or changed) else "failed_restore_incomplete",
        bad,
        restored,
        unrestored,
        changed,
    )
