"""Initialize the database by creating all tables via SQLAlchemy metadata.
Uses Base.metadata.create_all directly (avoids alembic shadowing issue)."""
import asyncio
import os
import sys

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./local.db"
os.environ["STORAGE_DIR"] = "../storage"

sys.path.insert(0, ".")


async def init():
    from sqlalchemy.ext.asyncio import create_async_engine
    from app.db import Base
    from app import models  # noqa: F401 - register all models

    engine = create_async_engine(
        "sqlite+aiosqlite:///./local.db",
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()
    print("Database tables created successfully!")


if __name__ == "__main__":
    asyncio.run(init())

