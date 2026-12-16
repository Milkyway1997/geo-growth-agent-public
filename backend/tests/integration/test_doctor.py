"""Environment diagnostics with isolated settings and no browser navigation."""

import runpy
import sys
from pathlib import Path

import pytest

from geo.runners import browser
from geo.storage import db

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "doctor.py"


@pytest.fixture(autouse=True)
def restore_import_path(monkeypatch):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "argv", [str(SCRIPT)])


def test_database_diagnostics_never_echo_connection_details(monkeypatch, capsys):
    def unavailable():
        raise RuntimeError("private fixture address")

    monkeypatch.setattr(db, "engine", unavailable)
    runpy.run_path(str(SCRIPT))
    out = capsys.readouterr().out
    assert "private fixture address" not in out
    assert "数据库不可用" in out and "RuntimeError" in out


def test_unavailable_browser_does_not_claim_a_locked_profile(monkeypatch, capsys):
    def unavailable(name):
        raise RuntimeError("private fixture path")

    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--login"])
    monkeypatch.setattr(browser, "BrowserSession", unavailable)
    runpy.run_path(str(SCRIPT))
    out = capsys.readouterr().out
    assert "private fixture path" not in out and "正被另一个进程占用" not in out
    assert "Chromium" in out and "沙箱支持" in out and "RuntimeError" in out
