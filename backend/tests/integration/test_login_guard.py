"""Login navigation must not interrupt a verified publishing operation."""

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from geo.api.app import app
from geo.publish import agent
from geo.runners import browser
from geo.storage.db import engine, session_scope
from geo.storage.models import ChannelAccount, ContentItem
from geo.subjects.service import get_or_create_subject


@pytest.mark.parametrize("mode", ["busy", "free"])
def test_login_navigation_uses_publishing_profile_guard(monkeypatch, mode):
    with engine().begin() as c:
        c.execute(text("TRUNCATE subject CASCADE"))
    with session_scope() as s:
        sid = get_or_create_subject(s, "Demo").id
        acc = ChannelAccount(
            subject_id=sid,
            channel_key="douyin",
            handle="example",
            role="secondary",
            declaration_status="required",
        )
        item = ContentItem(subject_id=sid, current_version=1)
        s.add_all([acc, item])
        s.flush()
        endpoint = f"/api/content/{item.id}/agent-publish/login-window"
        profile = agent.profile_for("douyin", acc)
    session = Mock()
    session.open_tabs.return_value = []
    get = Mock(return_value=session)
    monkeypatch.setattr(browser, "get_session", get)
    monkeypatch.setattr(agent, "spec_for", lambda *_: {"editor_url": "https://example.org"})
    client = TestClient(app)
    if mode == "busy":
        with agent.profile_guard(profile):
            assert client.post(endpoint, json={"channel_key": "douyin"}).status_code == 409
        get.assert_not_called()
    else:
        assert client.post(endpoint, json={"channel_key": "douyin"}).status_code == 200
        get.assert_called_once_with(profile)
        session.open_tabs.assert_called_once_with(["https://example.org"])


def test_preflight_and_background_share_the_same_approval(monkeypatch):
    from geo.api import product
    from geo.jobs import product_jobs
    from geo.publish import targets

    with engine().begin() as c:
        c.execute(text("TRUNCATE subject,product_job CASCADE"))
    with session_scope() as s:
        item = ContentItem(subject_id=get_or_create_subject(s, "Preview").id, current_version=1)
        account = ChannelAccount(
            subject_id=item.subject_id,
            channel_key="douyin",
            handle="preview",
            role="secondary",
            declaration_status="required",
        )
        s.add_all([item, account])
        s.flush()
        aid = str(account.id)
        endpoint = f"/api/content/{item.id}/agent-publish"
    pending = []
    checked = Mock(return_value="fixture-identity")
    publish = Mock(return_value={})
    monkeypatch.setattr(product, "_spawn", lambda key, fn: pending.append(fn))
    monkeypatch.setattr(product_jobs, "set_job_result", Mock())
    monkeypatch.setattr(agent, "expected_identity", checked, raising=False)
    monkeypatch.setattr(agent, "spec_for", lambda *_: {})
    monkeypatch.setattr(
        agent,
        "target_for",
        lambda *_: targets.Target(
            key="fixture",
            name="test",
            environment="test",
            kind="browser_agent",
            base_url="https://example.org",
            production_write_enabled=False,
            declaration={},
        ),
    )
    monkeypatch.setattr(agent, "agent_publish", publish)
    response = TestClient(app).post(
        endpoint,
        json={
            "channel_key": "douyin",
            "account_id": aid,
            "preview": "fixture-identity",
        },
    )
    assert response.status_code == 200 and len(pending) == 1
    checked.assert_called_once()
    pending.pop()()
    assert publish.call_args.kwargs["expected_identity"] == "fixture-identity"
