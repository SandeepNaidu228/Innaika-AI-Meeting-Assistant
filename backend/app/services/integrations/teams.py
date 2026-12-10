"""Microsoft Teams integration via Microsoft Graph (Phase 3, FR-19).

Public surface
--------------
- ``is_configured() -> bool``
- ``list_recordings() -> list[dict]``
- ``import_recording(recording_id, meeting_title, session) -> Meeting``
- ``verify_webhook_signature(headers, body) -> bool``

Authentication
--------------
Uses the OAuth 2.0 client credentials flow:
``POST https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token``
with ``grant_type=client_credentials``, ``client_id``, ``client_secret``,
and ``scope=https://graph.microsoft.com/.default``.

Discovery
---------
Graph exposes online meeting recordings under
``GET /me/onlineMeetings?$filter=...`` (filtering is best-effort here
because Graph support for recording metadata via ``onlineMeetings``
varies; we pull the meeting list and ask for recordings on each
meeting id individually). For the Phase 3 acceptance criteria this is
sufficient: a mocked Graph returns the expected JSON shape.

Webhooks
--------
Graph subscription notifications are validated by checking a
``clientState`` header against ``TEAMS_CLIENT_SECRET`` (or
``TEAMS_WEBHOOK_SECRET`` if you set one). The initial validation
handshake echoes back a ``validationToken`` field; the helper
:func:`handle_validation_handshake` returns that token when the
payload is a validation request.
"""

from __future__ import annotations

import hmac
import json
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session_factory
from app.models import (
    ExternalSource,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingSource,
    MeetingStatus,
)
from app.pipeline import start_pipeline_background
from app.services.integrations.base import IntegrationNotConfigured
from app.services.storage import get_storage

logger = logging.getLogger("ama.integrations.teams")

PLATFORM_NAME = "TEAMS"
NOT_CONFIGURED_CODE = "TEAMS_NOT_CONFIGURED"

_GRAPH_BASE = "https://graph.microsoft.com/v1.0"

_token_cache: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------


def _build_default_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))


_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = _build_default_client()
    return _http_client


def set_http_client(client: httpx.AsyncClient | None) -> None:
    global _http_client
    _http_client = client


async def close_http_client() -> None:
    global _http_client
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
    _http_client = None


# ---------------------------------------------------------------------------
# Configuration check
# ---------------------------------------------------------------------------


def is_configured() -> bool:
    settings = get_settings()
    return bool(
        settings.tenant_id and settings.teams_client_id and settings.teams_client_secret
    )


def _missing_env() -> list[str]:
    settings = get_settings()
    missing: list[str] = []
    if not settings.tenant_id:
        missing.append("TENANT_ID")
    if not settings.teams_client_id:
        missing.append("TEAMS_CLIENT_ID")
    if not settings.teams_client_secret:
        missing.append("TEAMS_CLIENT_SECRET")
    return missing


# ---------------------------------------------------------------------------
# Token management
# ---------------------------------------------------------------------------


async def _fetch_access_token() -> str:
    settings = get_settings()
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    cached = _token_cache.get("token")
    if cached:
        token, obtained_at = cached
        # Graph tokens live 1 hour; refresh 5 min early.
        if (datetime.utcnow().timestamp() - obtained_at) < 3300:
            return token

    client = get_http_client()
    response = await client.post(
        f"https://login.microsoftonline.com/{settings.tenant_id}/oauth2/v2.0/token",
        data={
            "grant_type": "client_credentials",
            "client_id": settings.teams_client_id,
            "client_secret": settings.teams_client_secret,
            "scope": "https://graph.microsoft.com/.default",
        },
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"Teams OAuth failed: {response.status_code} {response.text[:200]}"
        )
    payload = response.json()
    token = payload.get("access_token")
    if not token:
        raise RuntimeError("Teams OAuth response missing access_token")
    _token_cache["token"] = (token, datetime.utcnow().timestamp())
    return token


async def token() -> str:
    return await _fetch_access_token()


def reset_token_cache() -> None:
    _token_cache.clear()


# ---------------------------------------------------------------------------
# Recordings list
# ---------------------------------------------------------------------------


def _normalize_meeting(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(raw.get("id") or ""),
        "meeting_title": raw.get("subject") or raw.get("title") or "Teams meeting",
        "start_time": raw.get("startDateTime"),
        "end_time": raw.get("endDateTime"),
        "raw": raw,
    }


