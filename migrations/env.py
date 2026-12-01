import os

from alembic import context

from app.database import database_engine
from app.models import Base


def run_migrations():
    # SQLite cannot alter CHECK constraints, so batch migrations rebuild
    # tables copy-and-rename. The rebuild's DROP of a parent table fails
    # under immediate foreign-key enforcement whenever child rows exist
    # (article_sources -> sources), and the enforcement toggle is a no-op
    # inside a transaction. SQLite's documented procedure for table
    # rebuilds is to run with enforcement off, so migration connections
    # opt out at connect time. The opt-out is scoped: the migration
    # engine is disposed and the flag dropped before returning, because
    # the scheduler runs migrations in-process and runtime connections
    # must keep enforcement.
    os.environ["KASTLE_DB_DISABLE_FK"] = "1"
    engine = database_engine()
    try:
        with engine.begin() as connection:
            context.configure(
                connection=connection,
                target_metadata=Base.metadata,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()
        os.environ.pop("KASTLE_DB_DISABLE_FK", None)


if context.is_offline_mode():
    raise RuntimeError("Offline migration mode is not supported")
run_migrations()
