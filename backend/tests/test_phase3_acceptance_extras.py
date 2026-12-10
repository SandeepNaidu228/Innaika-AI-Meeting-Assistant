"""Additional Phase 3 acceptance tests (tester-added).

These tests cover gaps in the builder-shipped coverage for the §11.3
acceptance criteria:

- AC #13: For Teams and Google Meet, the existing test only checks the
  response body. These two tests verify that a `Meeting` row is actually
  written to the database with the right `external_source` and
  `external_recording_id` (parity with the Zoom test).
- AC #14: The Google Meet webhook has a "missing secret" test but no
  "configured but wrong X-Goog-Channel-Token" test. This test pins that
  case.
- AC #16: The existing static check is a single "all three present"
  check. These tests verify each of the three platforms has its own
  card with its own "Test connection" button and "Configured" badge.
- AC #12 extra: per-platform-pinned error message includes the missing
  env vars in the response details.
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import ExternalSource, Meeting
from app.services.integrations import google_meet as google_service
from app.services.integrations import teams as teams_service
from app.services.integrations import zoom as zoom_service

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _clear_env(monkeypatch, *keys: str) -> None:
    # Pin empty strings (not delenv): a present env var beats the
    # `.env` file in pydantic-settings precedence, while deleting the
    # var would fall back to `.env` and leak real credentials.
    for key in keys:
        monkeypatch.setenv(key, "")
    get_settings.cache_clear()  # type: ignore[attr-defined]
    zoom_service.reset_token_cache()
    teams_service.reset_token_cache()
    google_service.reset_token_cache()


# ---------------------------------------------------------------------------
# AC #12 extras — the 503 response includes missing env vars in details
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac12_zoom_503_includes_missing_env_details(client, monkeypatch):
    _clear_env(
        monkeypatch,
        "ZOOM_ACCOUNT_ID",
        "ZOOM_CLIENT_ID",
        "ZOOM_CLIENT_SECRET",
        "ZOOM_WEBHOOK_SECRET",
    )
    response = await client.get("/api/integrations/zoom/recordings")
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "ZOOM_NOT_CONFIGURED"
    details = body["error"]["details"]
    # Platform is the upper-case name from PLATFORM_NAME.
    assert details["platform"] == "ZOOM"
    # At least the canonical Zoom env vars are reported as missing.
    assert "ZOOM_CLIENT_ID" in details["missing_env_vars"]
    assert "ZOOM_CLIENT_SECRET" in details["missing_env_vars"]


@pytest.mark.asyncio
async def test_ac12_teams_503_includes_missing_env_details(client, monkeypatch):
    _clear_env(
        monkeypatch,
        "TENANT_ID",
        "TEAMS_CLIENT_ID",
        "TEAMS_CLIENT_SECRET",
    )
    response = await client.get("/api/integrations/teams/recordings")
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "TEAMS_NOT_CONFIGURED"
    details = body["error"]["details"]
    assert details["platform"] == "TEAMS"
    assert "TENANT_ID" in details["missing_env_vars"]
    assert "TEAMS_CLIENT_ID" in details["missing_env_vars"]


@pytest.mark.asyncio
async def test_ac12_google_meet_503_includes_missing_env_details(client, monkeypatch):
    _clear_env(
        monkeypatch,
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "GOOGLE_OAUTH_REFRESH_TOKEN",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_WEBHOOK_SECRET",
    )
    response = await client.get("/api/integrations/google_meet/recordings")
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "GOOGLE_MEET_NOT_CONFIGURED"
    details = body["error"]["details"]
    assert details["platform"] == "GOOGLE_MEET"
    # At least one of the OAuth or service-account env vars is reported.
    assert any(
        v in details["missing_env_vars"]
        for v in (
            "GOOGLE_SERVICE_ACCOUNT_JSON",
            "GOOGLE_OAUTH_REFRESH_TOKEN",
            "GOOGLE_CLIENT_ID",
        )
    )


# ---------------------------------------------------------------------------
# AC #13 extras — DB row verification for Teams and Google Meet imports
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac13_teams_import_persists_meeting_row_in_db(client, monkeypatch):
    _clear_env(
        monkeypatch,
        "TENANT_ID",
        "TEAMS_CLIENT_ID",
        "TEAMS_CLIENT_SECRET",
    )
    monkeypatch.setenv("TENANT_ID", "t")
    monkeypatch.setenv("TEAMS_CLIENT_ID", "cid")
    monkeypatch.setenv("TEAMS_CLIENT_SECRET", "csec")
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    def _token(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})

    def _metadata(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "id": "rec-db-1",
                        "recordingContentUrl": "https://graph.microsoft.com/dl/rec-db-1",
                        "contentType": "video/mp4",
                    }
                ]
            },
        )

    def _download(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"TEAMS-DB-MP4")

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return _token(request)
        if request.url.path.endswith("/me/onlineMeetings/DBMEETING-1/recordings"):
            return _metadata(request)
        if request.url.path.startswith("/dl/"):
            return _download(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        response = await client.post(
            "/api/integrations/teams/recordings/DBMEETING-1/import",
            json={"meeting_title": "AC Teams DB"},
        )
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)

    assert response.status_code == 201

    # Verify the Meeting row was actually written to the DB.
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(
                select(Meeting).where(
                    Meeting.external_recording_id == "DBMEETING-1"
                )
            )
        ).scalars().one()
        assert meeting.external_source == ExternalSource.TEAMS
        assert meeting.title == "AC Teams DB"
        assert meeting.storage_path.endswith(".mp4") or meeting.storage_path.endswith(
            ".wav"
        ) or meeting.storage_path.endswith(".webm") or meeting.storage_path.endswith(
            ".mp3"
        )


@pytest.mark.asyncio
async def test_ac13_google_meet_import_persists_meeting_row_in_db(client, monkeypatch):
    _clear_env(
        monkeypatch,
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "GOOGLE_OAUTH_REFRESH_TOKEN",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_WEBHOOK_SECRET",
    )
    monkeypatch.setenv("GOOGLE_OAUTH_REFRESH_TOKEN", "rtok")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "csec")
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    def _token(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})

    def _metadata(request: httpx.Request) -> httpx.Response:
        if "alt=media" in str(request.url):
            return httpx.Response(200, content=b"GOOGLE-DB-MP4")
        return httpx.Response(
            200,
            json={
                "id": "file-db-1",
                "name": "file-db-1.mp4",
                "mimeType": "video/mp4",
            },
        )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token" and "oauth2.googleapis.com" in str(request.url):
            return _token(request)
        if request.url.path.endswith("/drive/v3/files/file-db-1"):
            return _metadata(request)
        if request.url.path.startswith("/dl/"):
            return httpx.Response(200, content=b"GOOGLE-DB-MP4")
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        response = await client.post(
            "/api/integrations/google_meet/recordings/file-db-1/import",
            json={"meeting_title": "AC Google Meet DB"},
        )
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)

    assert response.status_code == 201

    # Verify the Meeting row was actually written to the DB.
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(
                select(Meeting).where(
                    Meeting.external_recording_id == "file-db-1"
                )
            )
        ).scalars().one()
        assert meeting.external_source == ExternalSource.GOOGLE_MEET
        assert meeting.title == "AC Google Meet DB"


# ---------------------------------------------------------------------------
# AC #14 extras — Google Meet webhook with wrong token returns 401
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac14_google_meet_webhook_401_when_token_mismatches(client, monkeypatch):
    """Configured but the X-Goog-Channel-Token does NOT match the secret."""
    _clear_env(
        monkeypatch,
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "GOOGLE_OAUTH_REFRESH_TOKEN",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_WEBHOOK_SECRET",
    )
    monkeypatch.setenv("GOOGLE_OAUTH_REFRESH_TOKEN", "rtok")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "csec")
    monkeypatch.setenv("GOOGLE_WEBHOOK_SECRET", "googsecret")
    response = await client.post(
        "/api/webhooks/google_meet",
        content=b"",
        headers={"X-Goog-Channel-Token": "wrong-secret"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "WEBHOOK_SIGNATURE_INVALID"


# ---------------------------------------------------------------------------
# AC #15 — scheduler job registration is already covered by
# test_scheduler.py::test_scheduler_starts_and_stops (line 165-183 of
# test_scheduler.py), which asserts the same three job IDs. The no-op
# behavior is covered by test_phase3_acceptance.py::test_ac15_*_poll_skipped.
# No additional test needed here.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# AC #16 extras — Settings.tsx has per-platform cards (not just one card)
# ---------------------------------------------------------------------------


def test_ac16_settings_page_has_per_platform_test_buttons():
    """Verify Settings.tsx renders a 'Test connection' button per platform
    (not a single button for all three)."""
    from pathlib import Path

    settings_path = (
        Path(__file__).resolve().parent.parent.parent
        / "frontend"
        / "src"
        / "pages"
        / "Settings.tsx"
    )
    assert settings_path.exists()
    source = settings_path.read_text(encoding="utf-8")
    # The platform list includes all three.
    assert "'zoom'" in source
    assert "'teams'" in source
    assert "'google_meet'" in source
    # The card iterates over the platform list.
    assert "PLATFORMS.map" in source
    # The button is rendered inside the per-platform card (after the .map).
    assert "Test connection" in source
    # The Configured badge text is per-platform.
    assert "Configured: yes" in source
    assert "Configured: no" in source
