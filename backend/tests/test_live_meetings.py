"""Tests for Phase 8: simulated live-meeting sessions (Dashboard buttons).

Covers the full flow the Dashboard implements:
start → add participants → end → upload recorded video → real Meeting
with participants → speaker auto-mapping to participant names.
"""

import uuid

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import TranscriptSegment
from app.services.integrations import google_meet as google_service
from app.services.integrations import teams as teams_service
from app.services.integrations import zoom as zoom_service
from app.services.live_meetings import auto_map_speakers_to_participants


def _configure_zoom(monkeypatch):
    for key in (
        "ZOOM_ACCOUNT_ID",
        "ZOOM_CLIENT_ID",
        "ZOOM_CLIENT_SECRET",
    ):
        monkeypatch.setenv(key, key)  # non-empty → configured
    get_settings.cache_clear()  # type: ignore[attr-defined]
    zoom_service.reset_token_cache()


def _configure_teams(monkeypatch):
    for key in ("TENANT_ID", "TEAMS_CLIENT_ID", "TEAMS_CLIENT_SECRET"):
        monkeypatch.setenv(key, key)  # non-empty → configured
    get_settings.cache_clear()  # type: ignore[attr-defined]
    teams_service.reset_token_cache()


def _configure_meet(monkeypatch):
    for key in (
        "GOOGLE_OAUTH_REFRESH_TOKEN",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
    ):
        monkeypatch.setenv(key, key)  # non-empty → configured
    get_settings.cache_clear()  # type: ignore[attr-defined]
    google_service.reset_token_cache()


