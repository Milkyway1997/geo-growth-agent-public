"""Create a locally configured subject without importing data or calling a model."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from geo.envfile import load_env
from geo.storage.db import session_scope
from geo.subjects.bootstrap import configured_subject
from geo.subjects.catalog import create


def main() -> None:
    load_env()
    try:
        settings = configured_subject()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    with session_scope() as session:
        result = create(
            session,
            name=settings.name,
            website=settings.website,
            region=settings.region,
            kind="business",
            business_type=None,
        )
    print("Subject created." if result else "Existing subject left unchanged.")


if __name__ == "__main__":
    main()
