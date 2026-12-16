"""Agent 发布停下后人能接着处理：未点击的尝试可放弃；点过的只能核对；停止原因说人话、带形状信息。"""

import pytest
from sqlalchemy import select

from geo.jobs.errors import failure_summary
from geo.publish import agent
from geo.storage.db import session_scope
from geo.storage.models import ContentItem, PublishOperation
from tests.integration.test_agent_fencing import CHANNEL, URL, Editor, change, editor, run  # noqa: F401


def _abandon(page):
    with session_scope() as s:
        return agent.abandon_attempt(s, s.get(ContentItem, page.item), CHANNEL)


def test_changed_package_after_pause_can_be_abandoned_and_restarted(editor):  # noqa: F811
    editor.captcha = True
    assert run(editor)["status"] == "paused"
    change(editor.item, "package")
    editor.captcha = False
    with pytest.raises(agent.AgentPublishError, match="identity_changed"):
        run(editor)
    assert _abandon(editor)["status"] == "abandoned"
    with pytest.raises(agent.AgentPublishError, match="nothing_pending"):
        _abandon(editor)
    # 新的尝试按新图文包走完；旧尝试不会被沿用或重放
    assert run(editor)["status"] == "needs_verification"
    assert editor.actions == ["发布"]
    with session_scope() as s:
        ops = s.scalars(select(PublishOperation).order_by(PublishOperation.created_at)).all()
        assert [o.status for o in ops] == ["failed", "unknown"]
        assert ops[0].result["reason"] == "abandoned_by_user"


def test_clicked_attempt_cannot_be_abandoned(editor):  # noqa: F811
    assert run(editor)["status"] == "needs_verification"
    with pytest.raises(agent.AgentPublishError, match="already_clicked"):
        _abandon(editor)
    from datetime import datetime

    from geo.storage.models import Publication

    with session_scope() as s:
        clicked = datetime.fromisoformat(
            s.scalar(select(PublishOperation)).result["submit_started_at"]
        )
    editor.link = URL
    assert run(editor)["status"] == "done" and editor.actions == ["发布"]
    with session_scope() as s:
        assert s.scalar(select(Publication)).updated_at == clicked


def test_pause_reasons_carry_shape_not_content(editor):  # noqa: F811
    editor.uploaded = 2
    r = run(editor)
    assert r["reason"] == "existing_draft" and r["draft_parts"] == ["images"]
    editor.uploaded = 0
    editor.matches = False
    r = run(editor)
    assert r["reason"] == "editor_mismatch" and "mismatch" in r
    assert not editor.actions


@pytest.mark.parametrize(
    "code,hint",
    [
        ("identity_changed：x", "放弃这次尝试"),
        ("browser_not_enabled：x", "发布方式改为“浏览器"),
        ("pending_submit：x", "重新核对"),
        ("publish_busy：x", "稍后再试"),
    ],
)
def test_job_errors_say_what_to_do(code, hint):
    assert hint in failure_summary(agent.AgentPublishError(code))


def _todo_for(item_id):
    from geo.ops.todo import todos
    from geo.storage.models import Subject

    with session_scope() as s:
        it = s.get(ContentItem, item_id)
        rows = todos(s, s.get(Subject, it.subject_id))["items"]
        return [r for r in rows if r.get("content_id") == str(item_id)]