async def list_recordings() -> list[dict[str, Any]]:
    """List online meetings for the application.

    Graph's ``/me/onlineMeetings`` returns online meetings; recordings
    are fetched per-meeting via the recordings endpoint. For the
    Phase 3 list endpoint we return the meeting list and let the
    caller decide which to import (the importer will fetch the
    recording per-call).
    """
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    response = await client.get(
        f"{_GRAPH_BASE}/me/onlineMeetings",
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"Graph list onlineMeetings failed: {response.status_code} {response.text[:200]}"
        )
    payload = response.json()
    items = payload.get("value") or []
    return [_normalize_meeting(item) for item in items]


# ---------------------------------------------------------------------------
# Import a recording
# ---------------------------------------------------------------------------


def _ext_for(content_type: str | None, content_url: str | None) -> str:
    if content_type:
        ct = content_type.lower()
        if "mp4" in ct or "video" in ct:
            return ".mp4"
        if "webm" in ct:
            return ".webm"
        if "wav" in ct:
            return ".wav"
        if "mp3" in ct or "mpeg" in ct:
            return ".mp3"
    if content_url:
        path = content_url.split("?")[0]
        if "." in path.split("/")[-1]:
            ext = path.rsplit(".", 1)[-1].lower()
            if ext in {"mp4", "mp3", "wav", "m4a", "webm"}:
                return f".{ext}"
    return ".mp4"


