"""浏览器启动参数：显式可执行文件优先，其次系统浏览器 channel（GEO_BROWSER_CHANNEL=chrome）。"""

from geo.runners.browser import launch_options


def test_default_uses_playwright_chromium():
    o = launch_options(False)
    assert "executable_path" not in o and "channel" not in o
    assert o["headless"] is False


def test_channel_can_select_system_chrome():
    o = launch_options(False, channel="chrome")
    assert o["channel"] == "chrome" and "executable_path" not in o


def test_explicit_executable_wins_over_channel():
    o = launch_options(False, chromium="/tmp/chrome", channel="chrome")
    assert o["executable_path"] == "/tmp/chrome" and "channel" not in o


def test_each_profile_requires_chromium_sandbox():
    for headless in (False, True):
        opts = launch_options(headless)
        assert opts.get("chromium_sandbox") is True
        assert "--no-sandbox" not in opts.get("args", [])


def test_anonymous_readback_never_retries_unsandboxed(monkeypatch):
    from types import SimpleNamespace

    from playwright import sync_api

    from geo.publish.manual import fetch_rendered

    launches = []

    def unavailable(**kwargs):
        launches.append(kwargs)
        raise RuntimeError("sandbox unavailable")

    class Browser:
        def __enter__(self):
            return SimpleNamespace(chromium=SimpleNamespace(launch=unavailable))

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(sync_api, "sync_playwright", Browser)
    result = fetch_rendered("https://example.invalid/article")
    assert result["ok"] is False and len(launches) == 1
    assert launches[0].get("chromium_sandbox") is True
    assert "--no-sandbox" not in launches[0].get("args", [])