def test_todo_runs_agent_preflight_and_lists_paused_attempts(tmp_path, monkeypatch):
    """生产目标上副账号还是“半自动”时，清单提前说出来（以前要点了发布才知道）；停下的尝试不会从清单消失。"""
    from sqlalchemy import text

    from geo.storage.db import engine
    from geo.storage.models import Action, ChannelAccount
    from tests.integration.test_agent_publish import _setup

    with engine().begin() as c:
        c.execute(text("TRUNCATE subject CASCADE"))
    item_id = _setup(
        tmp_path, monkeypatch, {"base": "https://bjh.example"}, environment="production"
    )
    with session_scope() as s:
        it = s.get(ContentItem, item_id)
        act = Action(
            subject_id=it.subject_id,
            fingerprint="agent-preflight",
            kind="content",
            target=CHANNEL,
            cluster="c",
            title="t",
            observation="o",
            judgment="j",
            steps=[],
            done_criteria="d",
            evidence=[],
            factors={},
            status="in_progress",
        )
        s.add(act)
        s.flush()
        it.action_id = act.id
        acc = s.scalar(select(ChannelAccount))
        acc.mode = "semi"
    [row] = _todo_for(item_id)
    assert row["agent_check"] == "browser_not_enabled" and row["who"] == "负责人"
    assert "发布方式" in row["why"] and row["page"] == "plan"
    with session_scope() as s:
        s.scalar(select(ChannelAccount)).mode = "browser"
    [row] = _todo_for(item_id)
    assert "agent_check" not in row and "Agent 发布" in row["why"]

    page = Editor()
    page.item, page.captcha = item_id, True
    monkeypatch.setattr(agent, "_pause", lambda *a: None)
    monkeypatch.setattr(
        agent,
        "_state",
        lambda p, spec: {"uploaded": 0, "existing_draft": False, "captcha": p.captcha},
    )
    page.url = "https://bjh.example/editor"
    with session_scope() as s:
        acc = s.scalar(select(ChannelAccount))
        page.profile = agent.profile_for(CHANNEL, acc)
    assert run(page)["reason"] == "captcha_required"
    [row] = _todo_for(item_id)
    assert row["key"] == f"agent_paused:{item_id}" and "验证" in row["title"]
    assert _abandon(page)["status"] == "abandoned"
    [row] = _todo_for(item_id)
    assert row["key"] == f"publish:{item_id}" and "Agent 发布" in row["why"]


def test_old_window_cannot_abandon_a_new_attempt(editor):  # noqa: F811
    from fastapi import HTTPException

    from geo.api import product

    editor.captcha = True
    assert run(editor)["status"] == "paused"
    before = product.agent_publish_status(editor.item, CHANNEL)["operation"]["id"]
    request = product.AbandonAttempt(channel_key=CHANNEL, operation_id=before)
    assert product.agent_publish_abandon(editor.item, request)["operation_id"] == before
    assert run(editor)["status"] == "paused"
    after = product.agent_publish_status(editor.item, CHANNEL)["operation"]["id"]
    assert after != before
    with pytest.raises(HTTPException) as exc:
        product.agent_publish_abandon(editor.item, request)
    assert exc.value.status_code == 409
    assert product.agent_publish_status(editor.item, CHANNEL)["operation"]["status"] == "paused"
    assert not editor.actions


def test_ambiguous_account_requires_explicit_choice_before_opening_editor(editor):  # noqa: F811
    from fastapi import HTTPException

    from geo.api import product
    from geo.storage.models import ChannelAccount

    with session_scope() as s:
        first = s.scalar(select(ChannelAccount))
        second = ChannelAccount(
            subject_id=first.subject_id,
            channel_key=CHANNEL,
            handle="synthetic-2",
            role="secondary",
            declaration_status="required",
        )
        s.add(second)
        s.flush()
        item = s.get(ContentItem, editor.item)
        assert product._select_publish_account(s, item, CHANNEL, second.id) == second.id
        with pytest.raises(HTTPException) as exc:
            product._select_publish_account(s, item, CHANNEL, None)
        assert exc.value.status_code == 409
    choices = product.agent_publish_status(editor.item, CHANNEL)["accounts"]
    assert len(choices) == 2 and all(set(a) == {"id", "handle", "mode", "status"} for a in choices)
    with pytest.raises(HTTPException) as exc:
        product.agent_publish_login_window(editor.item, product.AgentPubIn(channel_key=CHANNEL))
    assert exc.value.status_code == 409 and not editor.opened


