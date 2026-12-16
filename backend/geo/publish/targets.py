"""发布目标配置与环境保护：写入目标只来自配置；production 目标未启用时拒绝任何写入（硬边界）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml

PATH = Path(
    os.environ.get("GEO_TARGETS", Path(__file__).resolve().parents[3] / "config" / "targets.yaml")
)


class WriteRefused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Target:
    key: str
    name: str
    environment: str
    kind: str
    base_url: str
    production_write_enabled: bool
    declaration: dict


def load_target(key: str, path: Path | None = None) -> Target:
    cfg = yaml.safe_load((path or PATH).read_text(encoding="utf-8"))["targets"]
    if key not in cfg:
        raise WriteRefused(f"unknown_target:{key}")
    t = cfg[key]
    base_url = t["base_url"]
    env_name = t.get("base_url_env")
    if env_name and os.environ.get(env_name):
        base_url = os.environ[
            env_name
        ]  # IT 环境用环境变量指向实际目标（compose.prod 的 GEO_TEST_CMS_URL）
    return Target(
        key,
        t["name"],
        t["environment"],
        t["kind"],
        base_url.rstrip("/"),
        t.get("production_write_enabled") is True,
        t.get("declaration", {}),
    )


def load_targets(path: Path | None = None) -> dict[str, Target]:
    """加载全部发布目标（按 key）。"""
    cfg = yaml.safe_load((path or PATH).read_text(encoding="utf-8"))["targets"]
    out: dict[str, Target] = {}
    for key in cfg:
        out[key] = load_target(key, path)
    return out


def test_target_keys(path: Path | None = None) -> set[str]:
    """测试环境目标（test_cms 等）：不公开、AI 看不到，不应占真实渠道的周上限/多渠道计数。"""
    try:
        return {k for k, t in load_targets(path).items() if t.environment == "test"}
    except Exception:  # noqa: BLE001 目标配置异常时保守处理：不排除任何目标（宁可多算，不可漏算）
        return set()


def assert_writable(t: Target) -> None:
    if t.kind == "read_only":
        raise WriteRefused(f"target_is_read_only:{t.key}")
    if t.environment == "production" and t.production_write_enabled is not True:
        raise WriteRefused(f"production_write_disabled:{t.key}")
    if t.environment not in ("test", "production"):
        raise WriteRefused(f"bad_environment:{t.environment}")