@pytest.mark.asyncio
async def test_start_live_meeting(client):
    """Starting tracks the real meeting id — no random id is generated."""
    resp = await client.post(
        "/api/live-meetings/start",
        json={"platform": "zoom", "meeting_number": "829 9403 1257"},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["platform"] == "zoom"
    assert body["status"] == "ACTIVE"
    # Zoom display spaces are stripped so the id matches the detection
    # flow (``82994031257``), keeping ``meeting_number`` unique.
    assert body["meeting_number"] == "82994031257"
    assert body["topic"] == "Zoom meeting"
    assert body["host_name"]
    assert body["started_at"]
    assert body["ended_at"] is None
    assert body["duration_seconds"] is None
    assert body["participants"] == []


@pytest.mark.asyncio
async def test_start_live_meeting_custom_topic_and_host(client):
    resp = await client.post(
        "/api/live-meetings/start",
        json={
            "platform": "google_meet",
            "meeting_number": "abc-defg-hij",
            "topic": "Design review",
            "host_name": "Preetham",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["topic"] == "Design review"
    assert body["host_name"] == "Preetham"
    assert body["platform"] == "google_meet"
    assert body["meeting_number"] == "abc-defg-hij"


@pytest.mark.asyncio
async def test_start_unknown_platform_400(client):
    resp = await client.post(
        "/api/live-meetings/start", json={"platform": "skype"}
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_start_requires_meeting_number(client):
    """No random ids: starting without a real meeting id is a 400."""
    resp = await client.post(
        "/api/live-meetings/start", json={"platform": "zoom"}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "MEETING_NUMBER_REQUIRED"


@pytest.mark.asyncio
async def test_start_duplicate_meeting_number_409(client):
    """The same real meeting can only be tracked once — spaced and plain
    forms of a Zoom id are treated as the same meeting."""
    first = await client.post(
        "/api/live-meetings/start",
        json={"platform": "zoom", "meeting_number": "829 9403 1257"},
    )
    assert first.status_code == 201
    assert first.json()["meeting_number"] == "82994031257"
    second = await client.post(
        "/api/live-meetings/start",
        json={"platform": "zoom", "meeting_number": "82994031257"},
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "MEETING_ALREADY_TRACKED"


@pytest.mark.asyncio
async def test_start_auto_detects_live_zoom_meeting(client, monkeypatch):
    """Empty id + configured Zoom → the real in-progress meeting is tracked."""
    _configure_zoom(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "tok-live"})
        if request.url.path.endswith("/users/me/meetings"):
            return httpx.Response(
                200,
                json={
                    "meetings": [
                        {
                            "id": 82994031257,
                            "host_id": "host-1",
                            "topic": "Design sync",
                            "start_time": "2026-08-01T10:00:00Z",
                            "duration": 0,
                        }
                    ]
                },
            )
        if request.url.path.endswith("/meetings/82994031257"):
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
        if request.url.path.endswith("/users/host-1"):
            return httpx.Response(
                200, json={"first_name": "Jane", "last_name": "Smith"}
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        resp = await client.post("/api/live-meetings/start", json={"platform": "zoom"})
        assert resp.status_code == 201, resp.text
        body = resp.json()
        # The real in-progress meeting id/metadata are used — no random id.
        assert body["meeting_number"] == "82994031257"
        assert body["topic"] == "Design sync"
        assert body["host_name"] == "Jane Smith"
        assert body["started_at"] == "2026-08-01T10:00:00"
        assert body["status"] == "ACTIVE"

        # The same live meeting is not tracked twice.
        dup = await client.post("/api/live-meetings/start", json={"platform": "zoom"})
        assert dup.status_code == 409
        assert dup.json()["error"]["code"] == "MEETING_ALREADY_TRACKED"
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)


@pytest.mark.asyncio
async def test_add_and_remove_participants(client):
    started = (
        await client.post(
            "/api/live-meetings/start",
            json={"platform": "teams", "meeting_number": "meeting-1"},
        )
    ).json()
    live_id = started["id"]

    add = await client.post(
        f"/api/live-meetings/{live_id}/participants",
        json={
            "display_name": "Alice",
            "participant_id": "alice-123",
            "participant_link": "https://teams.example/alice",
            "email": "alice@example.com",
        },
    )
    assert add.status_code == 201
    p = add.json()
    assert p["display_name"] == "Alice"
    assert p["email"] == "alice@example.com"
    assert p["participant_link"] == "https://teams.example/alice"

    detail = (
        await client.get(f"/api/live-meetings/{live_id}")
    ).json()
    assert len(detail["participants"]) == 1
    assert detail["participants"][0]["display_name"] == "Alice"

    remove = await client.delete(
        f"/api/live-meetings/{live_id}/participants/{p['id']}"
    )
    assert remove.status_code == 200
    detail = (
        await client.get(f"/api/live-meetings/{live_id}")
    ).json()
    assert detail["participants"] == []


@pytest.mark.asyncio
async def test_end_live_meeting_sets_duration(client):
    started = (
        await client.post(
            "/api/live-meetings/start",
            json={"platform": "zoom", "meeting_number": "829 9403 1257"},
        )
    ).json()
    ended = (
        await client.post(f"/api/live-meetings/{started['id']}/end")
    ).json()
    assert ended["status"] == "ENDED"
    assert ended["ended_at"] is not None
    assert ended["duration_seconds"] >= 0


@pytest.mark.asyncio
async def test_discard_live_meeting(client):
    started = (
        await client.post(
            "/api/live-meetings/start",
            json={"platform": "zoom", "meeting_number": "829 9403 1257"},
        )
    ).json()
    resp = await client.delete(f"/api/live-meetings/{started['id']}")
    assert resp.status_code == 200
    gone = await client.get(f"/api/live-meetings/{started['id']}")
    assert gone.status_code == 404


@pytest.mark.asyncio
async def test_fetch_participants_from_zoom_endpoint(client, monkeypatch):
    """Configured Zoom → participants are auto-fetched and deduplicated."""
    _configure_zoom(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "tok-1"})
        if request.url.path.endswith("/meetings/82994031257"):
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
        if request.url.path.endswith("/users/host-1"):
            return httpx.Response(
                200,
                json={"first_name": "Jane", "last_name": "Smith"},
            )
        assert request.url.path.endswith(
            "/report/meetings/82994031257/participants"
        )
        return httpx.Response(
            200,
            json={
                "participants": [
                    {
                        "id": "p-1",
                        "user_name": "Alice",
                        "email": "alice@example.com",
                    },
                    {"id": "p-2", "user_name": "Bob"},
                ],
                "next_page_token": "",
            },
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        started = (
            await client.post(
                "/api/live-meetings/start",
                json={"platform": "zoom", "meeting_number": "82994031257"},
            )
        ).json()
        # The real metadata was already applied at start (validated
        # against the Zoom API).
        assert started["topic"] == "Design sync"
        assert started["host_name"] == "Jane Smith"
        resp = await client.post(
            f"/api/live-meetings/{started['id']}/fetch-participants",
            json={"meeting_number": "https://zoom.us/j/82994031257"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # The Zoom join link was parsed down to the numeric id.
        assert body["meeting_number"] == "82994031257"
        # Real meeting metadata replaces the simulated values.
        assert body["topic"] == "Design sync"
        assert body["host_name"] == "Jane Smith"
        assert body["started_at"] == "2026-08-01T10:00:00"
        assert len(body["participants"]) == 2
        alice = next(p for p in body["participants"] if p["display_name"] == "Alice")
        assert alice["participant_id"] == "p-1"
        assert alice["email"] == "alice@example.com"
        assert alice["participant_link"] == "https://zoom.us/j/82994031257"

        # A second fetch deduplicates and does not duplicate rows.
        again = await client.post(
            f"/api/live-meetings/{started['id']}/fetch-participants"
        )
        assert again.status_code == 200
        assert len(again.json()["participants"]) == 2
        assert again.json()["topic"] == "Design sync"
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)


@pytest.mark.asyncio
async def test_end_after_fetch_computes_duration(client, monkeypatch):
    """The Zoom-fetched start time must not break the duration math."""
    _configure_zoom(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "tok-3"})
        if request.url.path.endswith("/meetings/82994031257"):
            return httpx.Response(
                200,
                json={
                    "id": 82994031257,
                    "host_id": "host-1",
                    "host_email": "host@example.com",
                    "topic": "Sync",
                    "start_time": "2026-08-01T10:00:00Z",
                },
            )
        return httpx.Response(200, json={"participants": [], "next_page_token": ""})

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        started = (
            await client.post(
                "/api/live-meetings/start",
                json={"platform": "zoom", "meeting_number": "82994031257"},
            )
        ).json()
        fetched = await client.post(
            f"/api/live-meetings/{started['id']}/fetch-participants",
            json={"meeting_number": "82994031257"},
        )
        assert fetched.status_code == 200
        ended = await client.post(
            f"/api/live-meetings/{started['id']}/end"
        )
        assert ended.status_code == 200, ended.text
        assert ended.json()["status"] == "ENDED"
        assert ended.json()["duration_seconds"] >= 0
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)


@pytest.mark.asyncio
async def test_fetch_participants_not_configured_503(client):
    started = (
        await client.post(
            "/api/live-meetings/start",
            json={"platform": "zoom", "meeting_number": "829 9403 1257"},
        )
    ).json()
    resp = await client.post(
        f"/api/live-meetings/{started['id']}/fetch-participants"
    )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "ZOOM_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_fetch_participants_zoom_meeting_not_found_502(client, monkeypatch):
    """Zoom's 3001 (meeting does not exist) surfaces as a friendly 502."""
    _configure_zoom(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "tok-2"})
        if request.url.path.endswith("/meetings/1111111111"):
            return httpx.Response(
                200,
                json={
                    "id": 1111111111,
                    "host_id": "host-1",
                    "host_email": "host@example.com",
                    "topic": "Sync",
                    "start_time": "2026-08-01T10:00:00Z",
                },
            )
        if request.url.path.endswith("/users/host-1"):
            return httpx.Response(
                200, json={"first_name": "Jane", "last_name": "Smith"}
            )
        return httpx.Response(
            200, json={"code": 3001, "message": "Meeting ID does not exist."}
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        started = (
            await client.post(
                "/api/live-meetings/start",
                json={"platform": "zoom", "meeting_number": "1111111111"},
            )
        ).json()
        resp = await client.post(
            f"/api/live-meetings/{started['id']}/fetch-participants",
            json={"meeting_number": "999"},
        )
        assert resp.status_code == 502
        assert resp.json()["error"]["code"] == "ZOOM_FETCH_FAILED"
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)


@pytest.mark.asyncio
async def test_fetch_participants_from_teams_endpoint(client, monkeypatch):
    """Configured Teams → Graph meeting details + participants are applied."""
    _configure_teams(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return httpx.Response(200, json={"access_token": "tok-teams"})
        assert request.url.path.endswith("/me/onlineMeetings/meeting-1")
        return httpx.Response(
            200,
            json={
                "id": "meeting-1",
                "subject": "Weekly sync",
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
                            "identity": {
                                "user": {"displayName": "Bob", "id": "u-2"}
                            },
                        }
                    ],
                },
            },
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        started = (
            await client.post(
                "/api/live-meetings/start",
                json={"platform": "teams", "meeting_number": "meeting-1"},
            )
        ).json()
        # The real subject/start were applied at start (validated against
        # Microsoft Graph).
        assert started["topic"] == "Weekly sync"
        assert started["host_name"] == "Jane Smith"
        resp = await client.post(
            f"/api/live-meetings/{started['id']}/fetch-participants",
            json={"meeting_number": "meeting-1"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["meeting_number"] == "meeting-1"
        assert body["topic"] == "Weekly sync"
        assert body["host_name"] == "Jane Smith"
        assert body["started_at"] == "2026-08-01T10:00:00"
        assert len(body["participants"]) == 2
        bob = next(p for p in body["participants"] if p["display_name"] == "Bob")
        assert bob["email"] == "bob@contoso.com"
        assert (
            bob["participant_link"]
            == "https://teams.microsoft.com/l/meetup-join/abc"
        )
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)


@pytest.mark.asyncio
async def test_fetch_participants_from_meet_endpoint(client, monkeypatch):
    """Configured Meet → start time + participants applied; topic/host kept."""
    _configure_meet(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com" in str(request.url):
            return httpx.Response(200, json={"access_token": "tok-meet"})
        if request.url.path.endswith(
            "/conferenceRecords/abc-defg-hij/participants"
        ):
            return httpx.Response(
                200,
                json={
                    "participants": [
                        {
                            "name": "cr/p-1",
                            "signedinUser": {
                                "displayName": "Alice",
                                "email": "alice@example.com",
                                "participantId": "p-1",
                            },
                        },
                        # Anonymous attendees have no signedinUser id;
                        # their record name is the dedup identity.
                        {
                            "name": "conferenceRecords/abc-defg-hij/participants/anon-1",
                            "anonymousUser": {"displayName": "Guest"},
                        },
                        {
                            "name": "conferenceRecords/abc-defg-hij/participants/anon-2",
                            "anonymousUser": {"displayName": "Guest"},
                        },
                    ],
                    "nextPageToken": "",
                },
            )
        if request.url.path.endswith("/conferenceRecords/abc-defg-hij"):
            return httpx.Response(
                200,
                json={
                    "name": "conferenceRecords/abc-defg-hij",
                    "startTime": "2026-08-01T10:00:00Z",
                    "endTime": "2026-08-01T11:00:00Z",
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        started = (
            await client.post(
                "/api/live-meetings/start",
                json={"platform": "google_meet", "meeting_number": "abc-defg-hij"},
            )
        ).json()
        # The real start time was applied at start (Meet exposes no
        # topic/host, so those stay simulated).
        assert started["started_at"] == "2026-08-01T10:00:00"
        assert started["topic"] == "Google Meet meeting"
        resp = await client.post(
            f"/api/live-meetings/{started['id']}/fetch-participants",
            # A full join URL is pasted — it must be parsed to the code.
            json={"meeting_number": "https://meet.google.com/abc-defg-hij"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["meeting_number"] == "abc-defg-hij"
        assert body["started_at"] == "2026-08-01T10:00:00"
        # Meet exposes no topic/host → simulated values are kept.
        assert body["topic"] == "Google Meet meeting"
        assert body["host_name"]
        # Signed-in participant + 2 anonymous ones, all distinct: the
        # anonymous attendees must NOT collapse into a single row.
        assert len(body["participants"]) == 3
        alice = next(
            p for p in body["participants"] if p["display_name"] == "Alice"
        )
        assert alice["email"] == "alice@example.com"
        assert alice["participant_link"] == "https://meet.google.com/abc-defg-hij"
        guests = [p for p in body["participants"] if p["display_name"] == "Guest"]
        assert len(guests) == 2
        assert {g["participant_id"] for g in guests} == {"anon-1", "anon-2"}
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)


@pytest.mark.asyncio
async def test_upload_creates_meeting_with_participants(client):
    started = (
        await client.post(
            "/api/live-meetings/start",
            json={
                "platform": "zoom",
                "meeting_number": "829 9403 1257",
                "topic": "Standup",
            },
        )
    ).json()
    live_id = started["id"]
    for name in ("Alice", "Bob"):
        await client.post(
            f"/api/live-meetings/{live_id}/participants",
            json={"display_name": name},
        )

    upload = await client.post(
        f"/api/live-meetings/{live_id}/upload",
        files={"file": ("recording.mp3", b"fake-audio", "audio/mpeg")},
    )
    assert upload.status_code == 200, upload.text
    result = upload.json()
    assert result["meeting_title"] == "Standup"
    assert result["participants"] == 2

    meeting = (
        await client.get(f"/api/meetings/{result['meeting_id']}")
    ).json()
    assert meeting["title"] == "Standup"
    assert meeting["source"] == "UPLOAD"
    # The platform meeting id rides along onto the final Meeting.
    assert meeting["external_meeting_id"] == started["meeting_number"]
    assert meeting["external_source"] == "ZOOM"

    parts = (
        await client.get(
            f"/api/meetings/{result['meeting_id']}/participants"
        )
    ).json()
    assert {p["name"] for p in parts} == {"Alice", "Bob"}
    assert all(p["email"] is None for p in parts)
    assert all(p["participant_link"] is None for p in parts)

    detail = (await client.get(f"/api/live-meetings/{live_id}")).json()
    assert detail["status"] == "UPLOADED"
    assert detail["meeting_id"] == result["meeting_id"]


@pytest.mark.asyncio
async def test_detect_ended_zoom_meetings_pops_into_dashboard(
    client, monkeypatch
):
    """A real ended Zoom meeting appears as an ENDED live meeting with
    id, topic, host, times, duration and fetched participants."""
    _configure_zoom(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "tok-detect"})
        if request.url.path.endswith("/report/users/me/meetings"):
            return httpx.Response(
                200,
                json={
                    "meetings": [
                        {
                            "id": 82994031257,
                            "host_id": "host-1",
                            "host_email": "host@example.com",
                            "topic": "Design sync",
                            "start_time": "2026-08-01T10:00:00Z",
                            "duration": 60,
                            "participants_count": 1,
                        }
                    ],
                    "next_page_token": "",
                },
            )
        assert request.url.path.endswith(
            "/report/meetings/82994031257/participants"
        )
        return httpx.Response(
            200,
            json={
                "participants": [
                    {
                        "id": "p-1",
                        "user_name": "Alice",
                        "email": "alice@example.com",
                    }
                ],
                "next_page_token": "",
            },
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        resp = await client.post("/api/live-meetings/detect")
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert len(items) == 1
        lm = items[0]
        assert lm["platform"] == "zoom"
        assert lm["meeting_number"] == "82994031257"
        assert lm["topic"] == "Design sync"
        assert lm["host_name"] == "host@example.com"
        assert lm["status"] == "ENDED"
        assert lm["started_at"] == "2026-08-01T10:00:00"
        assert lm["ended_at"] == "2026-08-01T11:00:00"
        assert lm["duration_seconds"] == 3600
        # Alice (from the report) + the host (added so they receive the
        # automatic summary email even though the report omits them).
        assert len(lm["participants"]) == 2
        alice = next(
            p for p in lm["participants"] if p["display_name"] == "Alice"
        )
        assert alice["email"] == "alice@example.com"
        assert alice["participant_link"] == "https://zoom.us/j/82994031257"
        host = next(
            p
            for p in lm["participants"]
            if p["email"] == "host@example.com"
        )
        assert host["display_name"] == "host@example.com"

        # A second detection is a no-op (deduped).
        again = await client.post("/api/live-meetings/detect")
        assert again.status_code == 200
        assert again.json()["items"] == []
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)


@pytest.mark.asyncio
async def test_detect_ended_teams_meetings(client, monkeypatch):
    """A real ended Teams meeting (Graph call record) appears as an ENDED
    live meeting, enriched with the subject + organizer and participants."""
    _configure_teams(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return httpx.Response(200, json={"access_token": "tok-teams-detect"})
        if request.url.path.endswith("/communications/callRecords"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "call-1",
                            "joinWebUrl": (
                                "https://teams.microsoft.com/l/meetup-join/abc"
                            ),
                            "startDateTime": "2026-08-01T10:00:00Z",
                            "endDateTime": "2026-08-01T11:00:00Z",
                        },
                        # Peer-to-peer call — no join URL, must be skipped.
                        {
                            "id": "call-2",
                            "startDateTime": "2026-08-01T09:00:00Z",
                            "endDateTime": "2026-08-01T09:30:00Z",
                        },
                    ]
                },
            )
        assert "/me/onlineMeetings/" in request.url.path
        return httpx.Response(
            200,
            json={
                "id": "meeting-1",
                "subject": "Weekly sync",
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
                            "identity": {
                                "user": {"displayName": "Bob", "id": "u-2"}
                            },
                        }
                    ],
                },
            },
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        resp = await client.post("/api/live-meetings/detect")
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert len(items) == 1
        lm = items[0]
        assert lm["platform"] == "teams"
        assert lm["meeting_number"] == (
            "https://teams.microsoft.com/l/meetup-join/abc"
        )
        # Enriched from the online meeting (call records carry no subject).
        assert lm["topic"] == "Weekly sync"
        assert lm["host_name"] == "Jane Smith"
        assert lm["status"] == "ENDED"
        assert lm["started_at"] == "2026-08-01T10:00:00"
        assert lm["ended_at"] == "2026-08-01T11:00:00"
        assert lm["duration_seconds"] == 3600
        # Organizer + attendee.
        assert len(lm["participants"]) == 2
        bob = next(p for p in lm["participants"] if p["display_name"] == "Bob")
        assert bob["email"] == "bob@contoso.com"
        assert (
            bob["participant_link"]
            == "https://teams.microsoft.com/l/meetup-join/abc"
        )

        # A second detection is a no-op (deduped).
        again = await client.post("/api/live-meetings/detect")
        assert again.status_code == 200
        assert again.json()["items"] == []
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)


@pytest.mark.asyncio
async def test_detect_ended_meet_meetings(client, monkeypatch):
    """A real ended Google Meet conference appears as an ENDED live meeting
    with its code, times, duration and participants."""
    _configure_meet(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com" in str(request.url):
            return httpx.Response(200, json={"access_token": "tok-meet-detect"})
        if request.url.path.endswith("/conferenceRecords"):
            return httpx.Response(
                200,
                json={
                    "conferenceRecords": [
                        {
                            "name": "conferenceRecords/abc-defg-hij",
                            "conferenceId": "abc-defg-hij",
                            "startTime": "2026-08-01T10:00:00Z",
                            "endTime": "2026-08-01T11:00:00Z",
                        }
                    ],
                    "nextPageToken": "",
                },
            )
        if request.url.path.endswith(
            "/conferenceRecords/abc-defg-hij/participants"
        ):
            return httpx.Response(
                200,
                json={
                    "participants": [
                        {
                            "name": "cr/p-1",
                            "signedinUser": {
                                "displayName": "Alice",
                                "email": "alice@example.com",
                                "participantId": "p-1",
                            },
                        },
                        {
                            "name": "conferenceRecords/abc-defg-hij/participants/anon-1",
                            "anonymousUser": {"displayName": "Guest"},
                        },
                    ],
                    "nextPageToken": "",
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        resp = await client.post("/api/live-meetings/detect")
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert len(items) == 1
        lm = items[0]
        assert lm["platform"] == "google_meet"
        assert lm["meeting_number"] == "abc-defg-hij"
        # Meet exposes no topic/host → defaults are kept.
        assert lm["topic"] == "Google Meet meeting"
        assert lm["host_name"] == "Meet host"
        assert lm["status"] == "ENDED"
        assert lm["started_at"] == "2026-08-01T10:00:00"
        assert lm["ended_at"] == "2026-08-01T11:00:00"
        assert lm["duration_seconds"] == 3600
        assert len(lm["participants"]) == 2
        alice = next(
            p for p in lm["participants"] if p["display_name"] == "Alice"
        )
        assert alice["email"] == "alice@example.com"
        assert alice["participant_link"] == "https://meet.google.com/abc-defg-hij"
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)


@pytest.mark.asyncio
async def test_detect_all_configured_platforms(client, monkeypatch):
    """With several platforms configured, one detect call surfaces ended
    meetings from all of them."""
    _configure_zoom(monkeypatch)
    _configure_teams(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "tok-all"})
        if "oauth2/v2.0/token" in request.url.path:
            return httpx.Response(200, json={"access_token": "tok-all-teams"})
        if request.url.path.endswith("/report/users/me/meetings"):
            return httpx.Response(
                200,
                json={
                    "meetings": [
                        {
                            "id": 82994031257,
                            "host_email": "host@example.com",
                            "topic": "Design sync",
                            "start_time": "2026-08-01T10:00:00Z",
                            "duration": 60,
                        }
                    ],
                    "next_page_token": "",
                },
            )
        if request.url.path.endswith("/communications/callRecords"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "call-1",
                            "joinWebUrl": (
                                "https://teams.microsoft.com/l/meetup-join/abc"
                            ),
                            "startDateTime": "2026-08-01T12:00:00Z",
                            "endDateTime": "2026-08-01T12:30:00Z",
                        }
                    ]
                },
            )
        if "/me/onlineMeetings/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "id": "meeting-1",
                    "subject": "Weekly sync",
                    "startDateTime": "2026-08-01T12:00:00Z",
                    "endDateTime": "2026-08-01T12:30:00Z",
                    "joinWebUrl": "https://teams.microsoft.com/l/meetup-join/abc",
                    "participants": {
                        "organizer": {
                            "upn": "jane@contoso.com",
                            "identity": {
                                "user": {"displayName": "Jane Smith", "id": "u-1"}
                            },
                        },
                        "attendees": [],
                    },
                },
            )
        assert request.url.path.endswith(
            "/report/meetings/82994031257/participants"
        )
        return httpx.Response(
            200,
            json={"participants": [], "next_page_token": ""},
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    teams_service.set_http_client(mock_client)
    try:
        resp = await client.post("/api/live-meetings/detect")
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert {i["platform"] for i in items} == {"zoom", "teams"}
        zoom_item = next(i for i in items if i["platform"] == "zoom")
        assert zoom_item["meeting_number"] == "82994031257"
        teams_item = next(i for i in items if i["platform"] == "teams")
        assert teams_item["topic"] == "Weekly sync"
        assert len(teams_item["participants"]) == 1
    finally:
        # Both services share the same mock client.
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)
        teams_service.set_http_client(None)


