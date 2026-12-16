"""Browser-publish identity and approval invariants. No browser or remote endpoint is used."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from geo.publish import agent
from geo.publish.targets import WriteRefused
from geo.runners import browser
from geo.storage.db import engine, session_scope
from geo.storage.models import (
    ChannelAccount,
    ContentItem,
    ContentVersion,
    Publication,
    PublishOperation,
)
from tests.integration.test_agent_publish import BODY, TITLE, _setup

CHANNEL = "baijiahao"
BASE = "http://127.0.0.1:32123"
URL = BASE + "/article/fake"


class Editor:
    def __init__(self):
        self.actions = []
        self.opened = []
        self.on_label = self.on_click = self.on_find = None
        self.captcha = False
        self.existing = False
        self.uploaded = 0
        self.matches = True
        self.url = BASE + "/editor"
        self.link = None
        self.control_owner = "agent"

    def goto(self, url):
        self.url = url
        self.opened.append(url)

    def call(self, fn, **kwargs):
        return fn(SimpleNamespace(url=self.url, evaluate=lambda *args: self.matches))

    def click(self, selector, labels):
        self.actions.append(labels[0])
        if self.on_click:
            self.on_click()
        return True

    def label(self, spec):
        if self.on_label:
            self.on_label()
        return {"ok": True}

    def find(self, spec, title):
        if self.on_find:
            self.on_find()
        return self.link


@pytest.fixture
def editor(tmp_path, monkeypatch):
    with engine().begin() as c:
        c.execute(text("TRUNCATE subject CASCADE"))
    page = Editor()
    page.item = _setup(tmp_path, monkeypatch, {"base": BASE})
    monkeypatch.setattr(browser, "get_session", lambda *a: pytest.fail("real browser"))
    monkeypatch.setattr(agent, "_pause", lambda *a: None)
    monkeypatch.setattr(
        agent,
        "_state",
        lambda p, spec: {
            "uploaded": p.uploaded,
            "existing_draft": p.existing,
            "captcha": p.captcha,
            "success": True,
        },
    )
    for helper in ("_fill_title", "_fill_body", "_upload", "_tags"):
        monkeypatch.setattr(agent, helper, lambda *args: {"ok": True})
    monkeypatch.setattr(agent, "_click", Editor.click)
    monkeypatch.setattr(agent, "_ai_label", Editor.label)
    monkeypatch.setattr(agent, "_find_link", Editor.find)
    yield page
    agent.config.cache_clear()


def run(page, account_id=None, fetcher=None, expected_identity=None):
    def offline(url):
        assert url == URL
        return {"ok": True, "status_code": 200, "title": TITLE, "text": BODY}

    with session_scope() as s:
        return agent.agent_publish(
            s,
            s.get(ContentItem, page.item),
            CHANNEL,
            sess=page,
            account_id=account_id,
            fetchers=(fetcher or offline,),
            expected_identity=expected_identity,
        )


def change_file(path, name, value):
    config = json.loads(path.read_text())
    root = config["targets"]["fake_bjh"] if "targets" in config else config["channels"][CHANNEL]
    root[name] = value
    path.write_text(json.dumps(config))


def change(tid, field):
    with session_scope() as other:
        other.execute(text("SET LOCAL lock_timeout = '400ms'"))
        item = other.get(ContentItem, tid)
        if field == "version":
            item.current_version += 1
        elif field == "review":
            item.status = "draft"
        elif field == "package":
            brief = deepcopy(item.brief)
            brief["packages"][CHANNEL]["body"] = "changed"
            item.brief = brief
        elif field == "receipt":
            pub = other.scalar(select(Publication).where(Publication.item_id == tid))
            pub.remote_url = BASE + "/other"
            pub.published_version = 1
            pub.remote_state = "pending"
        elif field == "operation":
            other.scalar(select(PublishOperation)).expected_outcome = {"mode": "draft"}
        else:
            acc = other.scalar(select(ChannelAccount))
            setattr(
                acc,
                field,
                {
                    "handle": "updated",
                    "role": "main",
                    "mode": "api",
                    "declaration_status": "not_required",
                    "status": "paused",
                }[field],
            )


@pytest.mark.parametrize(
    "field",
    [
        "version",
        "review",
        "package",
        "role",
        "mode",
        "declaration_status",
        "handle",
        "status",
        "operation",
        "receipt",
    ],
)
def test_precommit_rechecks_snapshot_after_form_entry(editor, field):
    editor.on_label = lambda: change(editor.item, field)
    with pytest.raises(agent.AgentPublishError):
        run(editor)
    assert not editor.actions


@pytest.mark.parametrize(
    "file,key,value",
    [
        ("targets.yaml", "submit_enabled", False),
        ("targets.yaml", "base_url", BASE + "/changed"),
        ("agent.yaml", "verified", False),
        ("agent.yaml", "editor_url", BASE + "/moved"),
        ("agent.yaml", "submit", {"text": ["different"]}),
    ],
)
def test_precommit_reloads_switches_and_editor_configuration(editor, tmp_path, file, key, value):
    editor.on_label = lambda: change_file(tmp_path / file, key, value)
    with pytest.raises((agent.AgentPublishError, WriteRefused)):
        run(editor)
    assert not editor.actions


def test_second_confirmation_requires_new_approval_check(editor, tmp_path):
    change_file(tmp_path / "agent.yaml", "submit", {"text": ["提交"], "confirm_text": ["确认"]})
    editor.on_click = lambda: change_file(tmp_path / "targets.yaml", "submit_enabled", False)
    with pytest.raises(agent.AgentPublishError):
        run(editor)
    assert editor.actions == ["提交"]
    # A possibly submitted work must not become a confirmed draft on a mode change.
    with pytest.raises(agent.AgentPublishError):
        run(editor)
    assert editor.actions == ["提交"]


def test_unknown_submission_is_bound_to_original_account(editor):
    assert run(editor)["status"] == "needs_verification"
    with session_scope() as s:
        acc = s.scalar(select(ChannelAccount))
        replacement = ChannelAccount(
            subject_id=acc.subject_id,
            channel_key=CHANNEL,
            handle="different",
            role="secondary",
            declaration_status="required",
        )
        s.add(replacement)
        s.flush()
        new_id = replacement.id
    editor.link = URL
    with pytest.raises(agent.AgentPublishError):
        run(editor, account_id=new_id)
    assert editor.actions == ["发布"] and len(editor.opened) == 1
    with session_scope() as s:
        assert s.scalar(select(Publication)).remote_url is None


def test_unresolved_attempt_cannot_rebind_package_even_at_same_version(editor):
    editor.captcha = True
    assert run(editor)["status"] == "paused"
    change(editor.item, "package")
    editor.captcha = False
    with pytest.raises(agent.AgentPublishError):
        run(editor)
    assert not editor.actions and len(editor.opened) == 1


def test_two_different_items_cannot_share_editor_concurrently(editor):
    page2 = Editor()
    with session_scope() as s:
        item = s.get(ContentItem, editor.item)
        other = ContentItem(
            subject_id=item.subject_id, current_version=1, status="ready", brief=item.brief
        )
        s.add(other)
        s.flush()
        page2.item = other.id
        source = s.scalar(select(ContentVersion))
        s.add(
            ContentVersion(
                item_id=other.id,
                version=1,
                title=source.title,
                body_html=source.body_html,
                check_report=source.check_report,
            )
        )

    def conflict():
        with pytest.raises(agent.AgentPublishError, match="busy"):
            run(page2)

    editor.on_label = conflict
    assert run(editor)["status"] == "needs_verification"
    assert not page2.actions and not page2.opened


def test_required_label_may_not_be_omitted_by_step_order(editor, tmp_path):
    change_file(tmp_path / "agent.yaml", "steps", ["title", "body", "images"])
    with pytest.raises(agent.AgentPublishError):
        run(editor)
    assert not editor.opened and not editor.actions


def test_production_requires_explicit_browser_account(editor, tmp_path):
    change_file(tmp_path / "targets.yaml", "environment", "production")
    with pytest.raises(agent.AgentPublishError):
        run(editor)
    assert not editor.opened and not editor.actions


@pytest.mark.parametrize("control", ["human", "wrong_origin"])
def test_page_control_is_rechecked_before_commit(editor, control):
    def handoff():
        if control == "human":
            editor.control_owner = "human"
        else:
            editor.url = "https://example.org/other"

    editor.on_label = handoff
    with pytest.raises(agent.AgentPublishError):
        run(editor)
    assert not editor.actions


@pytest.mark.parametrize("existing,uploaded", [(True, 0), (False, 2)])
def test_old_editor_material_is_never_discarded_or_reused(editor, existing, uploaded):
    editor.existing = existing
    editor.uploaded = uploaded
    result = run(editor)
    assert result["status"] == "paused" and result["reason"] == "existing_draft"
    assert not editor.actions
    editor.existing, editor.uploaded = False, 0
    assert run(editor)["status"] == "needs_verification"
    editor.link = URL
    assert run(editor)["status"] == "done"
    assert run(editor)["status"] == "already_published"
    assert editor.actions == ["发布"]


def test_final_form_mismatch_pauses_before_commit(editor):
    editor.matches = False
    result = run(editor)
    assert result["status"] == "paused" and result["reason"] == "editor_mismatch"
    assert not editor.actions
    with session_scope() as s:
        assert s.scalar(select(PublishOperation)).phase not in {"committing", "committed"}


def test_required_label_must_not_be_skipped(editor, monkeypatch):
    monkeypatch.setattr(agent, "_ai_label", lambda *a: {"ok": True, "skipped": True})
    assert run(editor)["status"] == "failed"
    assert not editor.actions


def test_optional_skipped_label_is_not_reported_as_applied(editor):
    change(editor.item, "declaration_status")
    editor.link = URL
    assert run(editor)["status"] == "done"
    with session_scope() as s:
        declaration = s.scalar(select(Publication)).declaration
        assert declaration["actual_result"] == "not_applied" and declaration["methods"] == []


def test_readback_account_change_requires_verification_without_reclick(editor):
    def conflict(url):
        change(editor.item, "handle")
        return {"ok": True, "status_code": 200, "title": TITLE, "text": BODY}

    editor.link = URL
    result = run(editor, fetcher=conflict)
    assert result["status"] == "needs_verification" and result["reason"] == "receipt_conflict"
    with pytest.raises(agent.AgentPublishError):
        run(editor)
    assert editor.actions == ["发布"]
    with session_scope() as s:
        assert s.scalar(select(Publication)).remote_url is None
        op = s.scalar(select(PublishOperation))
        assert op.phase == "committed" and op.status == "unknown"


def test_profile_guard_shared_with_login_window_and_released_on_exception(editor, tmp_path):
    with session_scope() as s:
        account = s.scalar(select(ChannelAccount))
        profile = agent.profile_for(CHANNEL, account)
    with pytest.raises(RuntimeError), agent.profile_guard(profile):
        with pytest.raises(agent.AgentPublishError, match="busy") as exc:
            run(editor)
        assert profile not in str(exc.value)
        with agent.profile_guard("different"):
            assert not editor.opened
        raise RuntimeError("synthetic")
    directory = tmp_path / ".geo-publish-locks"
    assert directory.is_dir() and all(profile not in p.name for p in directory.iterdir())
    assert run(editor)["status"] == "needs_verification"


@pytest.mark.parametrize(
    "field, value",
    [("editor_url", "https://example.org/other"), ("steps", ["title", "body", "ai_label"])],
)
def test_invalid_configuration_refused_before_browser(editor, tmp_path, field, value):
    change_file(tmp_path / "agent.yaml", field, value)
    with pytest.raises(agent.AgentPublishError):
        run(editor)
    assert not editor.opened and not editor.actions


def test_saved_draft_cannot_be_rebound_for_submission(editor, tmp_path):
    target = tmp_path / "targets.yaml"
    change_file(target, "submit_enabled", False)
    assert run(editor)["status"] == "draft_saved"
    change_file(target, "submit_enabled", True)
    change(editor.item, "package")
    with pytest.raises(agent.AgentPublishError):
        run(editor)
    assert editor.actions == ["存草稿"] and len(editor.opened) == 1


def test_unconfirmed_secondary_click_remains_unknown(editor, monkeypatch, tmp_path):
    change_file(tmp_path / "agent.yaml", "submit", {"text": ["提交"], "confirm_text": ["确定"]})

    def first_click_only(page, selector, labels):
        if labels == ["确定"]:
            return False
        return page.click(selector, labels)

    monkeypatch.setattr(agent, "_click", first_click_only)
    editor.link = URL
    result = run(editor)
    assert result["status"] == "needs_verification" and result["reason"] == "confirmation_missing"
    assert editor.actions == ["提交"]
    with session_scope() as s:
        assert s.scalar(select(Publication)).remote_url is None


@pytest.mark.parametrize(
    "result", [{"manage_url": "https://example.org/other"}, {"api_path": "//example.org/other"}]
)
def test_management_reads_cannot_switch_origin(editor, tmp_path, result):
    change_file(tmp_path / "agent.yaml", "result", result)
    with pytest.raises(agent.AgentPublishError):
        run(editor)
    assert not editor.opened and not editor.actions


def test_browser_checks_local_markup_without_persisting_form_content(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "PROFILES_DIR", tmp_path / "profiles")
    page = browser.BrowserSession("synthetic", headless=True)
    spec = {
        "title": {"selector": "#t"},
        "body": {"selector": "#b"},
        "images": {"done_selector": ".file"},
        "ai_label": {"checked_selector": "#check"},
    }
    data = {"title": "示例", "text": "line one\nline two", "files": ["fake"]}
    markup = '<input id=t value="示例"><div id=b><p>line one</p><p>line two</p></div><i class=file></i><span id=check>已声明</span>'
    try:
        page.call(lambda p: p.set_content(markup))
        state = agent._state(page, spec)
        assert state["existing_draft"] and "line one" not in str(state)
        assert agent._matches(page, spec, data, True)
        for selector in ("#t", "#b", ".file", "#check"):
            page.call(lambda p, sel=selector: p.locator(sel).evaluate("el => el.remove()"))
            assert not agent._matches(page, spec, data, True)
            page.call(lambda p: p.set_content(markup))
    finally:
        page.close()


@pytest.mark.parametrize(
    "field", ["handle", "package", "submit_enabled", "review", "default_account"]
)
def test_queue_identity_cannot_change_before_start(editor, tmp_path, field):
    with session_scope() as s:
        frozen = agent.expected_identity(s, s.get(ContentItem, editor.item), CHANNEL)
    if field == "submit_enabled":
        change_file(tmp_path / "targets.yaml", "submit_enabled", False)
    elif field == "default_account":
        with session_scope() as s:
            old = s.scalar(select(ChannelAccount))
            old.status = "paused"
            s.add(
                ChannelAccount(
                    subject_id=old.subject_id,
                    channel_key=CHANNEL,
                    handle="replacement",
                    role="secondary",
                    declaration_status="required",
                )
            )
    else:
        change(editor.item, field)
    with pytest.raises(agent.AgentPublishError, match="queue_changed"):
        run(editor, expected_identity=frozen)
    assert not editor.opened and not editor.actions
    with session_scope() as s:
        assert s.scalar(select(PublishOperation)) is None


def test_queue_identity_can_only_be_used_with_fresh_matching_approvals(editor):
    with session_scope() as s:
        frozen = agent.expected_identity(s, s.get(ContentItem, editor.item), CHANNEL)
    assert len(frozen) == 64 and TITLE not in frozen and BODY not in frozen
    assert run(editor, expected_identity=frozen)["status"] == "needs_verification"
    assert editor.actions == ["发布"]


def test_subject_capacity_cannot_be_raced_across_profiles(editor):
    with session_scope() as s:
        sid = s.get(ContentItem, editor.item).subject_id
    with agent._exclusive(f"subject:{sid}"), pytest.raises(agent.AgentPublishError, match="busy"):
        run(editor)
    assert not editor.actions


def test_unresolved_submit_blocks_next_item_until_reconciled(editor):
    with session_scope() as s:
        sid = s.get(ContentItem, editor.item).subject_id
        other = ContentItem(subject_id=sid)
        s.add(other)
        s.flush()
        pub = Publication(item_id=other.id, target_key=CHANNEL, slug="pending")
        s.add(pub)
        s.flush()
        op = PublishOperation(
            publication_id=pub.id,
            kind="agent",
            phase="committing",
            status="unknown",
            target_version=1,
            expected_outcome={"mode": "submit"},
        )
        s.add(op)
        s.flush()
        oid = op.id
    with pytest.raises(agent.AgentPublishError, match="pending_submit"):
        run(editor)
    assert not editor.actions
    with session_scope() as s:
        s.get(PublishOperation, oid).status = "done"
    assert run(editor)["status"] == "needs_verification"
