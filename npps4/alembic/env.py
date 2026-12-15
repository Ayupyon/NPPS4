import asyncio
import contextlib
import os.path
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import context
from alembic.ddl.sqlite import SQLiteImpl

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
import npps4.db.main as npps4_model
import npps4.db.marathon
import npps4.db.score_match
import npps4.db.team_duty
import npps4.system.challenge_festival.tables
import npps4.system.medley.tables
import npps4.config.config as npps4_config
import npps4.evloop

target_metadata = [
    npps4_model.common.Base.metadata,
    npps4.db.team_duty.metadata,
    npps4.system.medley.tables.Base.metadata,
    npps4.system.challenge_festival.tables.Base.metadata,
]

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = npps4_config.get_database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    # https://github.com/sqlalchemy/alembic/issues/1655
    SQLiteImpl.transactional_ddl = True
    url = make_url(npps4_config.get_database_url())
    connect_args = {"autocommit": False} if url.get_backend_name() == "sqlite" else {}
    connectable = create_async_engine(url, poolclass=pool.NullPool, echo=True, connect_args=connect_args)

    if connectable.dialect.name == "sqlite":
        # Unfortunately we have to set WAL journaling mode manually.
        # See these issues:
        # https://github.com/sqlalchemy/sqlalchemy/issues/12585
        # https://github.com/omnilib/aiosqlite/pull/312
        import sqlite3  # Import it here to improve migration startup times on non-SQLite3

        assert connectable.url.database
        dbfile = os.path.join(npps4_config.ROOT_DIR, connectable.url.database)
        with contextlib.closing(sqlite3.connect(dbfile, isolation_level=None)) as db:
            db.execute("PRAGMA journal_mode=WAL")

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    asyncio.run(run_async_migrations(), loop_factory=npps4.evloop.new_event_loop)


if context.is_offline_mode():
    run_migrations_offline()
elif config.attributes.get("connection") is not None:
    do_run_migrations(config.attributes["connection"])
else:
    run_migrations_online()
