"""Tests for FR-20: Google Meet integration service module.

Covers:
- ``is_configured()`` returns False / True based on env.
- ``list_recordings()`` returns the documented shape (mocked transport).
- ``import_recording()`` creates a Meeting row with
  external_source=GOOGLE_MEET.
- ``verify_webhook_signature()`` accepts a valid token, rejects
  invalid ones, and rejects when no secret is configured.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import ExternalSource, Meeting
from app.services.integrations import google_meet as google_service
from app.services.integrations.base import IntegrationNotConfigured

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _env(monkeypatch, **kwargs):
    # Pin empty strings (NOT delenv): a present env var beats the `.env`
    # file in pydantic-settings precedence, while deleting the var makes
    # pydantic fall back to a developer's real `.env` credentials.
    for key in (
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "GOOGLE_OAUTH_REFRESH_TOKEN",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_WEBHOOK_SECRET",
    ):
        monkeypatch.setenv(key, "")
    for k, v in kwargs.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()  # type: ignore[attr-defined]
    google_service.reset_token_cache()


def _google_token_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, json={"access_token": "tok-google", "expires_in": 3600}
    )


def _drive_list_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "files": [
                {
                    "id": "file-A",
                    "name": "Meet recording 1",
                    "createdTime": "2026-07-22T10:00:00Z",
                    "mimeType": "video/mp4",
                    "webContentLink": "https://drive.google.com/dl/A",
                },
                {
                    "id": "file-B",
                    "name": "Meet recording 2",
                    "createdTime": "2026-07-21T10:00:00Z",
                    "mimeType": "video/mp4",
                    "webContentLink": "https://drive.google.com/dl/B",
                },
            ]
        },
    )


# ---------------------------------------------------------------------------
# is_configured
# ---------------------------------------------------------------------------


def test_google_is_configured_false_when_env_missing(monkeypatch):
    _env(monkeypatch)
    assert google_service.is_configured() is False


def test_google_is_configured_true_with_oauth(monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
    )
    assert google_service.is_configured() is True


def test_google_is_configured_true_with_service_account(monkeypatch, tmp_path):
    sa_path = tmp_path / "sa.json"
    sa_path.write_text('{"client_email": "x@y.iam.gserviceaccount.com", "private_key": "abc"}')
    _env(monkeypatch, GOOGLE_SERVICE_ACCOUNT_JSON=str(sa_path))
    assert google_service.is_configured() is True


def test_google_is_configured_partial_oauth_is_false(monkeypatch):
    _env(monkeypatch, GOOGLE_OAUTH_REFRESH_TOKEN="rtok", GOOGLE_CLIENT_ID="cid")
    assert google_service.is_configured() is False


# ---------------------------------------------------------------------------
# list_recordings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_google_list_recordings_returns_normalized_shape(monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token" and "oauth2.googleapis.com" in str(request.url):
            return _google_token_handler(request)
        if request.url.path.endswith("/drive/v3/files"):
            return _drive_list_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        items = await google_service.list_recordings()
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)

    assert len(items) == 2
    assert items[0]["id"] == "file-A"
    assert items[0]["meeting_title"] == "Meet recording 1"
    assert items[0]["download_url"] == "https://drive.google.com/dl/A"
    assert items[0]["mime_type"] == "video/mp4"


@pytest.mark.asyncio
async def test_google_list_recordings_raises_when_not_configured(monkeypatch):
    _env(monkeypatch)
    with pytest.raises(IntegrationNotConfigured):
        await google_service.list_recordings()


# ---------------------------------------------------------------------------
# import_recording
# ---------------------------------------------------------------------------


def _drive_metadata_handler(request: httpx.Request) -> httpx.Response:
    file_id = request.url.path.split("/")[-1]
    return httpx.Response(
        200,
        json={
            "id": file_id,
            "name": f"{file_id}.mp4",
            "mimeType": "video/mp4",
            "webContentLink": f"https://drive.google.com/dl/{file_id}",
        },
    )


def _drive_download_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"GOOGLE-MEET-MP4")


@pytest.mark.asyncio
async def test_google_import_recording_creates_meeting_and_file(monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token" and "oauth2.googleapis.com" in str(request.url):
            return _google_token_handler(request)
        if request.url.path.endswith("/drive/v3/files/file-A") and "alt=media" not in str(request.url):
            return _drive_metadata_handler(request)
        if request.url.path.endswith("/drive/v3/files"):
            return _drive_list_handler(request)
        if request.url.path.startswith("/dl/"):
            return _drive_download_handler(request)
        if request.url.path.endswith("/drive/v3/files/file-A"):
            # download (with alt=media query param)
            return _drive_download_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        from app.pipeline import start_pipeline_background as real_start

        calls: list[str] = []

        def _spy(meeting_id: str):  # noqa: ARG001
            calls.append(meeting_id)
            return real_start(meeting_id)

        monkeypatch.setattr(
            "app.services.integrations.google_meet.start_pipeline_background", _spy
        )

        meeting = await google_service.import_recording(
            "file-A", "My Google Meet", session=None
        )
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)

    assert meeting.external_source == ExternalSource.GOOGLE_MEET
    assert meeting.external_recording_id == "file-A"
    assert meeting.title == "My Google Meet"

    settings = get_settings()
    abs_path = settings.storage_path / meeting.storage_path
    assert abs_path.exists()
    assert abs_path.read_bytes() == b"GOOGLE-MEET-MP4"


@pytest.mark.asyncio
async def test_google_import_recording_raises_when_not_configured(monkeypatch):
    _env(monkeypatch)
    with pytest.raises(IntegrationNotConfigured):
        await google_service.import_recording("file-A", None, session=None)


# ---------------------------------------------------------------------------
# Webhook signature
# ---------------------------------------------------------------------------


def test_google_webhook_signature_accepts_valid(monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
        GOOGLE_WEBHOOK_SECRET="goog-secret",
    )
    headers = {"X-Goog-Channel-Token": "goog-secret"}
    assert google_service.verify_webhook_signature(headers, b"") is True


def test_google_webhook_signature_rejects_invalid(monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
        GOOGLE_WEBHOOK_SECRET="goog-secret",
    )
    headers = {"X-Goog-Channel-Token": "wrong"}
    assert google_service.verify_webhook_signature(headers, b"") is False


def test_google_webhook_signature_rejects_missing_secret(monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
        # no GOOGLE_WEBHOOK_SECRET
    )
    headers = {"X-Goog-Channel-Token": "anything"}
    assert google_service.verify_webhook_signature(headers, b"") is False


# ---------------------------------------------------------------------------
# poll_and_import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_google_poll_and_import_records_skipped_job_run(monkeypatch):
    _env(monkeypatch)
    meetings = await google_service.poll_and_import()
    assert meetings == []
    factory = get_session_factory()
    async with factory() as session:
        from app.models import JobRun, JobStatus

        runs = (
            await session.execute(
                select(JobRun).where(JobRun.job_type == __import__(
                    "app.models", fromlist=["JobType"]
                ).JobType.MEET_POLL)
            )
        ).scalars().all()
    assert len(runs) == 1
    assert runs[0].status == JobStatus.FAILED
    assert "SKIPPED" in (runs[0].error_message or "")


@pytest.mark.asyncio
async def test_google_poll_and_import_skips_already_imported(monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    factory = get_session_factory()
    async with factory() as session:
        meeting = Meeting(
            id=str(uuid.uuid4()),
            title="Existing",
            status="UPLOADED",
            source="UPLOAD",
            original_filename="a.mp4",
            storage_path="recordings/a.mp4",
            external_source=ExternalSource.GOOGLE_MEET,
            external_recording_id="file-A",
        )
        session.add(meeting)
        await session.commit()

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token" and "oauth2.googleapis.com" in str(request.url):
            return _google_token_handler(request)
        if request.url.path.endswith("/drive/v3/files"):
            return _drive_list_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        imported = await google_service.poll_and_import()
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)

    # file-A is pre-existing; file-B is new but needs metadata+download
    # roundtrips, so we just assert file-A is skipped here. The
    # detailed import test above covers the success path.
    assert all(m.external_recording_id != "file-A" for m in imported)


# ---------------------------------------------------------------------------
# fetch_meeting_details + fetch_meeting_participants (Phase 8 auto-fetch)
# ---------------------------------------------------------------------------


def _meet_conference_handler(request: httpx.Request) -> httpx.Response:
    assert request.url.path.endswith("/conferenceRecords/abc-defg-hij")
    return httpx.Response(
        200,
        json={
            "name": "conferenceRecords/abc-defg-hij",
            "startTime": "2026-08-01T10:00:00Z",
            "endTime": "2026-08-01T11:00:00Z",
        },
    )


def _meet_participants_handler(request: httpx.Request) -> httpx.Response:
    assert request.url.path.endswith(
        "/conferenceRecords/abc-defg-hij/participants"
    )
    return httpx.Response(
        200,
        json={
            "participants": [
                {
                    "name": "conferenceRecords/abc-defg-hij/participants/p-1",
                    "signedinUser": {
                        "displayName": "Alice",
                        "email": "alice@example.com",
                        "participantId": "p-1",
                    },
                },
                {
                    "name": "conferenceRecords/abc-defg-hij/participants/p-2",
                    "anonymousUser": {"displayName": "Guest"},
                },
            ],
            "nextPageToken": "",
        },
    )


def _meet_router(request: httpx.Request) -> httpx.Response:
    if "oauth2.googleapis.com" in str(request.url):
        return _google_token_handler(request)
    if request.url.path.endswith("/conferenceRecords/abc-defg-hij/participants"):
        return _meet_participants_handler(request)
    if request.url.path.endswith("/conferenceRecords/abc-defg-hij"):
        return _meet_conference_handler(request)
    return httpx.Response(404)


@pytest.mark.asyncio
async def test_meet_fetch_meeting_details(monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="refresh",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
    )

    transport = httpx.MockTransport(_meet_router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        details = await google_service.fetch_meeting_details("abc-defg-hij")
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)

    # Meet exposes no topic or host — those stay empty.
    assert details["topic"] == ""
    assert details["host_name"] == ""
    assert details["start_time"] == datetime(2026, 8, 1, 10, 0)
    assert details["end_time"] == datetime(2026, 8, 1, 11, 0)


@pytest.mark.asyncio
async def test_meet_fetch_meeting_participants(monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="refresh",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
    )

    transport = httpx.MockTransport(_meet_router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        items = await google_service.fetch_meeting_participants("abc-defg-hij")
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)

    assert len(items) == 2
    signed = items[0]
    assert signed["display_name"] == "Alice"
    assert signed["email"] == "alice@example.com"
    assert signed["participant_id"] == "p-1"
    assert signed["participant_link"] == "https://meet.google.com/abc-defg-hij"
    anon = items[1]
    assert anon["display_name"] == "Guest"
    assert anon["email"] is None


@pytest.mark.asyncio
async def test_meet_fetch_not_configured(monkeypatch):
    _env(monkeypatch)
    with pytest.raises(IntegrationNotConfigured):
        await google_service.fetch_meeting_details("abc-defg-hij")
    with pytest.raises(IntegrationNotConfigured):
        await google_service.fetch_meeting_participants("abc-defg-hij")


@pytest.mark.asyncio
async def test_meet_fetch_conference_not_found(monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="refresh",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com" in str(request.url):
            return _google_token_handler(request)
        return httpx.Response(404, json={"error": {"code": 404}})

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        with pytest.raises(RuntimeError, match="404"):
            await google_service.fetch_meeting_details("nope")
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)
