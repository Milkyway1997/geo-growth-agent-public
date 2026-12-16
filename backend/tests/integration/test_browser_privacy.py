"""Synthetic pages in a fresh temporary profile, without navigation or live credentials."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from geo.runners import browser
from geo.tools.browser_tools import register_browser_tools
from geo.tools.contracts import Status, ToolContext, ToolRegistry


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "PROFILES_DIR", tmp_path)
    sess = browser.BrowserSession("synthetic", headless=True)
    try:
        sess.call(
            lambda page: page.set_content("""
          <html><body>
             <p>Public heading</p>
             <input type="text" id="query" value="sample-input">
             <input type="password" id="protected" value="sample-private">
             <input autocomplete="one-time-code" id="confirm" value="sample-code">
             <textarea id="area">sample-draft</textarea>
             <div contenteditable="true" id="editor">sample-editor</div>
             <button>Continue</button>
          </body></html>""")
        )
        yield sess
    finally:
        sess.close()


def test_form_values_excluded_from_observations_and_extraction(session):
    observation = session.observe()
    visible = session.extract_text()
    assert "Public heading" in visible and "Continue" in observation["text"]
    assert "sample-" not in json.dumps(observation) + visible
    assert not session.extract_text("#area") and not session.extract_text("#editor")
    refs = {e["name"]: e["ref"] for e in observation["elements"]}
    session.act("fill", refs["query"], "synthetic text")
    assert session.call(lambda p: p.input_value("#query")) == "synthetic text"


def test_credential_fields_require_human_control(session):
    tools = ToolRegistry()
    register_browser_tools(tools, session)
    refs = {e["name"]: e["ref"] for e in session.observe()["elements"]}
    for field in ("protected", "confirm"):
        result = tools.execute(
            "browser_act",
            json.dumps({"action": "fill", "ref": refs[field], "text": "fixture"}),
            ToolContext(),
            "1",
        )
        assert result.status == Status.NEEDS_USER
    assert session.call(lambda p: p.input_value("#protected")) == "sample-private"


def test_human_takeover_rechecked_when_browser_action_runs(session):
    session.take_control()
    try:
        with pytest.raises(PermissionError):
            session.observe()
        with pytest.raises(PermissionError):
            session.extract_text()
    finally:
        session.return_control()
    assert session.observe()["elements"]


def test_expired_queue_entry_cannot_execute_later(session):
    started, release = threading.Event(), threading.Event()
    executed = []

    def waiting(page):
        started.set()
        assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(session.call, waiting)
        try:
            assert started.wait(3)
            with pytest.raises(TimeoutError):
                session.call(lambda _: executed.append("expired"), timeout=0.05)
        finally:
            release.set()
        holder.result(timeout=3)
    session.call(lambda _: executed.append("current"))
    assert executed == ["current"]


def test_close_is_idempotent_and_late_calls_do_not_queue(session):
    session.close()
    session.close()
    with pytest.raises(RuntimeError):
        session.call(lambda _: None, timeout=0.05)


def test_failed_start_releases_driver_and_uses_private_profile(monkeypatch, tmp_path):
    stopped = threading.Event()

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic launch failure")

    driver = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=fail),
        stop=stopped.set,
    )
    monkeypatch.setattr(browser, "PROFILES_DIR", tmp_path)
    monkeypatch.setattr(browser, "sync_playwright", lambda: SimpleNamespace(start=lambda: driver))
    with pytest.raises(RuntimeError):
        browser.BrowserSession("controlled")
    assert stopped.wait(timeout=1)
    assert (tmp_path / "controlled").stat().st_mode & 0o077 == 0


def test_queued_action_expires_if_control_changed_hands(monkeypatch, session):
    refs = {entry["name"]: entry["ref"] for entry in session.observe()["elements"]}
    original = session.call

    def handover_before_running(fn):
        session.take_control()
        session.return_control()
        return original(fn)

    monkeypatch.setattr(session, "call", handover_before_running)
    with pytest.raises(PermissionError):
        session.act("fill", refs["query"], "expired")
    assert original(lambda p: p.input_value("#query")) == "sample-input"
