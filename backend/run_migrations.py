"""Run alembic migrations with SQLite async."""
import asyncio
import os
import sys

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./local.db"
os.environ["STORAGE_DIR"] = "../storage"

sys.path.insert(0, ".")

from alembic.config import Config
from alembic import command

cfg = Config("alembic.ini")
cfg.set_main_option("sqlalchemy.url", "sqlite+aiosqlite:///./local.db")


async def run_async_migrations():
    """Run migrations using the async engine."""
    from sqlalchemy.ext.asyncio import create_async_engine, AsyncConnection
    from sqlalchemy import pool
    from alembic import context

    from app.db import Base
    from app import models  # noqa: F401

    connectable = create_async_engine(
        "sqlite+aiosqlite:///./local.db",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(_run_migrations)

    await connectable.dispose()
    print("Migrations completed successfully!")


def _run_migrations(connection):
    from alembic import context

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", "sqlite+aiosqlite:///./local.db")

    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
    )

    with context.begin_transaction():
        context.run_migrations()


if __name__ == "__main__":
    asyncio.run(run_async_migrations())

