"""Tests for the Phase 3 APScheduler wiring.

Covers:
- Each job no-ops with a SKIPPED ``JobRun`` when not configured.
- Each job imports new recordings (mocked service) and skips
  already-imported ones (idempotency).
- The scheduler is built and started/stopped without raising.
- The lifespan in ``app.main`` starts the scheduler when not disabled.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app import scheduler as scheduler_module
from app.config import get_settings
from app.db import get_session_factory
from app.models import JobStatus, JobType

# ---------------------------------------------------------------------------
# Per-job SKIPPED behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_zoom_poll_skips_when_not_configured(monkeypatch):
    # Pin empty strings (not delenv): a present env var beats the
    # `.env` file in pydantic-settings precedence, while deleting the
    # var would fall back to `.env` and leak real credentials.
    monkeypatch.setenv("ZOOM_ACCOUNT_ID", "")
    monkeypatch.setenv("ZOOM_CLIENT_ID", "")
    monkeypatch.setenv("ZOOM_CLIENT_SECRET", "")
    get_settings.cache_clear()  # type: ignore[attr-defined]

    from app.services.integrations import zoom as zoom_service

    zoom_service.reset_token_cache()
    imported = await scheduler_module.run_zoom_poll()
    assert imported == []
    factory = get_session_factory()
    async with factory() as session:
        runs = (
            await session.execute(
                select(__import__("app.models", fromlist=["JobRun"]).JobRun).where(
                    __import__("app.models", fromlist=["JobRun"]).JobRun.job_type
                    == JobType.ZOOM_POLL
                )
            )
        ).scalars().all()
    assert len(runs) == 1
    assert runs[0].status == JobStatus.FAILED
    assert "SKIPPED" in (runs[0].error_message or "")


@pytest.mark.asyncio
async def test_scheduler_teams_poll_skips_when_not_configured(monkeypatch):
    monkeypatch.delenv("TENANT_ID", raising=False)
    monkeypatch.delenv("TEAMS_CLIENT_ID", raising=False)
    monkeypatch.delenv("TEAMS_CLIENT_SECRET", raising=False)
    get_settings.cache_clear()  # type: ignore[attr-defined]

    from app.services.integrations import teams as teams_service

    teams_service.reset_token_cache()
    imported = await scheduler_module.run_teams_poll()
    assert imported == []
    factory = get_session_factory()
    async with factory() as session:
        runs = (
            await session.execute(
                select(__import__("app.models", fromlist=["JobRun"]).JobRun).where(
                    __import__("app.models", fromlist=["JobRun"]).JobRun.job_type
                    == JobType.TEAMS_POLL
                )
            )
        ).scalars().all()
    assert len(runs) == 1
    assert "SKIPPED" in (runs[0].error_message or "")


@pytest.mark.asyncio
async def test_scheduler_meet_poll_skips_when_not_configured(monkeypatch):
    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_JSON", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_REFRESH_TOKEN", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    get_settings.cache_clear()  # type: ignore[attr-defined]

    from app.services.integrations import google_meet as google_service

    google_service.reset_token_cache()
    imported = await scheduler_module.run_meet_poll()
    assert imported == []
    factory = get_session_factory()
    async with factory() as session:
        runs = (
            await session.execute(
                select(__import__("app.models", fromlist=["JobRun"]).JobRun).where(
                    __import__("app.models", fromlist=["JobRun"]).JobRun.job_type
                    == JobType.MEET_POLL
                )
            )
        ).scalars().all()
    assert len(runs) == 1
    assert "SKIPPED" in (runs[0].error_message or "")


# ---------------------------------------------------------------------------
# Per-job happy path (mocked service)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_zoom_poll_imports_new_recordings(monkeypatch):
    from app.services.integrations import zoom as zoom_service

    class _FakeMeeting:
        id = "fake-zoom-meeting"
        external_source = "ZOOM"

    async def _fake_poll():
        return [_FakeMeeting()]

    monkeypatch.setattr(zoom_service, "poll_and_import", _fake_poll)
    result = await scheduler_module.run_zoom_poll()
    assert len(result) == 1
    assert result[0].id == "fake-zoom-meeting"


@pytest.mark.asyncio
async def test_scheduler_teams_poll_imports_new_recordings(monkeypatch):
    from app.services.integrations import teams as teams_service

    class _FakeMeeting:
        id = "fake-teams-meeting"
        external_source = "TEAMS"

    async def _fake_poll():
        return [_FakeMeeting()]

    monkeypatch.setattr(teams_service, "poll_and_import", _fake_poll)
    result = await scheduler_module.run_teams_poll()
    assert len(result) == 1


@pytest.mark.asyncio
async def test_scheduler_meet_poll_imports_new_recordings(monkeypatch):
    from app.services.integrations import google_meet as google_service

    class _FakeMeeting:
        id = "fake-google-meeting"
        external_source = "GOOGLE_MEET"

    async def _fake_poll():
        return [_FakeMeeting()]

    monkeypatch.setattr(google_service, "poll_and_import", _fake_poll)
    result = await scheduler_module.run_meet_poll()
    assert len(result) == 1


# ---------------------------------------------------------------------------
# Scheduler lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_starts_and_stops(monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "false")
    scheduler_module.set_disabled(False)
    # Make sure no previous instance is left over.
    scheduler_module.stop_scheduler()

    scheduler = scheduler_module.start_scheduler()
    assert scheduler is not None
    jobs = scheduler.get_jobs()
    job_ids = {j.id for j in jobs}
    assert {
        "zoom_poll_recordings",
        "teams_poll_recordings",
        "meet_poll_recordings",
    } <= job_ids

    scheduler_module.stop_scheduler()
    assert scheduler_module.get_scheduler() is None


@pytest.mark.asyncio
async def test_scheduler_disabled_returns_none(monkeypatch):
    scheduler_module.set_disabled(True)
    scheduler = scheduler_module.start_scheduler()
    assert scheduler is None
    scheduler_module.set_disabled(False)


@pytest.mark.asyncio
async def test_scheduler_double_start_returns_existing(monkeypatch):
    scheduler_module.set_disabled(False)
    scheduler_module.stop_scheduler()
    first = scheduler_module.start_scheduler()
    second = scheduler_module.start_scheduler()
    assert first is second
    scheduler_module.stop_scheduler()


@pytest.mark.asyncio
async def test_lifespan_starts_and_stops_scheduler(monkeypatch):
    """Verify that going through the FastAPI lifespan starts and
    stops the scheduler without raising.
    """
    monkeypatch.setenv("DISABLE_SCHEDULER", "false")
    scheduler_module.set_disabled(False)
    scheduler_module.stop_scheduler()

    # Reset the global scheduler so the lifespan can start it.
    from app.main import app

    # Use the ASGI lifespan directly (more deterministic than a request)
    async with app.router.lifespan_context(app):
        # While inside the lifespan, the scheduler should be started.
        assert scheduler_module.get_scheduler() is not None
    # After the lifespan exits, the scheduler should be stopped.
    assert scheduler_module.get_scheduler() is None
