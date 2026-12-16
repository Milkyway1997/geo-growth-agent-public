from alembic import context

from geo.storage.db import engine
from geo.storage.models import Base

target_metadata = Base.metadata


def run_migrations_online() -> None:
    with engine().connect() as conn:
        context.configure(connection=conn, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()
