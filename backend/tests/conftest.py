"""Keep destructive fixtures and paid provider tests opt-in and isolated."""

import os
import tempfile
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url


def pytest_configure(config):
    live = (config.option.markexpr or "").strip() == "live"
    env = "GEO_LIVE_TEST_DATABASE_URL" if live else "GEO_TEST_DATABASE_URL"
    url = os.getenv(env, "")
    import re

    if (
        not url
        or not re.fullmatch(r"[A-Za-z0-9_]+_test", make_url(url).database or "")
        or make_url(url).query
        or make_url(url).get_backend_name() != "postgresql"
    ):
        raise pytest.UsageError(
            f"Set {env} to a disposable PostgreSQL database ending in _test (no query overrides)."
        )
    if not live:
        config.option.markexpr = (
            f"({config.option.markexpr}) and not live" if config.option.markexpr else "not live"
        )
        os.environ["GEO_SKIP_DOTENV"] = "1"
        for name in list(os.environ):
            if name.endswith(("_API_KEY", "_MODEL", "_BASE_URL")) or name in {
                "GEO_SUBJECT_NAME",
                "GEO_SUBJECT_WEBSITE",
                "GEO_SUBJECT_REGION",
                "GEO_QUERY_LANGUAGE",
                "GEO_RUNTIME_PROVIDER",
                "GEO_API_SURFACES",
                "GEO_NOTIFY_WEBHOOK",
                "GEO_NOTIFY_SECRET",
                "GEO_API_TOKEN",
            }:
                os.environ.pop(name)
    else:
        from geo.envfile import load_env

        load_env()
    os.environ["GEO_DATABASE_URL"] = url
    workspace = tempfile.TemporaryDirectory()
    config.add_cleanup(workspace.cleanup)
    root = Path(workspace.name)
    os.environ.update(
        GEO_PROFILES_DIR=str(root / "profiles"),
        GEO_MEDIA_DIR=str(root / "media"),
        GEO_PACING_STATE=str(root / "pacing.json"),
        GEO_AUTO_RETEST="0",
        GEO_AUTO_RESUME="0",
        GEO_RETEST_API_BASELINE="0",
        GEO_RETRIEVAL_WEEKLY="0",
        GEO_START_SCHEDULER="0",
    )
    if not live:
        os.environ["GEO_PACING_SCALE"] = "0"
    if not os.getenv("GEO_BROWSER_CHANNEL") and Path("/usr/bin/chromium").exists():
        os.environ.setdefault("GEO_CHROMIUM_PATH", "/usr/bin/chromium")
