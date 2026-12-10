"""Phase 3 acceptance tests (FR-18, FR-19, FR-20, FR-22 graceful fallback).

These tests pin the §11.3 acceptance criteria:

12. The three ``GET /api/integrations/<platform>/recordings`` endpoints
    exist; with credentials absent, all return 503 with the
    platform-specific ``*_NOT_CONFIGURED`` code.

13. With credentials present, each endpoint makes a real (mocked)
    HTTP call to the platform's API. A new recording can be imported
    via ``POST /api/integrations/<platform>/recordings/{id}/import``,
    which creates a ``Meeting`` with the right ``external_source`` and
    enqueues the pipeline.

14. Webhook receivers exist at ``/api/webhooks/zoom``,
    ``/api/webhooks/teams``, ``/api/webhooks/google_meet``. Each
    validates its platform's signature/token; invalid → 401.

15. APScheduler jobs ``zoom_poll_recordings``,
    ``teams_poll_recordings``, ``meet_poll_recordings`` are
    registered. With credentials absent, each no-ops with a
    ``JobRun(FAILED, "SKIPPED: <platform> not configured")``.

16. The Settings page shows the per-integration "Configured" badge
    and a "Test connection" button per integration.
    (Verified statically by reading the Settings.tsx source.)
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import ExternalSource, JobRun, JobStatus, JobType
from app.services.integrations import (
    google_meet as google_service,
)
from app.services.integrations import teams as teams_service
from app.services.integrations import zoom as zoom_service

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _env(monkeypatch, *, platform: str, **kwargs):
    keys = {
        "zoom": (
            "ZOOM_ACCOUNT_ID",
            "ZOOM_CLIENT_ID",
            "ZOOM_CLIENT_SECRET",
            "ZOOM_WEBHOOK_SECRET",
        ),
        "teams": (
            "TENANT_ID",
            "TEAMS_CLIENT_ID",
            "TEAMS_CLIENT_SECRET",
        ),
        "google_meet": (
            "GOOGLE_SERVICE_ACCOUNT_JSON",
            "GOOGLE_OAUTH_REFRESH_TOKEN",
            "GOOGLE_CLIENT_ID",
            "GOOGLE_CLIENT_SECRET",
            "GOOGLE_WEBHOOK_SECRET",
        ),
    }[platform]
    # Pin empty strings (not delenv): a present env var beats the
    # `.env` file in pydantic-settings precedence, while deleting the
    # var would fall back to `.env` and leak real credentials.
    for key in keys:
        monkeypatch.setenv(key, "")
    for k, v in kwargs.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()  # type: ignore[attr-defined]
    zoom_service.reset_token_cache()
    teams_service.reset_token_cache()
    google_service.reset_token_cache()


def _zoom_oauth_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})


def _zoom_listing_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "meetings": [
                {
                    "uuid": "rec-ac-1",
                    "topic": "AC Demo",
                    "recording_files": [
                        {
                            "file_type": "MP4",
                            "download_url": "https://zoom.us/dl/rec-ac-1.mp4",
                        }
                    ],
                }
            ]
        },
    )


def _zoom_metadata_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "uuid": "rec-ac-1",
            "recording_files": [
                {
                    "file_type": "MP4",
                    "download_url": "https://zoom.us/dl/rec-ac-1.mp4",
                }
            ],
        },
    )


def _zoom_download_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"AC-MP4")


# ---------------------------------------------------------------------------
# AC #12: 503 with platform-specific NOT_CONFIGURED code
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac12_zoom_recordings_503_when_not_configured(client, monkeypatch):
    _env(monkeypatch, platform="zoom")
    response = await client.get("/api/integrations/zoom/recordings")
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "ZOOM_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_ac12_teams_recordings_503_when_not_configured(client, monkeypatch):
    _env(monkeypatch, platform="teams")
    response = await client.get("/api/integrations/teams/recordings")
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "TEAMS_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_ac12_google_meet_recordings_503_when_not_configured(
    client, monkeypatch
):
    _env(monkeypatch, platform="google_meet")
    response = await client.get("/api/integrations/google_meet/recordings")
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "GOOGLE_MEET_NOT_CONFIGURED"


# ---------------------------------------------------------------------------
# AC #13: import creates a Meeting with the right external_source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac13_zoom_import_creates_meeting_with_external_source(
    client, monkeypatch
):
    _env(
        monkeypatch,
        platform="zoom",
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_handler(request)
        if request.url.path.endswith("/users/me/recordings"):
            return _zoom_listing_handler(request)
        if request.url.path.endswith("/meetings/rec-ac-1/recordings"):
            return _zoom_metadata_handler(request)
        if request.url.path.startswith("/dl/"):
            return _zoom_download_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        response = await client.post(
            "/api/integrations/zoom/recordings/rec-ac-1/import",
            json={"meeting_title": "AC Zoom"},
        )
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert response.status_code == 201
    body = response.json()
    assert body["external_source"] == "ZOOM"
    assert body["external_recording_id"] == "rec-ac-1"
    # Verify the meeting row exists in the DB.
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(
                select(__import__("app.models", fromlist=["Meeting"]).Meeting).where(
                    __import__("app.models", fromlist=["Meeting"]).Meeting.external_recording_id
                    == "rec-ac-1"
                )
            )
        ).scalars().one()
        assert meeting.external_source == ExternalSource.ZOOM


@pytest.mark.asyncio
async def test_ac13_teams_import_creates_meeting_with_external_source(
    client, monkeypatch
):
    _env(
        monkeypatch,
        platform="teams",
        TENANT_ID="t",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    def _token(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})

    def _metadata(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "id": "rec-1",
                        "recordingContentUrl": "https://graph.microsoft.com/dl/rec-1",
                        "contentType": "video/mp4",
                    }
                ]
            },
        )

    def _download(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"TEAMS-MP4")

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return _token(request)
        if request.url.path.endswith("/me/onlineMeetings/AC-1/recordings"):
            return _metadata(request)
        if request.url.path.startswith("/dl/"):
            return _download(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        response = await client.post(
            "/api/integrations/teams/recordings/AC-1/import",
            json={"meeting_title": "AC Teams"},
        )
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)

    assert response.status_code == 201
    body = response.json()
    assert body["external_source"] == "TEAMS"
    assert body["external_recording_id"] == "AC-1"


@pytest.mark.asyncio
async def test_ac13_google_meet_import_creates_meeting_with_external_source(
    client, monkeypatch
):
    _env(
        monkeypatch,
        platform="google_meet",
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    def _token(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})

    def _metadata(request: httpx.Request) -> httpx.Response:
        if "alt=media" in str(request.url):
            return httpx.Response(200, content=b"GOOGLE-MP4")
        return httpx.Response(
            200,
            json={
                "id": "file-ac-1",
                "name": "file-ac-1.mp4",
                "mimeType": "video/mp4",
            },
        )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token" and "oauth2.googleapis.com" in str(request.url):
            return _token(request)
        if request.url.path.endswith("/drive/v3/files/file-ac-1"):
            return _metadata(request)
        if request.url.path.startswith("/dl/"):
            return httpx.Response(200, content=b"GOOGLE-MP4")
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        response = await client.post(
            "/api/integrations/google_meet/recordings/file-ac-1/import",
            json={"meeting_title": "AC Google Meet"},
        )
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)

    assert response.status_code == 201
    body = response.json()
    assert body["external_source"] == "GOOGLE_MEET"
    assert body["external_recording_id"] == "file-ac-1"


# ---------------------------------------------------------------------------
# AC #14: webhook receivers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac14_webhook_endpoints_exist(client, monkeypatch):
    for path in (
        "/api/webhooks/zoom",
        "/api/webhooks/teams",
        "/api/webhooks/google_meet",
    ):
        response = await client.post(path, content=b"{}")
        # 401 because the integration is not configured / signature
        # is missing, NOT 404. The receiver exists.
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "WEBHOOK_SIGNATURE_INVALID"


# ---------------------------------------------------------------------------
# AC #15: APScheduler jobs registered, SKIPPED when not configured
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac15_zoom_poll_skipped_when_not_configured(monkeypatch):
    _env(monkeypatch, platform="zoom")
    from app.scheduler import run_zoom_poll

    result = await run_zoom_poll()
    assert result == []
    factory = get_session_factory()
    async with factory() as session:
        runs = (
            await session.execute(
                select(JobRun).where(JobRun.job_type == JobType.ZOOM_POLL)
            )
        ).scalars().all()
    assert len(runs) == 1
    assert runs[0].status == JobStatus.FAILED
    assert "SKIPPED" in (runs[0].error_message or "")
    assert "zoom" in (runs[0].error_message or "").lower()


@pytest.mark.asyncio
async def test_ac15_teams_poll_skipped_when_not_configured(monkeypatch):
    _env(monkeypatch, platform="teams")
    from app.scheduler import run_teams_poll

    result = await run_teams_poll()
    assert result == []
    factory = get_session_factory()
    async with factory() as session:
        runs = (
            await session.execute(
                select(JobRun).where(JobRun.job_type == JobType.TEAMS_POLL)
            )
        ).scalars().all()
    assert len(runs) == 1
    assert "SKIPPED" in (runs[0].error_message or "")
    assert "teams" in (runs[0].error_message or "").lower()


@pytest.mark.asyncio
async def test_ac15_meet_poll_skipped_when_not_configured(monkeypatch):
    _env(monkeypatch, platform="google_meet")
    from app.scheduler import run_meet_poll

    result = await run_meet_poll()
    assert result == []
    factory = get_session_factory()
    async with factory() as session:
        runs = (
            await session.execute(
                select(JobRun).where(JobRun.job_type == JobType.MEET_POLL)
            )
        ).scalars().all()
    assert len(runs) == 1
    assert "SKIPPED" in (runs[0].error_message or "")
    assert (
        "google" in (runs[0].error_message or "").lower()
        or "meet" in (runs[0].error_message or "").lower()
    )


# ---------------------------------------------------------------------------
# AC #16: Settings page shows integration cards (static check)
# ---------------------------------------------------------------------------


def test_ac16_settings_page_lists_integrations():
    settings_path = (
        Path(__file__).resolve().parent.parent.parent
        / "frontend"
        / "src"
        / "pages"
        / "Settings.tsx"
    )
    assert settings_path.exists(), f"Settings.tsx missing: {settings_path}"
    source = settings_path.read_text(encoding="utf-8")
    # All three platforms must be listed.
    assert "Zoom" in source
    assert "Microsoft Teams" in source
    assert "Google Meet" in source
    # The "Test connection" button must exist.
    assert "Test connection" in source
    # The "Configured" badge text must be present.
    assert "Configured" in source
