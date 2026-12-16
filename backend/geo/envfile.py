"""读取仓库根目录 .env 到环境变量（只补充未设置的变量；不打印、不记录值）。供脚本在任意目录下运行。"""

from __future__ import annotations

import os
from pathlib import Path


def load_env(path: Path | None = None) -> int:
    if os.getenv("GEO_SKIP_DOTENV") == "1":
        return 0
    p = path or Path(__file__).resolve().parents[2] / ".env"
    n = 0
    if not p.exists():
        return 0
    for line in p.read_text("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v
            n += 1
    return n
