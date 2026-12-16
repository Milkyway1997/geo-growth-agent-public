"""本系统的 MCP Server：工具只包装已有接口（同一鉴权、同一门槛）；不暴露自动提问、解除平台限制、打开写入开关、
在平台发布；错误如实返回为 is_error。"""

import json

import pytest
from fastapi.testclient import TestClient
from mcp import Client
from sqlalchemy import text

from geo.api.app import app
from geo.mcp_server import make_server
from geo.storage.db import engine, session_scope
from geo.storage.models import ContentItem, ContentVersion
from geo.subjects.service import get_or_create_subject
from tests.content_helpers import GATE_OK


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("GEO_START_WORKER", "0")
    monkeypatch.delenv("GEO_API_TOKEN", raising=False)
    with engine().begin() as c:
        c.execute(text("TRUNCATE publication, content_version, content_item, subject CASCADE"))


def _payload(r):
    assert not r.is_error, r.content[0].text
    sc = r.structured_content
    if sc is not None:
        return sc.get("result", sc) if set(sc) == {"result"} else sc
    return json.loads(r.content[0].text)


async def test_tools_are_bounded_and_annotated():
    with TestClient(app) as c:
        async with Client(make_server(c)) as mc:
            tools = {t.name: t for t in (await mc.list_tools()).tools}
    assert {
        "geo_subjects",
        "geo_todo",
        "geo_plan",
        "geo_draft",
        "geo_content",
        "geo_package",
        "geo_register_publication",
        "geo_monthly_report",
    } <= set(tools)
    banned = (
        "clear",
        "release",
        "hold",
        "cooldown",
        "run",
        "sample",
        "target",
        "switch",
        "account",
        "agent_publish",
        "publish_content",
    )
    assert not [
        n
        for n in tools
        if any(b in n.removeprefix("geo_") for b in banned) and n != "geo_recheck_publication"
    ]
    assert tools["geo_content"].annotations.read_only_hint is True
    assert tools["geo_draft"].annotations.read_only_hint is False
    assert tools["geo_draft"].annotations.destructive_hint is False


async def test_tools_go_through_api_with_same_gates():
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
        ok = ContentItem(subject_id=sub.id, status="ready", current_version=1, brief={})
        old = ContentItem(subject_id=sub.id, status="ready", current_version=1, brief={})
        arch = ContentItem(subject_id=sub.id, status="archived", current_version=1, brief={})
        s.add_all([ok, old, arch])
        s.flush()
        for it, rep in ((ok, GATE_OK), (old, {}), (arch, GATE_OK)):
            s.add(
                ContentVersion(
                    item_id=it.id,
                    version=1,
                    title="选录音棚先看这三点",
                    body_html="<p>" + "正文" * 900 + "</p>",
                    meta_description="",
                    claims=[],
                    check_report=rep,
                    content_origin="ai_generated",
                )
            )
        sid, ok_id, old_id = str(sub.id), str(ok.id), str(old.id)
    with TestClient(app) as c:
        async with Client(make_server(c)) as mc:
            subs = _payload(await mc.call_tool("geo_subjects", {}))
            assert subs[0]["id"] == sid and subs[0]["website"] == "https://studio.example"
            by = {
                r["id"]: r for r in _payload(await mc.call_tool("geo_content", {"subject_id": sid}))
            }
            assert set(by) == {ok_id, old_id}  # 归档稿默认不给
            assert by[ok_id]["publish_block"] is None
            assert by[old_id]["publish_block"].startswith("quality_gate_missing")  # 同一门槛
            assert len(by[ok_id]["body_start"]) <= 1202  # 正文只给开头
            todo = _payload(await mc.call_tool("geo_todo", {"subject_id": sid}))
            assert any(t["key"] == f"publish:{ok_id}" for t in todo["items"])
            bad = await mc.call_tool("geo_draft", {"action_id": "not-an-id"})
            assert bad.is_error and "36 位 id" in bad.content[0].text
            missing = await mc.call_tool(
                "geo_plan", {"subject_id": "00000000-0000-0000-0000-000000000000"}
            )
            assert missing.is_error and "404" in missing.content[0].text
            rep = await mc.call_tool("geo_monthly_report", {"subject_id": sid, "days": 3})
            assert rep.is_error and "422" in rep.content[0].text
            rep = await mc.call_tool("geo_monthly_report", {"subject_id": sid, "days": 30})
            assert not rep.is_error and "云弦谷" in rep.content[0].text


async def test_token_is_enforced_like_the_workbench(monkeypatch):
    monkeypatch.setenv("GEO_API_TOKEN", "t0k")
    with TestClient(app) as c:
        async with Client(make_server(c)) as mc:
            r = await mc.call_tool("geo_subjects", {})
            assert r.is_error and "401" in r.content[0].text
        c.headers["X-Token"] = "t0k"
        async with Client(make_server(c)) as mc:
            assert not (await mc.call_tool("geo_subjects", {})).is_error
