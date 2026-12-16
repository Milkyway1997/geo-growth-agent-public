"""对象初始化（真实链路）：读取官网入库 → 生成 30 条推荐。用法：bootstrap_object.py <名称> <官网> <地区> [--skip-ingest] [--max-pages N]
结果写入当前配置的数据库，并把推荐清单导出到 runtime/exports/。"""

import json
import logging
import sys
import time
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from geo.envfile import load_env

load_env()  # 在任意目录运行都能读到仓库根的 .env
from sqlalchemy import select

from geo.model_gateway.gateway import ModelGateway
from geo.queries.service import build_recommendation, families_count
from geo.storage.db import session_scope
from geo.storage.models import PromptRevision, Query, QuerySetItem
from geo.subjects.service import get_or_create_subject, ingest_website

gw = ModelGateway()
ev = ROOT / "runtime/exports"
ev.mkdir(parents=True, exist_ok=True)
with session_scope() as s:
    NAME, URL, REGION = sys.argv[1], sys.argv[2], sys.argv[3]
    sub = get_or_create_subject(s, NAME, URL, REGION)
    s.commit()
    if "--skip-ingest" not in sys.argv:
        max_pages = 10
        for i, a in enumerate(sys.argv):
            if a == "--max-pages" and i + 1 < len(sys.argv):
                max_pages = int(sys.argv[i + 1])
        t = time.time()
        print(
            "ingest",
            ingest_website(s, sub, gw, max_pages=max_pages),
            round(time.time() - t),
            "s",
            flush=True,
        )
    t = time.time()
    qs = build_recommendation(s, sub, gw)
    print("recommend v", qs.version, families_count(s, qs), round(time.time() - t), "s", flush=True)
    rows = s.execute(
        select(QuerySetItem, PromptRevision, Query)
        .join(PromptRevision, PromptRevision.id == QuerySetItem.prompt_revision_id)
        .join(Query, Query.id == PromptRevision.query_id)
        .where(QuerySetItem.query_set_id == qs.id)
        .order_by(QuerySetItem.panel, QuerySetItem.position)
    ).all()
    out = [
        {
            "panel": i.panel,
            "intent": q.intent,
            "eligible": q.recommendation_eligible,
            "keyword": q.keyword,
            "prompt": p.prompt,
            "reason": p.reason,
            "priority": p.priority,
        }
        for i, p, q in rows
    ]
    (ev / f"recommendation_{sub.id.hex[:8]}_v{qs.version}.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), "utf-8"
    )
    print(len(out), "questions", flush=True)