def test_reauthentication_does_not_grant_publish_permission(editor):  # noqa: F811
    from fastapi import HTTPException

    from geo.api import product
    from geo.storage.models import ChannelAccount

    with session_scope() as s:
        acct = s.scalar(select(ChannelAccount))
        item = s.get(ContentItem, editor.item)
        acct.status = "login_required"
        s.flush()
        assert product._select_publish_account(s, item, CHANNEL, acct.id, login=True) == acct.id
        with pytest.raises(HTTPException) as err:
            product._select_publish_account(s, item, CHANNEL, acct.id)
        assert err.value.status_code == 422
        acct.status = "paused"
        s.flush()
        with pytest.raises(HTTPException):
            product._select_publish_account(s, item, CHANNEL, acct.id, login=True)
    assert not editor.opened


@pytest.mark.parametrize("field", ["package", "mode", "abandoned", "missing_preview"])
def test_stale_approval_cannot_enqueue_or_skip_baseline(editor, tmp_path, monkeypatch, field):  # noqa: F811
    from fastapi import HTTPException

    from geo.api import product
    from tests.integration.test_agent_fencing import change_file

    queued = []
    monkeypatch.setattr(product, "_spawn", lambda key, worker: queued.append(worker))
    if field == "abandoned":
        editor.captcha = True
        assert run(editor)["status"] == "paused"
    if field == "mode":
        change_file(tmp_path / "targets.yaml", "submit_enabled", False)
    state = product.agent_publish_status(editor.item, CHANNEL)
    aid = state["accounts"][0]["id"]
    preview = state["previews"][aid]
    assert preview["mode"] == ("draft" if field == "mode" else "submit")
    if field == "mode":
        change_file(tmp_path / "targets.yaml", "submit_enabled", True)
    elif field == "abandoned":
        _abandon(editor)
    elif field == "package":
        change(editor.item, "package")
    request = product.AgentPubIn(
        channel_key=CHANNEL,
        account_id=aid,
        skip_baseline_wait=True,
        preview=None if field == "missing_preview" else preview["identity"],
    )
    with pytest.raises(HTTPException) as err:
        product.agent_publish_start(editor.item, request)
    assert err.value.status_code == 409 and not queued and not editor.actions


def test_queued_approval_expires_when_attempt_is_abandoned(editor):  # noqa: F811
    editor.captcha = True
    assert run(editor)["status"] == "paused"
    with session_scope() as s:
        frozen = agent.expected_identity(s, s.get(ContentItem, editor.item), CHANNEL)
    _abandon(editor)
    with session_scope() as s, pytest.raises(agent.AgentPublishError, match="queue_changed"):
        agent.agent_publish(
            s, s.get(ContentItem, editor.item), CHANNEL, sess=editor, expected_identity=frozen
        )
    assert not editor.actions


def test_draft_does_not_start_prepublication_sampling(editor, tmp_path, monkeypatch):  # noqa: F811
    from geo.api import product
    from tests.integration.test_agent_fencing import change_file

    change_file(tmp_path / "targets.yaml", "submit_enabled", False)
    monkeypatch.setattr(product, "_prepub_wait", lambda *a: pytest.fail("paid draft sampling"))
    queued = []
    monkeypatch.setattr(product, "_spawn", lambda key, worker: queued.append(worker))
    state = product.agent_publish_status(editor.item, CHANNEL)
    aid = state["accounts"][0]["id"]
    preview = state["previews"][aid]
    request = product.AgentPubIn(channel_key=CHANNEL, account_id=aid, preview=preview["identity"])
    assert product.agent_publish_start(editor.item, request)["job"]
    assert len(queued) == 1 and not editor.actions


def test_explicit_preview_always_shows_its_own_package(editor):  # noqa: F811
    import uuid

    from geo.api import product

    state = product.agent_publish_status(editor.item, CHANNEL)
    aid = state["accounts"][0]["id"]
    assert "material" not in state["previews"][aid]
    before = product.agent_publish_status(editor.item, CHANNEL, uuid.UUID(aid))["previews"][aid]
    assert before["identity"] == state["previews"][aid]["identity"]
    assert set(before["material"]) == {"title", "text", "tags", "asset_ids"}
    change(editor.item, "package")
    after = product.agent_publish_status(editor.item, CHANNEL, uuid.UUID(aid))["previews"][aid]
    assert before["identity"] != after["identity"]
    assert before["material"]["text"] != after["material"]["text"] == "changed"
