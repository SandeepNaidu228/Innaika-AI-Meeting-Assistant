"""Tests for FR-19: Microsoft Teams integration service module.

Covers:
- ``is_configured()`` returns False / True based on env.
- ``list_recordings()`` returns the documented shape (mocked transport).
- ``import_recording()`` creates a Meeting row with external_source=TEAMS.
- ``verify_webhook_signature()`` accepts a valid signature, rejects
  invalid ones, and handles the Graph validation handshake.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import ExternalSource, Meeting
from app.services.integrations import teams as teams_service
from app.services.integrations.base import IntegrationNotConfigured

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _env(monkeypatch, **kwargs):
    # Pin empty strings (NOT delenv): a present env var beats the `.env`
    # file in pydantic-settings precedence, while deleting the var makes
    # pydantic fall back to a developer's real `.env` credentials.
    for key in (
        "TENANT_ID",
        "TEAMS_CLIENT_ID",
        "TEAMS_CLIENT_SECRET",
    ):
        monkeypatch.setenv(key, "")
    for k, v in kwargs.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()  # type: ignore[attr-defined]
    teams_service.reset_token_cache()


def _graph_token_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access_token": "tok-teams", "expires_in": 3600})


def _graph_list_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "value": [
                {
                    "id": "MSPMEETING-1",
                    "subject": "Weekly Sync",
                    "startDateTime": "2026-07-22T10:00:00Z",
                    "endDateTime": "2026-07-22T11:00:00Z",
                },
                {
                    "id": "MSPMEETING-2",
                    "subject": "1:1",
                    "startDateTime": "2026-07-21T09:00:00Z",
                    "endDateTime": "2026-07-21T09:30:00Z",
                },
            ]
        },
    )


# ---------------------------------------------------------------------------
# is_configured
# ---------------------------------------------------------------------------


def test_teams_is_configured_false_when_env_missing(monkeypatch):
    _env(monkeypatch)
    assert teams_service.is_configured() is False


def test_teams_is_configured_true_when_env_present(monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="tenant-1",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
    )
    assert teams_service.is_configured() is True


def test_teams_is_configured_partial_env_is_false(monkeypatch):
    _env(monkeypatch, TENANT_ID="tenant-1", TEAMS_CLIENT_ID="cid")
    assert teams_service.is_configured() is False


# ---------------------------------------------------------------------------
# list_recordings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_teams_list_recordings_returns_normalized_shape(monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="tenant-1",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return _graph_token_handler(request)
        if request.url.path.endswith("/me/onlineMeetings"):
            return _graph_list_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        items = await teams_service.list_recordings()
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)

    assert len(items) == 2
    assert items[0]["id"] == "MSPMEETING-1"
    assert items[0]["meeting_title"] == "Weekly Sync"
    assert items[1]["id"] == "MSPMEETING-2"


@pytest.mark.asyncio
async def test_teams_list_recordings_raises_when_not_configured(monkeypatch):
    _env(monkeypatch)
    with pytest.raises(IntegrationNotConfigured):
        await teams_service.list_recordings()


# ---------------------------------------------------------------------------
# import_recording
# ---------------------------------------------------------------------------


def _teams_metadata_handler(request: httpx.Request) -> httpx.Response:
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


def _teams_download_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"TEAMS-FAKE-MP4")


@pytest.mark.asyncio
async def test_teams_import_recording_creates_meeting_and_file(monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="tenant-1",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return _graph_token_handler(request)
        if request.url.path.endswith("/me/onlineMeetings/MSPMEETING-1/recordings"):
            return _teams_metadata_handler(request)
        if request.url.path.startswith("/dl/"):
            return _teams_download_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        from app.pipeline import start_pipeline_background as real_start

        calls: list[str] = []

        def _spy(meeting_id: str):  # noqa: ARG001
            calls.append(meeting_id)
            return real_start(meeting_id)

        monkeypatch.setattr(
            "app.services.integrations.teams.start_pipeline_background", _spy
        )

        meeting = await teams_service.import_recording(
            "MSPMEETING-1", "MSPMEETING-1 title", session=None
        )
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)

    assert meeting.external_source == ExternalSource.TEAMS
    assert meeting.external_recording_id == "MSPMEETING-1"
    assert meeting.title == "MSPMEETING-1 title"

    settings = get_settings()
    abs_path = settings.storage_path / meeting.storage_path
    assert abs_path.exists()
    assert abs_path.read_bytes() == b"TEAMS-FAKE-MP4"


@pytest.mark.asyncio
async def test_teams_import_recording_raises_when_not_configured(monkeypatch):
    _env(monkeypatch)
    with pytest.raises(IntegrationNotConfigured):
        await teams_service.import_recording("MSPMEETING-1", None, session=None)


# ---------------------------------------------------------------------------
# Webhook signature + handshake
# ---------------------------------------------------------------------------


def test_teams_handle_validation_handshake_returns_token():
    body = json.dumps({"validationToken": "abc-123"}).encode("utf-8")
    assert teams_service.handle_validation_handshake(body) == "abc-123"


def test_teams_handle_validation_handshake_returns_none_for_normal_payload():
    body = json.dumps({"value": []}).encode("utf-8")
    assert teams_service.handle_validation_handshake(body) is None


def test_teams_webhook_signature_accepts_body_clientstate(monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="tenant-1",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="the-secret",
    )
    body = json.dumps(
        {"value": [{"clientState": "the-secret", "resource": "me/onlineMeetings/x"}]}
    ).encode("utf-8")
    assert teams_service.verify_webhook_signature({}, body) is True


def test_teams_webhook_signature_accepts_header_clientstate(monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="tenant-1",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="the-secret",
    )
    body = b"{}"
    assert (
        teams_service.verify_webhook_signature({"clientState": "the-secret"}, body)
        is True
    )


def test_teams_webhook_signature_rejects_wrong_value(monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="tenant-1",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="the-secret",
    )
    body = json.dumps({"value": [{"clientState": "wrong-secret"}]}).encode("utf-8")
    assert teams_service.verify_webhook_signature({}, body) is False


def test_teams_webhook_signature_rejects_missing_secret(monkeypatch):
    _env(monkeypatch)
    body = b"{}"
    assert teams_service.verify_webhook_signature({}, body) is False


# ---------------------------------------------------------------------------
# poll_and_import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_teams_poll_and_import_records_skipped_job_run(monkeypatch):
    _env(monkeypatch)
    meetings = await teams_service.poll_and_import()
    assert meetings == []
    factory = get_session_factory()
    async with factory() as session:
        from app.models import JobRun, JobStatus

        runs = (
            await session.execute(
                select(JobRun).where(JobRun.job_type == __import__(
                    "app.models", fromlist=["JobType"]
                ).JobType.TEAMS_POLL)
            )
        ).scalars().all()
    assert len(runs) == 1
    assert runs[0].status == JobStatus.FAILED
    assert "SKIPPED" in (runs[0].error_message or "")


@pytest.mark.asyncio
async def test_teams_poll_and_import_skips_already_imported(monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="tenant-1",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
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
            external_source=ExternalSource.TEAMS,
            external_recording_id="MSPMEETING-1",
        )
        session.add(meeting)
        await session.commit()

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return _graph_token_handler(request)
        if request.url.path.endswith("/me/onlineMeetings"):
            return _graph_list_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        imported = await teams_service.poll_and_import()
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)

    assert imported == []  # all are already imported


# ---------------------------------------------------------------------------
# fetch_meeting_details + fetch_meeting_participants (Phase 8 auto-fetch)
# ---------------------------------------------------------------------------


def _graph_meeting_handler(request: httpx.Request) -> httpx.Response:
    assert request.url.path.endswith("/me/onlineMeetings/meeting-1")
    return httpx.Response(
        200,
        json={
            "id": "meeting-1",
            "subject": "Quarterly review",
            "startDateTime": "2026-08-01T10:00:00Z",
            "endDateTime": "2026-08-01T11:00:00Z",
            "joinWebUrl": "https://teams.microsoft.com/l/meetup-join/abc",
            "participants": {
                "organizer": {
                    "upn": "jane@contoso.com",
                    "identity": {
                        "user": {"displayName": "Jane Smith", "id": "u-1"}
                    },
                },
                "attendees": [
                    {
                        "upn": "bob@contoso.com",
                        "identity": {"user": {"displayName": "Bob", "id": "u-2"}},
                    },
                    {
                        "identity": {
                            "user": {"displayName": "Carol", "id": "u-3"}
                        }
                    },
                ],
            },
        },
    )


@pytest.mark.asyncio
async def test_teams_fetch_meeting_details_normalized(monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="tenant",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return _graph_token_handler(request)
        if request.url.path.endswith("/me/onlineMeetings/meeting-1"):
            return _graph_meeting_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        details = await teams_service.fetch_meeting_details("meeting-1")
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)

    assert details["topic"] == "Quarterly review"
    assert details["host_name"] == "Jane Smith"
    assert details["host_email"] == "jane@contoso.com"
    # Graph timestamps are parsed into naive UTC (app convention).
    assert details["start_time"] == datetime(2026, 8, 1, 10, 0)
    assert details["end_time"] == datetime(2026, 8, 1, 11, 0)


@pytest.mark.asyncio
async def test_teams_fetch_meeting_participants_normalized(monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="tenant",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return _graph_token_handler(request)
        if request.url.path.endswith("/me/onlineMeetings/meeting-1"):
            return _graph_meeting_handler(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        items = await teams_service.fetch_meeting_participants("meeting-1")
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)

    assert len(items) == 3  # organizer + 2 attendees
    organizer = items[0]
    assert organizer["display_name"] == "Jane Smith"
    assert organizer["email"] == "jane@contoso.com"
    assert organizer["participant_id"] == "u-1"
    assert (
        organizer["participant_link"]
        == "https://teams.microsoft.com/l/meetup-join/abc"
    )
    # Attendee without an upn → email is None.
    assert items[2]["display_name"] == "Carol"
    assert items[2]["email"] is None


@pytest.mark.asyncio
async def test_teams_fetch_not_configured(monkeypatch):
    _env(monkeypatch)
    with pytest.raises(IntegrationNotConfigured):
        await teams_service.fetch_meeting_details("meeting-1")
    with pytest.raises(IntegrationNotConfigured):
        await teams_service.fetch_meeting_participants("meeting-1")


@pytest.mark.asyncio
async def test_teams_fetch_meeting_not_found(monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="tenant",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return _graph_token_handler(request)
        return httpx.Response(404, json={"error": {"code": 404}})

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        with pytest.raises(RuntimeError, match="404"):
            await teams_service.fetch_meeting_details("missing")
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)
