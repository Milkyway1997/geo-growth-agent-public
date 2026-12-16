from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

DEFAULT_URL = "postgresql+psycopg://geo:geo@127.0.0.1:55449/geo_public"


def database_url() -> str:
    return os.environ.get("GEO_DATABASE_URL", DEFAULT_URL)


_engine = None


def engine():
    global _engine
    if _engine is None:
        _engine = create_engine(database_url(), pool_pre_ping=True)
    return _engine


@contextmanager
def session_scope() -> Iterator[Session]:
    s = sessionmaker(engine(), expire_on_commit=False)()
    try:
        yield s
        s.commit()
    except BaseException:
        s.rollback()
        raise
    finally:
        s.close()
