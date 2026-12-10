import logging
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        from app.config import get_settings

        settings = get_settings()
        connect_args: dict[str, Any] = {}
        if settings.database_url.startswith("sqlite"):
            connect_args["check_same_thread"] = False
        _engine = create_async_engine(
            settings.database_url,
            echo=False,
            future=True,
            connect_args=connect_args,
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            expire_on_commit=False,
            class_=AsyncSession,
        )
    return _session_factory


def set_engine_for_testing(engine: AsyncEngine) -> None:
    global _engine, _session_factory
    _engine = engine
    _session_factory = async_sessionmaker(
        bind=engine,
        expire_on_commit=False,
        class_=AsyncSession,
    )


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
        finally:
            await session.close()


async def init_db() -> None:
    from app.models import register_all  # noqa: F401

    engine = get_engine()
    # Apply pending Alembic migrations FIRST (the Docker image runs
    # ``alembic upgrade head`` before uvicorn; mirror that for local/dev
    # runs). ``create_all`` below cannot ALTER existing tables, so a
    # database that predates a migration (e.g. one missing 0009's
    # ``meetings.processing_stage``) would silently lack the new column
    # and the pipeline would crash on every stage write.
    await _apply_pending_migrations()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # Self-heal the exact drift observed in the wild: a DB created via
    # ``create_all`` before migration 0009 existed has neither the
    # ``processing_stage`` column nor an ``alembic_version`` row, so
    # ``alembic upgrade head`` cannot run (0001's ``create_table`` would
    # collide with the existing tables). Add the missing column directly
    # so the pipeline's stage writes work even in that degraded state.
    await _heal_missing_processing_stage(engine)
    # Phase 8 (migration 0011) stores the platform meeting id / participant
    # join links on the final Meeting/Participant rows. A ``create_all``
    # database that predates 0011 is missing these columns the same way
    # (no ``alembic_version`` row means the upgrade aborts at 0001). Without
    # them every ``SELECT * FROM meetings`` — and therefore the Dashboard
    # list — fails with "no such column: meetings.external_meeting_id".
    await _heal_missing_live_link_columns(engine)


async def _apply_pending_migrations() -> None:
    """Best-effort ``alembic upgrade head`` (mirrors the Docker image).

    The Dockerfile runs ``alembic upgrade head`` before uvicorn; local
    runs never did, which is how ``local.db`` ended up missing migration
    0009's ``processing_stage`` column and the pipeline crashed on every
    stage write. This runs the same command as a subprocess.

    Why a subprocess and not an in-process alembic call: the project's
    ``backend/alembic/`` migration-scripts directory shadows the
    installed ``alembic`` package when the CWD is on ``sys.path`` (e.g.
    ``python -m uvicorn``), so ``from alembic import context`` resolves
    to the wrong module. The ``alembic`` console script does not have
    that problem, and it is exactly what the Docker image invokes.

    A failure is logged and tolerated: ``create_all`` still guarantees
    the current models' tables exist, and
    :func:`_heal_missing_processing_stage` covers the observed drift.
    """
    log = logging.getLogger("ama.db")
    try:
        import os
        import subprocess
        import sys

        from app.config import get_settings

        backend_dir = Path(__file__).resolve().parent.parent
        bin_dir = Path(sys.executable).parent
        alembic_bin = bin_dir / ("alembic.exe" if os.name == "nt" else "alembic")
        if not alembic_bin.exists():
            raise FileNotFoundError(f"alembic not found at {alembic_bin}")
        # Pin the target URL so a shell-exported ``DATABASE_URL`` (which
        # ``env.py`` prefers) can never point the subprocess at a
        # different database than the one this process is using.
        env = {**os.environ, "DATABASE_URL": get_settings().database_url}
        proc = subprocess.run(
            [str(alembic_bin), "upgrade", "head"],
            cwd=str(backend_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr[-2000:] or proc.stdout[-2000:])
        log.info(
            "migrations.applied",
            extra={"output": (proc.stdout or "").strip()[-500:]},
        )
    except Exception as exc:  # noqa: BLE001 - never block startup on drift
        log.warning("migrations.skipped", extra={"error": str(exc)})


async def _heal_missing_processing_stage(engine: AsyncEngine) -> None:
    """Add ``meetings.processing_stage`` if a legacy DB is missing it.

    Idempotent: checks column existence before altering. Logs the heal
    so the exact root cause (schema drift) is visible in the startup log.
    """
    log = logging.getLogger("ama.db")
    try:
        import sqlalchemy as sa

        async with engine.begin() as conn:

            def _heal(sync_conn) -> None:
                inspector = sa.inspect(sync_conn)
                if "meetings" not in inspector.get_table_names():
                    return
                cols = {c["name"] for c in inspector.get_columns("meetings")}
                if "processing_stage" not in cols:
                    sync_conn.execute(
                        sa.text(
                            "ALTER TABLE meetings "
                            "ADD COLUMN processing_stage VARCHAR(64)"
                        )
                    )
                    log.info("migrations.healed_processing_stage")

            await conn.run_sync(_heal)
    except Exception as exc:  # noqa: BLE001 - heal is best-effort
        log.warning("migrations.heal_failed", extra={"error": str(exc)})


# Phase 8 (migration 0011) link columns and their SQLite type names.
_LIVE_LINK_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "meetings": [("external_meeting_id", "VARCHAR(256)")],
    "participants": [
        ("participant_id", "VARCHAR(256)"),
        ("participant_link", "VARCHAR(1024)"),
    ],
}


async def _heal_missing_live_link_columns(engine: AsyncEngine) -> None:
    """Add the Phase 8 (0011) link columns if a legacy DB is missing them.

    Idempotent: checks column existence before altering. Mirrors
    :func:`_heal_missing_processing_stage` for a ``create_all`` database
    that predates migration 0011 — such a DB has no ``alembic_version``
    row, so ``alembic upgrade head`` aborts at the initial migration and
    the ``meetings.external_meeting_id`` / ``participants.participant_id`` /
    ``participants.participant_link`` columns stay absent. Without them
    every ``SELECT * FROM meetings`` (and therefore the Dashboard list)
    raises "no such column: meetings.external_meeting_id".
    """
    log = logging.getLogger("ama.db")
    try:
        import sqlalchemy as sa

        async with engine.begin() as conn:

            def _heal(sync_conn) -> None:
                inspector = sa.inspect(sync_conn)
                for table, columns in _LIVE_LINK_COLUMNS.items():
                    if table not in inspector.get_table_names():
                        continue
                    existing = {c["name"] for c in inspector.get_columns(table)}
                    missing = [name for name, _ in columns if name not in existing]
                    if not missing:
                        continue
                    # SQLite allows only ONE ADD COLUMN per ALTER TABLE,
                    # so emit a separate statement per missing column.
                    for name in missing:
                        typ = next(t for c, t in columns if c == name)
                        sync_conn.execute(
                            sa.text(
                                f"ALTER TABLE {table} ADD COLUMN {name} {typ}"
                            )
                        )
                    log.info(
                        "migrations.healed_live_links",
                        extra={"table": table, "columns": missing},
                    )

            await conn.run_sync(_heal)
    except Exception as exc:  # noqa: BLE001 - heal is best-effort
        log.warning(
            "migrations.heal_live_links_failed", extra={"error": str(exc)}
        )


async def close_db() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