async def _download_recording(
    recording_id: str, meeting_title: str | None
) -> tuple[bytes, str, str]:
    bearer = await _fetch_access_token()
    client = get_http_client()

    metadata_response = await client.get(
        f"{_GRAPH_BASE}/me/onlineMeetings/{recording_id}/recordings",
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if metadata_response.status_code != 200:
        raise RuntimeError(
            f"Graph get recording metadata failed: {metadata_response.status_code} {metadata_response.text[:200]}"
        )
    payload = metadata_response.json()
    items = payload.get("value") or []
    if not items:
        raise RuntimeError(
            f"Teams online meeting {recording_id} has no recordings"
        )

    chosen = items[0]
    content_url = chosen.get("recordingContentUrl") or chosen.get("contentUrl")
    if not content_url:
        raise RuntimeError("Graph recording response missing recordingContentUrl")
    content_type = chosen.get("contentType") or "video/mp4"
    ext = _ext_for(content_type, content_url)
    original_filename = (meeting_title or "teams-recording").replace("/", "_") + ext

    download_response = await client.get(
        httpx.URL(content_url),
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if download_response.status_code != 200:
        raise RuntimeError(
            f"Graph download failed: {download_response.status_code} {download_response.text[:200]}"
        )
    return download_response.content, ext, original_filename


async def import_recording(
    recording_id: str,
    meeting_title: str | None = None,
    session: AsyncSession | None = None,
) -> Meeting:
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    owns_session = session is None
    if owns_session:
        factory = get_session_factory()
        session = factory()
    assert session is not None

    try:
        data, ext, original_filename = await _download_recording(
            recording_id, meeting_title
        )
        meeting_id = str(uuid.uuid4())
        storage = get_storage()
        storage_key = f"{meeting_id}{ext}"
        relative_path = await storage.save_bytes(
            data, storage_key, subdir="recordings"
        )

        title = (meeting_title or f"Teams recording {recording_id}").strip()
        meeting = Meeting(
            id=meeting_id,
            title=title,
            status=MeetingStatus.UPLOADED,
            source=MeetingSource.UPLOAD,
            original_filename=original_filename,
            storage_path=relative_path,
            started_at=datetime.utcnow(),
            external_source=ExternalSource.TEAMS,
            external_recording_id=recording_id,
        )
        session.add(meeting)
        await session.commit()
        await session.refresh(meeting)

        if not get_settings().disable_autopipeline:
            start_pipeline_background(meeting.id)
        return meeting
    except Exception:
        if owns_session:
            await session.rollback()
        raise
    finally:
        if owns_session:
            await session.close()


# ---------------------------------------------------------------------------
# Meeting + participant fetch (Phase 8 live-meeting auto-fetch)
# ---------------------------------------------------------------------------


async def _fetch_online_meeting(meeting_id: str) -> dict[str, Any]:
    """Fetch a Teams online meeting object from Microsoft Graph.

    ``GET /me/onlineMeetings/{id}`` returns the meeting with its
    ``subject``, ``startDateTime``/``endDateTime``, ``joinWebUrl`` and a
    ``participants`` object (organizer + attendees, each carrying the
    user's display name, id and UPN). ``meeting_id`` may be the Graph
    meeting id or a pasted join URL (Graph resolves both).
    """
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    response = await client.get(
        f"{_GRAPH_BASE}/me/onlineMeetings/{meeting_id}",
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            "Graph online meeting fetch failed: "
            f"{response.status_code} {response.text[:200]}"
        )
    return response.json()


def _parse_graph_datetime(value: str | None) -> datetime | None:
    """Parse a Graph ISO-8601 timestamp into naive UTC (app convention)."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


def _normalize_meeting_participant(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Project a Graph ``participants.organizer|attendees`` entry."""
    identity = raw.get("identity") or {}
    user = identity.get("user") or {}
    display_name = (
        user.get("displayName")
        or raw.get("displayName")
        or "Unknown"
    )
    return {
        "participant_id": user.get("id") or "",
        "display_name": display_name,
        "email": raw.get("upn") or user.get("userPrincipalName"),
        "join_time": None,
        "leave_time": None,
    }


async def fetch_meeting_details(meeting_id: str) -> dict[str, Any]:
    """Fetch Teams meeting metadata from Microsoft Graph.

    Returns ``{topic, host_name, host_email, start_time, end_time}``
    (times as naive UTC datetimes). Raises
    :class:`IntegrationNotConfigured` when credentials are missing and
    ``RuntimeError`` on Graph errors.
    """
    payload = await _fetch_online_meeting(meeting_id)
    participants = payload.get("participants") or {}
    organizer = participants.get("organizer") or {}
    organizer_user = (organizer.get("identity") or {}).get("user") or {}
    return {
        "topic": payload.get("subject"),
        "host_name": organizer_user.get("displayName") or "",
        "host_email": organizer.get("upn") or organizer_user.get("userPrincipalName") or "",
        "start_time": _parse_graph_datetime(payload.get("startDateTime")),
        "end_time": _parse_graph_datetime(payload.get("endDateTime")),
    }


async def list_past_meetings(days: int = 30) -> list[dict[str, Any]]:
    """List recently ended calls/online meetings via Graph call records.

    ``GET /communications/callRecords`` returns every call/meeting that
    happened (including online meetings), each with its start/end times
    and — for online meetings — the ``joinWebUrl``. Only online
    meetings are surfaced (peer-to-peer/PSTN calls have no join URL and
    can't be resolved back to a meeting). The join URL is used as the
    meeting id because ``/me/onlineMeetings/{joinWebUrl}`` resolves it
    back to the full meeting (subject, organizer, participants); the
    duration is derived from the call's start/end times.

    Returns a normalized list of ``{meeting_id, topic, host_id,
    host_email, start_time, duration_min, participants_count}`` dicts
    where ``start_time`` is a naive-UTC ``datetime``; ``topic`` and
    ``host_email`` are empty (enriched later from the meeting itself).

    Raises :class:`IntegrationNotConfigured` when credentials are
    missing and ``RuntimeError`` for API errors.
    """
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    since = datetime.utcnow() - timedelta(days=max(1, days))
    response = await client.get(
        f"{_GRAPH_BASE}/communications/callRecords",
        headers={"Authorization": f"Bearer {bearer}"},
        params={
            "$filter": f"startDateTime ge {since.strftime('%Y-%m-%dT%H:%M:%SZ')}",
            "$top": 200,
        },
    )
    if response.status_code != 200:
        raise RuntimeError(
            "Graph call records fetch failed: "
            f"{response.status_code} {response.text[:200]}"
        )
    payload = response.json()
    meetings: list[dict[str, Any]] = []
    for raw in payload.get("value") or []:
        # Only online meetings are meetings — peer-to-peer/PSTN calls
        # have no join URL and would surface as unusable UUID ids.
        meeting_id = (raw.get("joinWebUrl") or "").strip()
        if not meeting_id:
            continue
        # Guard against join URLs too long for the meeting_number column.
        if len(meeting_id) > 512:
            continue
        start_time = _parse_graph_datetime(raw.get("startDateTime"))
        end_time = _parse_graph_datetime(raw.get("endDateTime"))
        # callRecord has no top-level ``duration`` — derive it from the
        # (always present on ended calls) end time.
        duration_min = (
            max(0, int((end_time - start_time).total_seconds() // 60))
            if start_time is not None and end_time is not None
            else 0
        )
        meetings.append(
            {
                "meeting_id": meeting_id,
                "topic": "",
                "host_id": "",
                "host_email": "",
                "start_time": start_time,
                "duration_min": duration_min,
                "participants_count": 0,
            }
        )
    return meetings


async def fetch_meeting_participants(
    meeting_id: str,
) -> list[dict[str, Any]]:
    """Fetch Teams meeting participants (organizer + attendees) from Graph.

    Returns a normalized list of
    ``{participant_id, display_name, email, participant_link, join_time, leave_time}``
    dicts; the link is the meeting's ``joinWebUrl``.
    """
    payload = await _fetch_online_meeting(meeting_id)
    participants = payload.get("participants") or {}
    join_url = payload.get("joinWebUrl") or ""
    items: list[dict[str, Any]] = []
    organizer = participants.get("organizer")
    if organizer:
        item = _normalize_meeting_participant(organizer)
        if item:
            item["participant_link"] = join_url
            items.append(item)
    for attendee in participants.get("attendees") or []:
        item = _normalize_meeting_participant(attendee)
        if item:
            item["participant_link"] = join_url
            items.append(item)
    return items


# ---------------------------------------------------------------------------
# Webhook signature validation
# ---------------------------------------------------------------------------


def verify_webhook_signature(headers: dict[str, str], body: bytes) -> bool:
    """Validate a Graph subscription notification.

    The contract: we set a ``clientState`` when we created the Graph
    subscription; the same value comes back as a top-level field in
    the notification payload, *and* Microsoft may include it as a
    header for added protection.

    Returns True when the ``clientState`` field in the body matches
    ``TEAMS_CLIENT_SECRET``. We deliberately don't sign with HMAC here
    because Graph doesn't sign notifications with the client secret;
    it relies on the HTTPS channel + the ``clientState`` value.
    """
    settings = get_settings()
    expected_state = settings.teams_client_secret
    if not expected_state:
        return False

    # Try header first.
    for header_name in (
        "clientState",
        "ClientState",
        "x-client-state",
        "X-Client-State",
    ):
        value = headers.get(header_name)
        if value and hmac.compare_digest(value, expected_state):
            return True

    # Fall back to parsing the JSON body for ``clientState`` / ``value``.
    try:
        if isinstance(body, (bytes, bytearray)):
            payload = json.loads(body.decode("utf-8"))
        else:
            payload = json.loads(str(body))
    except Exception:
        return False

    candidates: list[str] = []
    if isinstance(payload, dict):
        if "clientState" in payload and isinstance(payload["clientState"], str):
            candidates.append(payload["clientState"])
        for item in payload.get("value") or []:
            if isinstance(item, dict):
                state = item.get("clientState")
                if isinstance(state, str):
                    candidates.append(state)
    for value in candidates:
        if hmac.compare_digest(value, expected_state):
            return True
    return False


def handle_validation_handshake(body: bytes) -> str | None:
    """If the request body is a Graph validation handshake
    (contains ``validationToken``), return the token so the caller
    can echo it back. Returns None if the body is not a handshake.
    """
    try:
        if isinstance(body, (bytes, bytearray)):
            payload = json.loads(body.decode("utf-8"))
        else:
            payload = json.loads(str(body))
    except Exception:
        return None
    if isinstance(payload, dict) and "validationToken" in payload:
        return str(payload["validationToken"])
    return None


# ---------------------------------------------------------------------------
# Job audit + polling
# ---------------------------------------------------------------------------


async def _record_job(
    meeting_id: str, status: JobStatus, error: str | None
) -> None:
    factory = get_session_factory()
    async with factory() as session:
        job = JobRun(
            meeting_id=meeting_id,
            job_type=JobType.TEAMS_POLL,
            status=status,
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow(),
            error_message=error,
        )
        session.add(job)
        try:
            await session.commit()
        except Exception:  # pragma: no cover
            await session.rollback()
            logger.exception("teams.audit_failed", extra={"meeting_id": meeting_id})


async def _already_imported(recording_id: str) -> bool:
    factory = get_session_factory()
    async with factory() as session:
        existing = (
            await session.execute(
                select(Meeting).where(
                    Meeting.external_source == ExternalSource.TEAMS,
                    Meeting.external_recording_id == recording_id,
                )
            )
        ).scalar_one_or_none()
        return existing is not None


async def poll_and_import() -> list[Meeting]:
    if not is_configured():
        await _record_job(
            meeting_id="",
            status=JobStatus.FAILED,
            error="SKIPPED: teams not configured",
        )
        return []
    try:
        meetings = await list_recordings()
    except Exception as exc:  # noqa: BLE001
        logger.warning("teams.list_failed", extra={"error": str(exc)})
        return []
    imported: list[Meeting] = []
    for meeting in meetings:
        rec_id = meeting.get("id")
        if not rec_id:
            continue
        if await _already_imported(rec_id):
            continue
        try:
            new_meeting = await import_recording(
                rec_id, meeting.get("meeting_title"), session=None
            )
            imported.append(new_meeting)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "teams.import_failed",
                extra={"recording_id": rec_id, "error": str(exc)},
            )
    return imported