@pytest.mark.asyncio
async def test_detect_falls_back_to_recordings_with_note(client, monkeypatch):
    """A Zoom token that can't list meetings (missing scope) still
    surfaces ended meetings via cloud recordings, and the detect
    response explains the degraded source."""
    _configure_zoom(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "tok-rec"})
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
                        "uuid": "rec-1",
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
        resp = await client.post("/api/live-meetings/detect")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["items"]) == 1
        lm = body["items"][0]
        assert lm["platform"] == "zoom"
        assert lm["meeting_number"] == "5556667778"
        assert lm["topic"] == "Client call"
        assert lm["status"] == "ENDED"
        assert lm["duration_seconds"] == 2700
        # The detection source is explained to the user.
        assert any("recordings" in n for n in body["notes"])
        assert any("meeting:read:list_meetings" in n for n in body["notes"])
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)


@pytest.mark.asyncio
async def test_detect_route_surfaces_zoom_api_failure(client, monkeypatch):
    """A Zoom API failure on the manual trigger is a friendly 502, not a
    silent empty list."""
    _configure_zoom(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "tok-detect-err"})
        # Missing report permission / scope → Zoom 400.
        return httpx.Response(400, text="Invalid scopes")

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        resp = await client.post("/api/live-meetings/detect")
        assert resp.status_code == 502
        assert resp.json()["error"]["code"] == "ZOOM_DETECT_FAILED"
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)


