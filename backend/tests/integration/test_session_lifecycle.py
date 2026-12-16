from types import SimpleNamespace

from fastapi.testclient import TestClient

import geo.api.app as api
from geo.runners import browser
from geo.runtime.worker import Worker


def test_dashboard_status_does_not_start_browser_or_read_unowned_frames(monkeypatch):
    seen = []

    def create(profile):
        seen.append(profile)
        return SimpleNamespace(
            closed=False, profile=profile, control_owner="agent", screenshot_b64=lambda: "fake"
        )

    monkeypatch.setattr(api, "_worker", Worker())
    monkeypatch.setattr(browser, "get_session", create)
    c = TestClient(api.app)
    info = c.get("/api/session")
    assert info.status_code == 200
    assert not seen
    assert info.json()["active"] is False
    assert c.get("/api/session/frame").status_code == 409
    assert not seen
    api._worker.get_session()
    assert c.get("/api/session/frame").status_code == 409
    assert c.get("/api/session").json()["active"] is True


def test_disabled_worker_is_explicit_and_shutdown_releases_profiles(monkeypatch):
    closed = []
    monkeypatch.setenv("GEO_START_WORKER", "0")
    monkeypatch.setattr(api, "_worker", None)
    monkeypatch.setattr(browser, "close_all_sessions", lambda: closed.append(True))
    with TestClient(api.app) as c:
        info = c.get("/api/session")
        assert info.status_code == 200 and info.json()["worker_enabled"] is False
        assert c.post("/api/session/takeover").status_code == 503
    assert closed == [True]


def test_lifespan_resets_stopped_worker(monkeypatch):
    monkeypatch.setenv("GEO_START_WORKER", "1")
    monkeypatch.setattr(Worker, "start", lambda self: None)
    monkeypatch.setattr(api, "_worker", None)
    with TestClient(api.app):
        assert api._worker is not None
    assert api._worker is None
