"""S2-1 live：真实官网读取 + 真实模型抽取，写入测试库。证据写入 runtime/live/S2/。"""

import json
from pathlib import Path

import pytest
from sqlalchemy import text

from geo.model_gateway.gateway import ModelGateway
from geo.storage.db import engine, session_scope
from geo.subjects.bootstrap import configured_subject
from geo.subjects.service import active_knowledge, get_or_create_subject, ingest_website

pytestmark = pytest.mark.live
EVID = Path(__file__).resolve().parents[3] / "runtime" / "live" / "S2"


def test_ingest_configured_subject():
    settings = configured_subject(require_website=True)
    with engine().begin() as c:
        c.execute(text("TRUNCATE knowledge_item, subject CASCADE"))
    with session_scope() as s:
        sub = get_or_create_subject(s, settings.name, settings.website, settings.region)
        stats = ingest_website(s, sub, ModelGateway(), max_pages=10)
        items = active_knowledge(s, sub.id)
        out = [
            {
                "category": k.category,
                "title": k.title,
                "content": k.content,
                "source": k.source_ref,
                "quote": k.source_quote,
            }
            for k in items
        ]
    EVID.mkdir(parents=True, exist_ok=True)
    (EVID / "subject_knowledge.json").write_text(
        json.dumps({"stats": stats, "items": out}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(stats, len(out))
    assert stats["pages"] >= 3 and stats["facts"] >= 10
    assert all(i["quote"] and i["source"] for i in out)