@pytest.mark.asyncio
async def test_detect_then_upload_runs_full_flow(client, monkeypatch):
    """Detected meeting → manual recording upload → real Meeting carries
    the platform meeting id and the participants (auto-email recipients)."""
    _configure_zoom(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "tok-detect2"})
        if request.url.path.endswith("/report/users/me/meetings"):
            return httpx.Response(
                200,
                json={
                    "meetings": [
                        {
                            "id": 5551234567,
                            "host_id": "host-1",
                            "host_email": "host@example.com",
                            "topic": "Weekly sync",
                            "start_time": "2026-08-01T09:00:00Z",
                            "duration": 45,
                        }
                    ],
                    "next_page_token": "",
                },
            )
        assert request.url.path.endswith(
            "/report/meetings/5551234567/participants"
        )
        return httpx.Response(
            200,
            json={
                "participants": [
                    {
                        "id": "p-1",
                        "user_name": "Alice",
                        "email": "alice@example.com",
                    },
                    {"id": "p-2", "user_name": "Bob"},
                ],
                "next_page_token": "",
            },
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        detected = (
            await client.post("/api/live-meetings/detect")
        ).json()["items"]
        assert len(detected) == 1
        live_id = detected[0]["id"]

        upload = await client.post(
            f"/api/live-meetings/{live_id}/upload",
            files={"file": ("recording.mp4", b"fake-video", "video/mp4")},
        )
        assert upload.status_code == 200, upload.text
        meeting_id = upload.json()["meeting_id"]

        meeting = (await client.get(f"/api/meetings/{meeting_id}")).json()
        assert meeting["title"] == "Weekly sync"
        assert meeting["external_source"] == "ZOOM"
        assert meeting["external_meeting_id"] == "5551234567"
        assert meeting["started_at"] == "2026-08-01T09:00:00"

        parts = (
            await client.get(f"/api/meetings/{meeting_id}/participants")
        ).json()
        # Alice + Bob from the report + the host (host@example.com).
        assert {p["name"] for p in parts} == {
            "Alice",
            "Bob",
            "host@example.com",
        }
        alice = next(p for p in parts if p["name"] == "Alice")
        assert alice["email"] == "alice@example.com"
        assert alice["participant_link"] == "https://zoom.us/j/5551234567"
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)


