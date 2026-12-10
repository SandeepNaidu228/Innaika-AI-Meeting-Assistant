"""Tests for FR-18: Zoom integration service module.

Covers:
- ``is_configured()`` returns False with empty env, True with env.
- ``list_recordings()`` returns the documented shape (mocked transport).
- ``import_recording()`` creates a Meeting row with external_source=ZOOM,
  persists the file under ``storage/recordings/``, and kicks the pipeline.
- ``verify_webhook_signature()`` accepts a valid signature, rejects
  invalid ones and an absent secret.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import ExternalSource, JobType, Meeting
from app.services.integrations import zoom as zoom_service
from app.services.integrations.base import IntegrationNotConfigured

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _env(monkeypatch, **kwargs):
    """Pin all ZOOM_* env vars to empty, then set the provided ones.

    Empty strings (not ``delenv``) are used because a present env var
    beats the ``.env`` file in pydantic-settings precedence; deleting
    the var would fall back to ``.env`` and leak real credentials.
    """
    for key in (
        "ZOOM_ACCOUNT_ID",
        "ZOOM_CLIENT_ID",
        "ZOOM_CLIENT_SECRET",
        "ZOOM_WEBHOOK_SECRET",
    ):
        monkeypatch.setenv(key, "")
    for k, v in kwargs.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()  # type: ignore[attr-defined]
    zoom_service.reset_token_cache()


# ---------------------------------------------------------------------------
# is_configured
# ---------------------------------------------------------------------------


def test_zoom_is_configured_false_when_env_missing(monkeypatch):
    _env(monkeypatch)
    assert zoom_service.is_configured() is False


def test_zoom_is_configured_true_when_env_present(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )
    assert zoom_service.is_configured() is True


def test_zoom_is_configured_partial_env_is_false(monkeypatch):
    _env(monkeypatch, ZOOM_ACCOUNT_ID="acct", ZOOM_CLIENT_ID="cid")
    # Missing ZOOM_CLIENT_SECRET
    assert zoom_service.is_configured() is False


# ---------------------------------------------------------------------------
# list_recordings
# ---------------------------------------------------------------------------


def _zoom_oauth_mock_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access_token": "tok-123", "expires_in": 3600})


def _zoom_listing_handler(request: httpx.Request) -> httpx.Response:
    payload = {
        "meetings": [
            {
                "uuid": "abc-123",
                "topic": "Demo",
                "start_time": "2026-07-22T10:00:00Z",
                "recording_files": [
                    {
                        "file_type": "MP4",
                        "download_url": "https://zoom.us/dl/abc-123.mp4",
                    }
                ],
            },
            {
                "uuid": "xyz-999",
                "topic": "Sync",
                "start_time": "2026-07-21T09:00:00Z",
                "recording_files": [
                    {
                        "file_type": "M4A",
                        "download_url": "https://zoom.us/dl/xyz-999.m4a",
                    }
                ],
            },
        ]
    }
    return httpx.Response(200, json=payload)


@pytest.mark.asyncio
async def test_zoom_list_recordings_returns_normalized_shape(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        if request.url.path.endswith("/users/me/recordings"):
            return _zoom_listing_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        items = await zoom_service.list_recordings()
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert len(items) == 2
    assert items[0]["id"] == "abc-123"
    assert items[0]["meeting_title"] == "Demo"
    assert items[0]["download_url"] == "https://zoom.us/dl/abc-123.mp4"
    assert items[0]["file_type"] == "MP4"
    assert items[1]["id"] == "xyz-999"
    assert items[1]["file_type"] == "M4A"


@pytest.mark.asyncio
async def test_zoom_list_recordings_raises_when_not_configured(monkeypatch):
    _env(monkeypatch)
    with pytest.raises(IntegrationNotConfigured):
        await zoom_service.list_recordings()


# ---------------------------------------------------------------------------
# fetch_meeting_participants (Phase 8 participant auto-fetch)
# ---------------------------------------------------------------------------


def _zoom_participants_handler(request: httpx.Request) -> httpx.Response:
    assert request.url.path.endswith(
        "/report/meetings/82994031257/participants"
    )
    return httpx.Response(
        200,
        json={
            "page_count": 1,
            "page_size": 2,
            "total_records": 2,
            "next_page_token": "",
            "participants": [
                {
                    "id": "p-1",
                    "user_name": "Alice",
                    "email": "alice@example.com",
                    "join_time": "2026-08-01T10:00:00Z",
                    "leave_time": "2026-08-01T11:00:00Z",
                },
                {
                    "id": "p-2",
                    "user_name": "Bob",
                    "join_time": "2026-08-01T10:05:00Z",
                    "leave_time": "2026-08-01T10:55:00Z",
                },
            ],
        },
    )


@pytest.mark.asyncio
async def test_zoom_fetch_meeting_participants_normalized(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        return _zoom_participants_handler(request)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        items = await zoom_service.fetch_meeting_participants(
            "82994031257"
        )
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert len(items) == 2
    assert items[0]["participant_id"] == "p-1"
    assert items[0]["display_name"] == "Alice"
    assert items[0]["email"] == "alice@example.com"
    # Email absent on the raw payload → normalized to None.
    assert items[1]["email"] is None
    assert items[1]["display_name"] == "Bob"


@pytest.mark.asyncio
async def test_zoom_fetch_meeting_participants_paginates(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        page = request.url.params.get("next_page_token")
        if page:
            return httpx.Response(
                200,
                json={
                    "participants": [
                        {"id": "p-3", "user_name": "Carol"}
                    ],
                    "next_page_token": "",
                },
            )
        return httpx.Response(
            200,
            json={
                "participants": [
                    {"id": "p-1", "user_name": "Alice"},
                    {"id": "p-2", "user_name": "Bob"},
                ],
                "next_page_token": "tok-2",
            },
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        items = await zoom_service.fetch_meeting_participants("999")
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert [i["participant_id"] for i in items] == ["p-1", "p-2", "p-3"]


@pytest.mark.asyncio
async def test_zoom_fetch_meeting_participants_not_configured(monkeypatch):
    _env(monkeypatch)
    with pytest.raises(IntegrationNotConfigured):
        await zoom_service.fetch_meeting_participants("82994031257")


@pytest.mark.asyncio
async def test_zoom_fetch_meeting_participants_meeting_not_found(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        # Zoom reports missing meetings inside a 200 body (code 3001).
        return httpx.Response(
            200,
            json={"code": 3001, "message": "Meeting ID does not exist."},
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        with pytest.raises(RuntimeError, match="3001"):
            await zoom_service.fetch_meeting_participants("000")
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)


# ---------------------------------------------------------------------------
# fetch_meeting_details (Phase 8 meeting metadata auto-fetch)
# ---------------------------------------------------------------------------


def _zoom_meeting_details_handler(request: httpx.Request) -> httpx.Response:
    assert request.url.path.endswith("/meetings/82994031257")
    return httpx.Response(
        200,
        json={
            "id": 82994031257,
            "host_id": "host-1",
            "host_email": "host@example.com",
            "topic": "Design sync",
            "start_time": "2026-08-01T10:00:00Z",
            "duration": 60,
        },
    )


def _zoom_user_handler(request: httpx.Request) -> httpx.Response:
    assert request.url.path.endswith("/users/host-1")
    return httpx.Response(
        200,
        json={
            "first_name": "Jane",
            "last_name": "Smith",
            "email": "host@example.com",
        },
    )


@pytest.mark.asyncio
async def test_zoom_fetch_meeting_details_normalized(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        if request.url.path.endswith("/meetings/82994031257"):
            return _zoom_meeting_details_handler(request)
        if request.url.path.endswith("/users/host-1"):
            return _zoom_user_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        details = await zoom_service.fetch_meeting_details("82994031257")
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert details["topic"] == "Design sync"
    assert details["host_name"] == "Jane Smith"
    assert details["host_email"] == "host@example.com"
    # start_time is parsed into naive UTC (the app-wide convention).
    assert details["start_time"] == datetime(2026, 8, 1, 10, 0)
    assert details["duration"] == 60


@pytest.mark.asyncio
async def test_zoom_fetch_meeting_details_host_lookup_fallback(monkeypatch):
    """User lookup failure falls back to the host email."""
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        if request.url.path.endswith("/meetings/82994031257"):
            return _zoom_meeting_details_handler(request)
        return httpx.Response(404)  # user lookup fails

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        details = await zoom_service.fetch_meeting_details("82994031257")
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert details["host_name"] == "host@example.com"


@pytest.mark.asyncio
async def test_zoom_fetch_meeting_details_not_configured(monkeypatch):
    _env(monkeypatch)
    with pytest.raises(IntegrationNotConfigured):
        await zoom_service.fetch_meeting_details("82994031257")


@pytest.mark.asyncio
async def test_zoom_fetch_meeting_details_meeting_not_found(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        return httpx.Response(
            200, json={"code": 3001, "message": "Meeting ID does not exist."}
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        with pytest.raises(RuntimeError, match="3001"):
            await zoom_service.fetch_meeting_details("000")
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)


# ---------------------------------------------------------------------------
# import_recording
# ---------------------------------------------------------------------------


def _zoom_metadata_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "uuid": "rec-001",
            "recording_files": [
                {
                    "file_type": "MP4",
                    "download_url": "https://zoom.us/dl/rec-001.mp4",
                }
            ],
        },
    )


def _zoom_download_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"FAKE-MP4-BYTES")


@pytest.mark.asyncio
async def test_zoom_import_recording_creates_meeting_and_file(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )
    # Avoid the pipeline doing real work.
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        if request.url.path.endswith("/meetings/rec-001/recordings"):
            return _zoom_metadata_handler(request)
        if request.url.path.startswith("/dl/"):
            return _zoom_download_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        # Stub start_pipeline_background to track invocations.
        from app.pipeline import start_pipeline_background as real_start

        calls: list[str] = []

        def _spy(meeting_id: str):  # noqa: ARG001
            calls.append(meeting_id)
            return real_start(meeting_id)

        monkeypatch.setattr(
            "app.services.integrations.zoom.start_pipeline_background", _spy
        )

        meeting = await zoom_service.import_recording(
            "rec-001",
            "My Zoom Meeting",
            session=None,
            meeting_number="82994031257",
        )
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    # Meeting row created
    assert meeting.id
    assert meeting.external_source == ExternalSource.ZOOM
    assert meeting.external_recording_id == "rec-001"
    # The numeric meeting id is stored so ended-meeting detection
    # dedupes against already-imported recordings.
    assert meeting.external_meeting_id == "82994031257"
    assert meeting.title == "My Zoom Meeting"
    assert meeting.original_filename and meeting.original_filename.endswith(".mp4")

    # File on disk
    settings = get_settings()
    abs_path = settings.storage_path / meeting.storage_path
    assert abs_path.exists()
    assert abs_path.read_bytes() == b"FAKE-MP4-BYTES"

    # DB roundtrip
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(select(Meeting).where(Meeting.id == meeting.id))
        ).scalar_one()
        assert row.external_source == ExternalSource.ZOOM
        assert row.external_recording_id == "rec-001"


@pytest.mark.asyncio
async def test_zoom_import_recording_raises_when_not_configured(monkeypatch):
    _env(monkeypatch)
    with pytest.raises(IntegrationNotConfigured):
        await zoom_service.import_recording("rec-001", None, session=None)


# ---------------------------------------------------------------------------
# verify_webhook_signature
# ---------------------------------------------------------------------------


def _sign(body: bytes, timestamp: str, secret: str) -> str:
    body_text = body.decode("utf-8")
    message = f"v0:{timestamp}:{body_text}"
    digest = hmac.new(
        secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"v0={digest}"


def test_zoom_webhook_signature_accepts_valid(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
        ZOOM_WEBHOOK_SECRET="secret-xyz",
    )
    body = json.dumps({"event": "recording.completed"}).encode("utf-8")
    ts = "1700000000"
    sig = _sign(body, ts, "secret-xyz")
    headers = {"x-zm-signature": sig, "x-zm-request-timestamp": ts}
    assert zoom_service.verify_webhook_signature(headers, body) is True


def test_zoom_webhook_signature_rejects_invalid(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
        ZOOM_WEBHOOK_SECRET="secret-xyz",
    )
    body = b"{}"
    headers = {
        "x-zm-signature": "v0=deadbeef",
        "x-zm-request-timestamp": "1700000000",
    }
    assert zoom_service.verify_webhook_signature(headers, body) is False


def test_zoom_webhook_signature_rejects_missing_secret(monkeypatch):
    _env(monkeypatch, ZOOM_WEBHOOK_SECRET="")
    body = b"{}"
    headers = {
        "x-zm-signature": "v0=anything",
        "x-zm-request-timestamp": "1",
    }
    assert zoom_service.verify_webhook_signature(headers, body) is False


def test_zoom_webhook_signature_rejects_missing_headers(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
        ZOOM_WEBHOOK_SECRET="secret-xyz",
    )
    assert zoom_service.verify_webhook_signature({}, b"{}") is False


# ---------------------------------------------------------------------------
# list_past_meetings (Phase 8 ended-meeting auto-detection)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zoom_list_past_meetings_normalized(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        assert request.url.path.endswith("/report/users/me/meetings")
        assert request.url.params.get("type") == "past"
        assert request.url.params.get("from") and request.url.params.get("to")
        return httpx.Response(
            200,
            json={
                "meetings": [
                    {
                        "id": 82994031257,
                        "host_id": "host-1",
                        "host_email": "host@example.com",
                        "topic": "Design sync",
                        "type": 2,
                        "start_time": "2026-08-01T10:00:00Z",
                        "duration": 60,
                        "participants_count": 2,
                    }
                ],
                "next_page_token": "",
            },
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        items = await zoom_service.list_past_meetings(days=7)
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert len(items) == 1
    item = items[0]
    assert item["meeting_id"] == "82994031257"
    assert item["topic"] == "Design sync"
    assert item["host_id"] == "host-1"
    assert item["host_email"] == "host@example.com"
    assert item["start_time"] == datetime(2026, 8, 1, 10, 0)
    assert item["duration_min"] == 60
    assert item["participants_count"] == 2


@pytest.mark.asyncio
async def test_zoom_list_past_meetings_paginates(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        page = request.url.params.get("next_page_token")
        if page:
            return httpx.Response(
                200,
                json={
                    "meetings": [
                        {"id": 999, "topic": "Second", "duration": 30}
                    ],
                    "next_page_token": "",
                },
            )
        return httpx.Response(
            200,
            json={
                "meetings": [
                    {"id": 111, "topic": "First", "duration": 30}
                ],
                "next_page_token": "tok-next",
            },
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        items = await zoom_service.list_past_meetings()
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert [i["meeting_id"] for i in items] == ["111", "999"]


@pytest.mark.asyncio
async def test_zoom_list_past_meetings_falls_back_without_report_scope(
    monkeypatch,
):
    """Missing report scope (Zoom 4711) falls back to the plain past
    meetings list so detection still works."""
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        if request.url.path.endswith("/report/users/me/meetings"):
            return httpx.Response(
                400,
                text='{"code":4711,"message":"Invalid access token, '
                'does not contain scopes:[report:read:user:admin]."}',
            )
        assert request.url.path.endswith("/users/me/meetings")
        assert request.url.params.get("type") == "past"
        return httpx.Response(
            200,
            json={
                "meetings": [
                    {
                        "id": 1112223334,
                        "host_id": "host-9",
                        "topic": "Standup",
                        "start_time": "2026-08-01T09:00:00Z",
                        "duration": 15,
                    }
                ],
                "next_page_token": "",
            },
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        items = await zoom_service.list_past_meetings(days=7)
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert len(items) == 1
    item = items[0]
    assert item["meeting_id"] == "1112223334"
    assert item["topic"] == "Standup"
    assert item["host_id"] == "host-9"
    # The plain list does not expose the host email.
    assert item["host_email"] == ""
    assert item["start_time"] == datetime(2026, 8, 1, 9, 0)
    assert item["duration_min"] == 15


@pytest.mark.asyncio
async def test_zoom_list_past_meetings_falls_back_to_recordings(
    monkeypatch,
):
    """When BOTH list endpoints are blocked by missing scopes (4711),
    detection falls back to cloud recordings so ended meetings still
    surface with the current (minimally-scoped) token."""
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        if request.url.path.endswith("/report/users/me/meetings"):
            return httpx.Response(
                400,
                text='{"code":4711,"message":"Invalid access token, '
                'does not contain scopes:[report:read:user:admin]."}',
            )
        if request.url.path.endswith("/users/me/meetings"):
            return httpx.Response(
                400,
                text='{"code":4711,"message":"Invalid access token, '
                'does not contain scopes:[meeting:read:list_meetings, '
                'meeting:read:list_meetings:admin]."}',
            )
        assert request.url.path.endswith("/users/me/recordings")
        return httpx.Response(
            200,
            json={
                "meetings": [
                    {
                        "uuid": "rec-uuid-1",
                        "id": 5556667778,
                        "host_id": "host-7",
                        "topic": "Client call",
                        "start_time": "2026-08-02T14:30:00Z",
                        "duration": 45,
                        "recording_files": [
                            {
                                "file_type": "MP4",
                                "download_url": "https://zoom.us/dl/x.mp4",
                            }
                        ],
                    }
                ],
                "next_page_token": "",
            },
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        items = await zoom_service.list_past_meetings(days=7)
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert len(items) == 1
    item = items[0]
    assert item["meeting_id"] == "5556667778"
    assert item["topic"] == "Client call"
    assert item["host_id"] == "host-7"
    assert item["start_time"] == datetime(2026, 8, 2, 14, 30)
    assert item["duration_min"] == 45
    # Recordings never expose the host email / participant counts.
    assert item["host_email"] == ""
    assert item["participants_count"] == 0


@pytest.mark.asyncio
async def test_zoom_list_past_meetings_not_configured(monkeypatch):
    _env(monkeypatch)
    with pytest.raises(IntegrationNotConfigured):
        await zoom_service.list_past_meetings()


# ---------------------------------------------------------------------------
# poll_and_import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zoom_poll_and_import_records_skipped_job_run(monkeypatch):
    _env(monkeypatch)
    meetings = await zoom_service.poll_and_import()
    assert meetings == []
    factory = get_session_factory()
    async with factory() as session:
        from app.models import JobRun, JobStatus

        runs = (
            await session.execute(
                select(JobRun).where(JobRun.job_type == JobType.ZOOM_POLL)
            )
        ).scalars().all()
    assert len(runs) == 1
    assert runs[0].status == JobStatus.FAILED
    assert "SKIPPED" in (runs[0].error_message or "")


@pytest.mark.asyncio
async def test_zoom_poll_and_import_skips_already_imported(monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    # Pre-create a meeting with the same external_recording_id.
    factory = get_session_factory()
    async with factory() as session:
        meeting = Meeting(
            id=str(uuid.uuid4()),
            title="Pre-existing",
            status="UPLOADED",
            source="UPLOAD",
            original_filename="pre.mp4",
            storage_path="recordings/pre.mp4",
            external_source=ExternalSource.ZOOM,
            external_recording_id="already-imported",
        )
        session.add(meeting)
        await session.commit()

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock_handler(request)
        if request.url.path.endswith("/users/me/recordings"):
            return httpx.Response(
                200,
                json={
                    "meetings": [
                        {
                            "uuid": "already-imported",
                            "topic": "Already",
                            "recording_files": [
                                {
                                    "file_type": "MP4",
                                    "download_url": "https://zoom.us/dl/x.mp4",
                                }
                            ],
                        },
                        {
                            "uuid": "new-rec",
                            "topic": "New",
                            "recording_files": [
                                {
                                    "file_type": "MP4",
                                    "download_url": "https://zoom.us/dl/y.mp4",
                                }
                            ],
                        },
                    ]
                },
            )
        if request.url.path.endswith("/meetings/already-imported/recordings"):
            return httpx.Response(200, json={"recording_files": []})
        if request.url.path.endswith("/meetings/new-rec/recordings"):
            return httpx.Response(
                200,
                json={
                    "recording_files": [
                        {
                            "file_type": "MP4",
                            "download_url": "https://zoom.us/dl/y.mp4",
                        }
                    ]
                },
            )
        if request.url.path.startswith("/dl/"):
            return httpx.Response(200, content=b"data")
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        imported = await zoom_service.poll_and_import()
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    # Only the new one is imported; the existing one is skipped.
    assert len(imported) == 1
    assert imported[0].external_recording_id == "new-rec"
