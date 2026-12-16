"""对真实站点做只读审计，结果写 runtime/exports/。用法：audit_site.py <url> [max_pages]"""

import json
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from geo.envfile import load_env

load_env()  # 在任意目录运行都能读到仓库根的 .env
from geo.seo.audit import AUDIT_VERSION, analyze, crawl

root = sys.argv[1]
n = int(sys.argv[2]) if len(sys.argv) > 2 else 25
pages, sm, robots, diag = crawl(root, n)
f = analyze(pages, sm, robots, root, sitemap_diag=diag)
out = {
    "audit_version": AUDIT_VERSION,
    "root": root,
    "pages_crawled": len(pages),
    "sitemap_urls": len(sm),
    "robots_txt": (robots or "")[:500],
    "findings": [asdict(x) for x in f],
    "pages": [
        {k: v for k, v in asdict(p).items() if k != "internal_links"} for p in pages.values()
    ],
}
name = root.split("//")[-1].strip("/").replace("/", "_")
out = Path(__file__).resolve().parents[1] / "runtime/exports"
out.mkdir(parents=True, exist_ok=True)
(out / f"audit_{name}.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=2), "utf-8"
)
print("pages", len(pages), "sitemap", len(sm), "findings", len(f))
print(Counter((x.severity, x.code) for x in f).most_common(20))