@pytest.mark.asyncio
async def test_fetch_then_upload_keeps_meeting_id_and_join_links(
    client, monkeypatch
):
    """The final Meeting stores the fetched id + participant join links."""
    _configure_zoom(monkeypatch)

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "tok-4"})
        if request.url.path.endswith("/meetings/82994031257"):
            return httpx.Response(
                200,
                json={
                    "id": 82994031257,
                    "host_id": "host-1",
                    "host_email": "host@example.com",
                    "topic": "Design sync",
                    "start_time": "2026-08-01T10:00:00Z",
                },
            )
        if request.url.path.endswith("/users/host-1"):
            return httpx.Response(
                200,
                json={"first_name": "Jane", "last_name": "Smith"},
            )
        assert request.url.path.endswith(
            "/report/meetings/82994031257/participants"
        )
        return httpx.Response(
            200,
            json={
                "participants": [
                    {
                        "id": "p-1",
                        "user_name": "Alice",
                        "email": "alice@example.com",
                    }
                ],
                "next_page_token": "",
            },
        )

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        started = (
            await client.post(
                "/api/live-meetings/start",
                json={"platform": "zoom", "meeting_number": "82994031257"},
            )
        ).json()
        fetched = await client.post(
            f"/api/live-meetings/{started['id']}/fetch-participants",
            json={"meeting_number": "82994031257"},
        )
        assert fetched.status_code == 200

        upload = await client.post(
            f"/api/live-meetings/{started['id']}/upload",
            files={"file": ("m.mp3", b"x", "audio/mpeg")},
        )
        meeting_id = upload.json()["meeting_id"]

        meeting = (await client.get(f"/api/meetings/{meeting_id}")).json()
        assert meeting["external_meeting_id"] == "82994031257"
        assert meeting["external_source"] == "ZOOM"

        parts = (
            await client.get(f"/api/meetings/{meeting_id}/participants")
        ).json()
        assert len(parts) == 1
        alice = parts[0]
        assert alice["name"] == "Alice"
        assert alice["participant_id"] == "p-1"
        assert alice["participant_link"] == "https://zoom.us/j/82994031257"
        assert alice["email"] == "alice@example.com"
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)


