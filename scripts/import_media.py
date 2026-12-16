"""把负责人/执行者提供的真实图片导入对象素材库（图文内容用）。

用法：
  uv run python ../scripts/import_media.py --subject "$GEO_SUBJECT_NAME" --plan runtime/exports/sample_media/selected/image_plan.json
  uv run python ../scripts/import_media.py --subject 示例咖啡 --dir ~/Desktop/示例图片   # 说明默认用文件名，可在工作台改
  uv run python ../scripts/import_media.py --subject "$GEO_SUBJECT_NAME" --site            # 从官网只读收自有图片
plan JSON 格式：{"images": [{"file": "路径", "use": "图里是什么"}]}（Mac 已整理的 image_plan.json 即此格式）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from geo.envfile import load_env  # noqa: E402

load_env()

from sqlalchemy import select  # noqa: E402

from geo.content.media import collect_site_images, guess_use, import_files  # noqa: E402
from geo.storage.db import session_scope  # noqa: E402
from geo.storage.models import Subject  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--subject", required=True)
    ap.add_argument("--plan")
    ap.add_argument("--dir")
    ap.add_argument("--site", action="store_true")
    a = ap.parse_args()
    items = []
    if a.plan:
        pp = Path(a.plan).expanduser()
        pp = pp if pp.exists() else ROOT / a.plan
        plan = json.loads(pp.read_text("utf-8"))
        for im in plan.get("images", []):
            f = Path(im["file"])
            f = f if f.is_absolute() else ROOT / f
            cap = im.get("use") or im.get("caption") or f.stem
            items.append({"path": f, "caption": cap, "use": im.get("kind") or guess_use(f"{cap} {f.stem}")})
    if a.dir:
        for f in sorted(Path(a.dir).expanduser().iterdir()):
            if f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                items.append({"path": f, "caption": f.stem, "use": guess_use(f.stem)})
    with session_scope() as s:
        sub = s.scalar(select(Subject).where(Subject.name == a.subject))
        if sub is None:
            sys.exit(f"没有对象：{a.subject}")
        out = {}
        if items:
            out["import"] = import_files(s, sub, items)
        if a.site:
            from geo.knowledge.site_reader import read_site

            out["site"] = collect_site_images(s, sub, read_site(sub.website, max_pages=12))
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