@pytest.mark.asyncio
async def test_upload_twice_conflicts(client):
    started = (
        await client.post(
            "/api/live-meetings/start",
            json={"platform": "zoom", "meeting_number": "829 9403 1257"},
        )
    ).json()
    live_id = started["id"]
    await client.post(
        f"/api/live-meetings/{live_id}/upload",
        files={"file": ("recording.mp3", b"x", "audio/mpeg")},
    )
    second = await client.post(
        f"/api/live-meetings/{live_id}/upload",
        files={"file": ("recording.mp3", b"x", "audio/mpeg")},
    )
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_upload_unsupported_file_415(client):
    started = (
        await client.post(
            "/api/live-meetings/start",
            json={"platform": "zoom", "meeting_number": "829 9403 1257"},
        )
    ).json()
    resp = await client.post(
        f"/api/live-meetings/{started['id']}/upload",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert resp.status_code == 415


@pytest.mark.asyncio
async def test_auto_map_speakers_to_participants(client):
    """Participants captured on the Dashboard become speaker names."""
    started = (
        await client.post(
            "/api/live-meetings/start",
            json={
                "platform": "zoom",
                "meeting_number": "829 9403 1257",
                "host_name": "Alice",
            },
        )
    ).json()
    live_id = started["id"]
    for name in ("Alice", "Bob"):
        await client.post(
            f"/api/live-meetings/{live_id}/participants",
            json={"display_name": name},
        )
    upload = await client.post(
        f"/api/live-meetings/{live_id}/upload",
        files={"file": ("m.mp3", b"x", "audio/mpeg")},
    )
    meeting_id = upload.json()["meeting_id"]

    factory = get_session_factory()

    async with factory() as session:
        for i, label in enumerate(("SPEAKER_00", "SPEAKER_01", "SPEAKER_02")):
            session.add(
                TranscriptSegment(
                    id=str(uuid.uuid4()),
                    meeting_id=meeting_id,
                    speaker_label=label,
                    start_time=float(i),
                    end_time=float(i + 1),
                    text="hello",
                )
            )
        await session.commit()

    async with factory() as session:
        await auto_map_speakers_to_participants(session, meeting_id)

    speakers = (
        await client.get(f"/api/meetings/{meeting_id}/speakers")
    ).json()
    names = sorted(s["participant_name"] for s in speakers["items"])
    # 3 speaker labels cycle across the 2 participants; the ORGANIZER
    # (Alice) gets the first slot.
    assert names == ["Alice", "Alice", "Bob"]

    async with factory() as session:
        segments = (
            await session.execute(
                select(TranscriptSegment).where(
                    TranscriptSegment.meeting_id == meeting_id
                )
            )
        ).scalars().all()
        names_on_segments = {s.speaker_name for s in segments}
    assert names_on_segments == {"Alice", "Bob"}


@pytest.mark.asyncio
async def test_auto_map_is_idempotent(client):
    started = (
        await client.post(
            "/api/live-meetings/start",
            json={"platform": "teams", "meeting_number": "meeting-1", "host_name": "Alice"},
        )
    ).json()
    live_id = started["id"]
    await client.post(
        f"/api/live-meetings/{live_id}/participants",
        json={"display_name": "Alice"},
    )
    upload = await client.post(
        f"/api/live-meetings/{live_id}/upload",
        files={"file": ("m.mp3", b"x", "audio/mpeg")},
    )
    meeting_id = upload.json()["meeting_id"]
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            TranscriptSegment(
                id=str(uuid.uuid4()),
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                start_time=0.0,
                end_time=1.0,
                text="hello",
            )
        )
        await session.commit()

    async with factory() as session:
        await auto_map_speakers_to_participants(session, meeting_id)
    async with factory() as session:
        await auto_map_speakers_to_participants(session, meeting_id)

    speakers = (
        await client.get(f"/api/meetings/{meeting_id}/speakers")
    ).json()
    assert len(speakers["items"]) == 1
    assert speakers["items"][0]["participant_name"] == "Alice"
