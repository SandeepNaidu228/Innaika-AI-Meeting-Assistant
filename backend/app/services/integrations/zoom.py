"""Zoom Cloud Recording integration (Phase 3, FR-18).

Public surface
--------------
- ``is_configured() -> bool``
- ``list_recordings() -> list[dict]``
- ``import_recording(recording_id, meeting_title, session) -> Meeting``
- ``verify_webhook_signature(headers, body) -> bool``
- ``token() -> str`` (for tests; cached access token)

The module uses Server-to-Server OAuth (account_credentials grant) to
obtain a short-lived bearer token and then calls the Zoom REST API.
The HTTP client is module-level; tests inject a transport via
:func:`set_http_client`.

Webhooks
--------
Zoom sends ``x-zm-signature`` as ``v0=<hex_hmac_sha256>`` of the
``x-zm-request-timestamp`` and the raw body. We re-implement that here
without requiring a third-party library.
"""

from __future__ import annotations

import hashlib
import hmac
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

logger = logging.getLogger("ama.integrations.zoom")

# ---------------------------------------------------------------------------
# Public configuration
# ---------------------------------------------------------------------------

_ZOOM_OAUTH_URL = "https://zoom.us/oauth/token"
_ZOOM_API_BASE = "https://api.zoom.us/v2"

PLATFORM_NAME = "ZOOM"
NOT_CONFIGURED_CODE = "ZOOM_NOT_CONFIGURED"

# Token cache: (token, obtained_at_monotonic_seconds)
_token_cache: dict[str, Any] = {}

# Which endpoint the most recent ``list_past_meetings`` call resolved to:
# "report", "list" or "recordings" (None before the first call). Used by
# the ended-meeting detection flow to explain degraded detection when the
# app token's scopes are too narrow to list meetings.
_last_past_meetings_source: str | None = None


def last_past_meetings_source() -> str | None:
    """Return the data source the most recent :func:`list_past_meetings`
    call used ("report" | "list" | "recordings"), or None."""
    return _last_past_meetings_source


# ---------------------------------------------------------------------------
# HTTP client (allow tests to inject a transport)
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
    """Inject a custom ``httpx.AsyncClient`` (tests). Pass ``None`` to reset."""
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
        settings.zoom_account_id
        and settings.zoom_client_id
        and settings.zoom_client_secret
    )


def _missing_env() -> list[str]:
    settings = get_settings()
    missing: list[str] = []
    if not settings.zoom_account_id:
        missing.append("ZOOM_ACCOUNT_ID")
    if not settings.zoom_client_id:
        missing.append("ZOOM_CLIENT_ID")
    if not settings.zoom_client_secret:
        missing.append("ZOOM_CLIENT_SECRET")
    return missing


# ---------------------------------------------------------------------------
# Token management
# ---------------------------------------------------------------------------


async def _fetch_access_token() -> str:
    """Server-to-Server OAuth flow. Returns a bearer token.

    Caches the token in memory; the cache is invalidated on any 401.
    """
    settings = get_settings()
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    cached = _token_cache.get("token")
    if cached:
        token, obtained_at = cached
        # Zoom access tokens live 1 hour; refresh 5 min early.
        if (datetime.utcnow().timestamp() - obtained_at) < 3300:
            return token

    client = get_http_client()
    response = await client.post(
        _ZOOM_OAUTH_URL,
        params={
            "grant_type": "account_credentials",
            "account_id": settings.zoom_account_id,
        },
        auth=(settings.zoom_client_id, settings.zoom_client_secret),
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"Zoom OAuth failed: {response.status_code} {response.text[:200]}"
        )
    payload = response.json()
    token = payload.get("access_token")
    if not token:
        raise RuntimeError("Zoom OAuth response missing access_token")
    _token_cache["token"] = (token, datetime.utcnow().timestamp())
    return token


async def token() -> str:
    """Public token accessor (tests use this to mock OAuth responses)."""
    return await _fetch_access_token()


def reset_token_cache() -> None:
    _token_cache.clear()


# ---------------------------------------------------------------------------
# Recordings list
# ---------------------------------------------------------------------------


def _normalize_recording(raw: dict[str, Any]) -> dict[str, Any]:
    """Project a Zoom ``recording`` object into a stable shape."""
    rec_id = str(raw.get("uuid") or raw.get("id") or "")
    topic = raw.get("topic") or raw.get("recording_files", [{}])[0].get("recording_type", "")
    start_time = raw.get("start_time")
    files = raw.get("recording_files") or []
    download_url: str | None = None
    file_type: str | None = None
    for f in files:
        url = f.get("download_url") or f.get("play_url")
        if url:
            download_url = url
            file_type = f.get("file_type") or f.get("file_extension")
            break
    return {
        "id": rec_id,
        # The numeric meeting number (join code), which differs from the
        # instance ``uuid`` used as the recording id. Stored on the
        # Meeting as ``external_meeting_id`` so ended-meeting detection
        # can dedupe against already-imported recordings.
        "meeting_number": str(raw.get("id") or ""),
        "meeting_title": topic or "Zoom meeting",
        "start_time": start_time,
        "download_url": download_url,
        "file_type": file_type,
        "duration": raw.get("duration"),
        "host_id": raw.get("host_id"),
        "raw": raw,
    }


async def list_recordings() -> list[dict[str, Any]]:
    """List cloud recordings for the account (last 30 days by default)."""
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    response = await client.get(
        f"{_ZOOM_API_BASE}/users/me/recordings",
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"Zoom list_recordings failed: {response.status_code} {response.text[:200]}"
        )
    payload = response.json()
    items = payload.get("meetings") or []
    return [_normalize_recording(item) for item in items]


# ---------------------------------------------------------------------------
# Import a recording
# ---------------------------------------------------------------------------


def _ext_for(file_type: str | None) -> str:
    """Map a Zoom file_type / file_extension to a local filename suffix."""
    if not file_type:
        return ".mp4"
    ft = file_type.lower()
    if "m4a" in ft or "audio" in ft:
        return ".m4a"
    if "mp4" in ft or "video" in ft:
        return ".mp4"
    if "mp3" in ft:
        return ".mp3"
    if "wav" in ft:
        return ".wav"
    if "timed_metadata" in ft or ft == "txt":
        return ".txt"
    # Zoom also uses 'M4A', 'MP4' all caps.
    return f".{ft.lower()}"


async def _download_recording(
    recording_id: str, meeting_title: str | None
) -> tuple[bytes, str, str]:
    """Download the recording file bytes. Returns (bytes, ext, original_filename)."""
    bearer = await _fetch_access_token()
    client = get_http_client()
    # 1. Get the meeting metadata to find the file URLs.
    response = await client.get(
        f"{_ZOOM_API_BASE}/meetings/{recording_id}/recordings",
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"Zoom get recording metadata failed: {response.status_code} {response.text[:200]}"
        )
    payload = response.json()
    files = payload.get("recording_files") or []
    if not files:
        raise RuntimeError(f"Zoom recording {recording_id} has no files")

    # Prefer MP4 (video), then M4A (audio-only), then anything else.
    preferred: dict[str, int] | None = None
    preferred_priority = 100
    priority_map = {"MP4": 1, "M4A": 2, "TIMED_METADATA": 99}
    for f in files:
        ft = (f.get("file_type") or "").upper()
        priority = priority_map.get(ft, 50)
        if priority < preferred_priority:
            preferred = f
            preferred_priority = priority
    if preferred is None:
        preferred = files[0]

    download_url = preferred.get("download_url") or preferred.get("play_url")
    if not download_url:
        raise RuntimeError(
            f"Zoom recording {recording_id} file has no download_url"
        )

    file_type = preferred.get("file_type") or preferred.get("file_extension") or "MP4"
    ext = _ext_for(file_type)
    original_filename = (meeting_title or "zoom-recording").replace("/", "_") + ext

    # 2. Download with auth (Zoom requires the bearer token to download).
    download_url_parsed = httpx.URL(download_url)
    download_response = await client.get(
        download_url_parsed,
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if download_response.status_code != 200:
        raise RuntimeError(
            f"Zoom download failed: {download_response.status_code} {download_response.text[:200]}"
        )
    return download_response.content, ext, original_filename


async def import_recording(
    recording_id: str,
    meeting_title: str | None = None,
    session: AsyncSession | None = None,
    meeting_number: str | None = None,
) -> Meeting:
    """Download a recording, persist it, create a Meeting row, kick the pipeline."""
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

        title = (meeting_title or f"Zoom recording {recording_id}").strip()
        meeting = Meeting(
            id=meeting_id,
            title=title,
            status=MeetingStatus.UPLOADED,
            source=MeetingSource.UPLOAD,
            original_filename=original_filename,
            storage_path=relative_path,
            started_at=datetime.utcnow(),
            external_source=ExternalSource.ZOOM,
            external_recording_id=recording_id,
            # The numeric meeting id (join code) when known, so
            # ended-meeting detection does not re-surface a meeting
            # whose recording was already imported.
            external_meeting_id=meeting_number or None,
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
# Past-meetings report (Phase 8 auto-detection of ended Zoom meetings)
# ---------------------------------------------------------------------------


def _normalize_past_meeting(
    raw: dict[str, Any], has_host_email: bool
) -> dict[str, Any] | None:
    """Project one past-meeting item (report or plain list) into the
    normalized detection shape."""
    meeting_id = str(raw.get("id") or "")
    if not meeting_id:
        return None
    start_raw = raw.get("start_time")
    start_time: datetime | None = None
    if start_raw:
        try:
            start_time = datetime.fromisoformat(
                str(start_raw).replace("Z", "+00:00")
            )
        except ValueError:
            start_time = None
        if start_time is not None and start_time.tzinfo is not None:
            start_time = start_time.replace(tzinfo=None)
    # Only the report API exposes the host email; the plain past list
    # leaves it empty (host resolves to "Zoom host").
    host_email = raw.get("host_email") or "" if has_host_email else ""
    return {
        "meeting_id": meeting_id,
        "topic": raw.get("topic") or "Zoom meeting",
        "host_id": raw.get("host_id") or "",
        "host_email": host_email,
        "start_time": start_time,
        "duration_min": raw.get("duration") or 0,
        "participants_count": raw.get("participants_count") or 0,
    }


async def _list_past_meetings_paged(
    client: httpx.AsyncClient,
    bearer: str,
    url: str,
    params: dict[str, Any],
    items_key: str,
    has_host_email: bool,
) -> list[dict[str, Any]]:
    """Follow ``next_page_token`` pagination on a Zoom list endpoint."""
    meetings: list[dict[str, Any]] = []
    next_page_token = ""
    seen_tokens: set[str] = set()
    while True:
        page_params = dict(params)
        if next_page_token:
            if next_page_token in seen_tokens:
                break
            seen_tokens.add(next_page_token)
            page_params["next_page_token"] = next_page_token
        response = await client.get(
            url, headers={"Authorization": f"Bearer {bearer}"}, params=page_params
        )
        if response.status_code != 200:
            raise RuntimeError(
                f"Zoom past-meetings fetch failed: "
                f"{response.status_code} {response.text[:200]}"
            )
        payload = response.json()
        # The report API returns ``meetings``; the plain past-meetings
        # list may return ``past_meetings`` — accept either.
        raw_items = payload.get(items_key)
        if raw_items is None:
            raw_items = payload.get("past_meetings") or payload.get("meetings") or []
        for raw in raw_items or []:
            item = _normalize_past_meeting(raw, has_host_email)
            if item is not None:
                meetings.append(item)
        next_page_token = payload.get("next_page_token") or ""
        if not next_page_token:
            break
    return meetings


async def list_past_meetings(
    days: int = 30,
) -> list[dict[str, Any]]:
    """List recently ended meetings for the account.

    Primary source: the report API ``GET /v2/report/users/me/meetings``
    (richest shape — includes the host email and participant counts,
    requires the ``report:read:admin``/``report:read:user:admin``
    scope). When that fails because the app lacks the report scope
    (Zoom error 4711), falls back to the plain past-meetings list
    ``GET /v2/users/me/meetings?type=past`` (needs only
    ``meeting:read:admin``), which still yields the meeting id, topic,
    host id and start/duration. When that is also blocked (the token
    lacks ``meeting:read:list_meetings`` entirely), a final fallback
    reads cloud recordings (``GET /v2/users/me/recordings``, needs only
    ``recording:read:list_meetings``) and surfaces each recording's
    meeting as an ended meeting — so detection keeps working even with
    a minimally-scoped token.

    Returns a normalized list of ``{meeting_id, topic, host_id,
    host_email, start_time, duration_min, participants_count}`` dicts
    where ``start_time`` is a naive-UTC ``datetime`` and ``meeting_id``
    is the numeric meeting number (the join-code the user pastes).

    Raises :class:`IntegrationNotConfigured` when credentials are
    missing and ``RuntimeError`` for API errors.
    """
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    today = datetime.utcnow()
    since = today - timedelta(days=max(1, days))

    global _last_past_meetings_source
    _last_past_meetings_source = None
    try:
        items = await _list_past_meetings_paged(
            client,
            bearer,
            f"{_ZOOM_API_BASE}/report/users/me/meetings",
            {
                "type": "past",
                "from": since.strftime("%Y-%m-%d"),
                "to": today.strftime("%Y-%m-%d"),
                "page_size": 300,
            },
            items_key="meetings",
            has_host_email=True,
        )
        _last_past_meetings_source = "report"
        return items
    except Exception as exc:  # noqa: BLE001 - scope fallback below
        text = str(exc)
        if "4711" not in text and "scope" not in text.lower():
            raise
        logger.info(
            "zoom.past_meetings_report_scope_missing, falling back to meetings list",
            extra={"error": text[:300]},
        )
        try:
            items = await _list_past_meetings_paged(
                client,
                bearer,
                f"{_ZOOM_API_BASE}/users/me/meetings",
                {"type": "past", "page_size": 300},
                items_key="meetings",
                has_host_email=False,
            )
            _last_past_meetings_source = "list"
            return items
        except Exception as exc2:  # noqa: BLE001 - scope fallback below
            text2 = str(exc2)
            if "4711" not in text2 and "scope" not in text2.lower():
                raise
            # Neither the report API nor the plain past-meetings list is
            # allowed by the token's scopes (typically a Server-to-Server
            # app missing ``meeting:read:list_meetings``). Cloud
            # recordings are the one endpoint such a token can still
            # read — they expose the meeting number, topic, start time
            # and duration, so ended meetings are still detected and
            # surfaced on the dashboard.
            logger.info(
                "zoom.past_meetings_list_scope_missing, falling back to recordings",
                extra={"error": text2[:300]},
            )
            recordings = await list_recordings()
            _last_past_meetings_source = "recordings"
            past: list[dict[str, Any]] = []
            for rec in recordings:
                meeting_id = str(rec.get("meeting_number") or "")
                if not meeting_id:
                    continue
                start_raw = rec.get("start_time")
                start_time: datetime | None = None
                if start_raw:
                    try:
                        start_time = datetime.fromisoformat(
                            str(start_raw).replace("Z", "+00:00")
                        )
                    except ValueError:
                        start_time = None
                    if start_time is not None and start_time.tzinfo is not None:
                        start_time = start_time.replace(tzinfo=None)
                past.append(
                    {
                        "meeting_id": meeting_id,
                        "topic": rec.get("meeting_title") or "Zoom meeting",
                        "host_id": rec.get("host_id") or "",
                        "host_email": "",
                        "start_time": start_time,
                        "duration_min": rec.get("duration") or 0,
                        "participants_count": 0,
                    }
                )
            return past


# ---------------------------------------------------------------------------
# Meeting participants report (Phase 8 live-meeting participant fetch)
# ---------------------------------------------------------------------------


async def list_ongoing_meetings() -> list[dict[str, Any]]:
    """List meetings currently in progress for the account.

    Calls ``GET /v2/users/me/meetings?type=live`` and normalizes each
    item into the same ``{meeting_id, topic, host_id, host_email,
    start_time, duration_min, participants_count}`` shape as
    :func:`list_past_meetings`. Used by the Dashboard start flow to
    auto-pick the user's real in-progress Zoom meeting instead of
    generating a fake id.

    Raises :class:`IntegrationNotConfigured` when credentials are
    missing and ``RuntimeError`` for API errors.
    """
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    response = await client.get(
        f"{_ZOOM_API_BASE}/users/me/meetings",
        headers={"Authorization": f"Bearer {bearer}"},
        params={"type": "live"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            "Zoom ongoing-meetings fetch failed: "
            f"{response.status_code} {response.text[:200]}"
        )
    payload = response.json()
    items: list[dict[str, Any]] = []
    for raw in payload.get("meetings") or []:
        item = _normalize_past_meeting(raw, has_host_email=False)
        if item is not None:
            items.append(item)
    return items


async def fetch_meeting_participants(
    meeting_id: str,
) -> list[dict[str, Any]]:
    """Fetch participant details for a meeting from the Zoom report API.

    Calls ``GET /v2/report/meetings/{meeting_id}/participants`` and
    follows ``next_page_token`` pagination. Returns a normalized list
    of ``{participant_id, display_name, email, participant_link, join_time, leave_time}``
    dicts (the link is the ``https://zoom.us/j/{meeting_id}`` join URL).
    ``email`` is only populated when the account setting allows
    participants to share their email addresses.

    Raises :class:`IntegrationNotConfigured` when credentials are
    missing, and ``RuntimeError`` for API errors (including Zoom's
    ``3001`` "meeting does not exist" body returned with HTTP 200).
    """
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    participants: list[dict[str, Any]] = []
    next_page_token = ""
    # Guard against a misbehaving API echoing the same next_page_token
    # forever (seen tokens short-circuit the loop).
    seen_tokens: set[str] = set()
    while True:
        params: dict[str, Any] = {"page_size": 300}
        if next_page_token:
            if next_page_token in seen_tokens:
                break
            seen_tokens.add(next_page_token)
            params["next_page_token"] = next_page_token
        response = await client.get(
            f"{_ZOOM_API_BASE}/report/meetings/{meeting_id}/participants",
            headers={"Authorization": f"Bearer {bearer}"},
            params=params,
        )
        if response.status_code != 200:
            raise RuntimeError(
                "Zoom participants fetch failed: "
                f"{response.status_code} {response.text[:200]}"
            )
        payload = response.json()
        # Zoom reports "meeting does not exist" (code 3001) inside a 200 body.
        if payload.get("code"):
            message = payload.get("message") or "Zoom meeting not found"
            raise RuntimeError(f"Zoom meeting not found ({payload.get('code')}): {message}")
        join_url = f"https://zoom.us/j/{meeting_id}"
        for raw in payload.get("participants") or []:
            participants.append(
                {
                    "participant_id": raw.get("id") or raw.get("user_id") or "",
                    "display_name": raw.get("user_name") or raw.get("name") or "Unknown",
                    "email": raw.get("email"),
                    "participant_link": join_url,
                    "join_time": raw.get("join_time"),
                    "leave_time": raw.get("leave_time"),
                }
            )
        next_page_token = payload.get("next_page_token") or ""
        if not next_page_token:
            break
    return participants


async def fetch_meeting_details(meeting_id: str) -> dict[str, Any]:
    """Fetch meeting metadata (topic, host, start time) from the Zoom API.

    Calls ``GET /v2/meetings/{meeting_id}`` and, when a ``host_id`` is
    returned, ``GET /v2/users/{host_id}`` (best-effort) to resolve the
    host's display name. Returns a normalized dict:
    ``{topic, host_name, host_email, start_time, duration}`` where
    ``host_name`` falls back to ``host_email`` (or an empty string)
    when the user lookup fails.

    Raises :class:`IntegrationNotConfigured` when credentials are
    missing, and ``RuntimeError`` for API errors (including Zoom's
    ``3001`` "meeting does not exist" body returned with HTTP 200).
    """
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    response = await client.get(
        f"{_ZOOM_API_BASE}/meetings/{meeting_id}",
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            "Zoom meeting details fetch failed: "
            f"{response.status_code} {response.text[:200]}"
        )
    payload = response.json()
    if payload.get("code"):
        message = payload.get("message") or "Zoom meeting not found"
        raise RuntimeError(f"Zoom meeting not found ({payload.get('code')}): {message}")

    host_id = payload.get("host_id") or ""
    host_email = payload.get("host_email") or ""
    host_name = ""
    if host_id:
        try:
            user_response = await client.get(
                f"{_ZOOM_API_BASE}/users/{host_id}",
                headers={"Authorization": f"Bearer {bearer}"},
            )
            if user_response.status_code == 200:
                user = user_response.json()
                display = (user.get("display_name") or "").strip()
                first = (user.get("first_name") or "").strip()
                last = (user.get("last_name") or "").strip()
                host_name = display or " ".join(part for part in (first, last) if part)
        except Exception:  # noqa: BLE001 - host name is best-effort
            logger.info(
                "zoom.host_name_lookup_failed", extra={"host_id": host_id}
            )
    if not host_name:
        host_name = host_email

    start_time = payload.get("start_time")
    parsed_start: datetime | None = None
    if start_time:
        try:
            parsed_start = datetime.fromisoformat(
                str(start_time).replace("Z", "+00:00")
            )
        except ValueError:
            parsed_start = None
    # The rest of the app uses naive UTC (``datetime.utcnow``); store
    # Zoom's UTC timestamp the same way so duration arithmetic (e.g.
    # ``end_live_meeting``) never mixes aware and naive datetimes.
    if parsed_start is not None and parsed_start.tzinfo is not None:
        parsed_start = parsed_start.replace(tzinfo=None)

    return {
        "topic": payload.get("topic"),
        "host_name": host_name,
        "host_email": host_email,
        "start_time": parsed_start,
        "duration": payload.get("duration"),
    }


# ---------------------------------------------------------------------------
# Webhook signature validation
# ---------------------------------------------------------------------------


def verify_webhook_signature(headers: dict[str, str], body: bytes) -> bool:
    """Validate the ``x-zm-signature`` header against ``ZOOM_WEBHOOK_SECRET``.

    Zoom sends ``v0=<hex_hmac_sha256>`` where the message is
    ``f"{timestamp}.{body_text}"`` (timestamp comes from
    ``x-zm-request-timestamp``). Returns True on match.

    If ``ZOOM_WEBHOOK_SECRET`` is not set, the function returns False
    (the integration is not configured to accept webhooks).
    """
    settings = get_settings()
    secret = settings.zoom_webhook_secret
    if not secret:
        return False

    signature_header = (
        headers.get("x-zm-signature")
        or headers.get("X-Zm-Signature")
        or headers.get("X-ZM-Signature")
        or ""
    )
    timestamp_header = (
        headers.get("x-zm-request-timestamp")
        or headers.get("X-Zm-Request-Timestamp")
        or headers.get("X-ZM-Request-Timestamp")
        or ""
    )
    if not signature_header or not timestamp_header:
        return False

    # The body is bytes. Zoom signs the decoded UTF-8 of the JSON.
    try:
        body_text = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else str(body)
    except Exception:
        return False

    message = f"v0:{timestamp_header}:{body_text}"
    digest = hmac.new(
        secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    expected = f"v0={digest}"
    return hmac.compare_digest(expected, signature_header)


# ---------------------------------------------------------------------------
# Helpers used by the routes and scheduler
# ---------------------------------------------------------------------------


async def fetch_meeting_metadata(recording_id: str) -> dict[str, Any]:
    """Return the raw Zoom recording metadata (used by webhooks)."""
    bearer = await _fetch_access_token()
    client = get_http_client()
    response = await client.get(
        f"{_ZOOM_API_BASE}/meetings/{recording_id}/recordings",
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"Zoom get recording metadata failed: {response.status_code} {response.text[:200]}"
        )
    return response.json()


def parse_recorded_event(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return ``{recording_id, meeting_title}`` from a Zoom webhook payload
    if the event is a recording.completed event. Returns None otherwise.
    """
    event = payload.get("event") or payload.get("Event") or ""
    if event != "recording.completed":
        return None
    payload_body = payload.get("payload") or {}
    obj = payload_body.get("object") or {}
    rec_id = obj.get("id") or obj.get("uuid")
    if not rec_id:
        return None
    return {
        "recording_id": str(rec_id),
        "meeting_title": obj.get("topic") or "Zoom meeting",
    }


# ---------------------------------------------------------------------------
# Job audit helpers
# ---------------------------------------------------------------------------


async def _record_job(
    meeting_id: str, status: JobStatus, error: str | None
) -> None:
    """Best-effort audit log writer (own session)."""
    factory = get_session_factory()
    async with factory() as session:
        job = JobRun(
            meeting_id=meeting_id,
            job_type=JobType.ZOOM_POLL,
            status=status,
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow(),
            error_message=error,
        )
        session.add(job)
        try:
            await session.commit()
        except Exception:  # pragma: no cover - best effort
            await session.rollback()
            logger.exception("zoom.audit_failed", extra={"meeting_id": meeting_id})


async def _already_imported(recording_id: str) -> bool:
    """Idempotency check: returns True if a Meeting with this Zoom
    recording id already exists."""
    factory = get_session_factory()
    async with factory() as session:
        existing = (
            await session.execute(
                select(Meeting).where(
                    Meeting.external_source == ExternalSource.ZOOM,
                    Meeting.external_recording_id == recording_id,
                )
            )
        ).scalar_one_or_none()
        return existing is not None


async def poll_and_import() -> list[Meeting]:
    """Discover new cloud recordings and import each one that hasn't
    been imported yet. Returns the list of newly imported Meetings.

    Used by the APScheduler job and as a manual trigger.
    """
    if not is_configured():
        await _record_job(
            meeting_id="",
            status=JobStatus.FAILED,
            error="SKIPPED: zoom not configured",
        )
        return []
    try:
        recordings = await list_recordings()
    except Exception as exc:  # noqa: BLE001
        logger.warning("zoom.list_failed", extra={"error": str(exc)})
        return []

    imported: list[Meeting] = []
    for rec in recordings:
        rec_id = rec.get("id")
        if not rec_id:
            continue
        if await _already_imported(rec_id):
            continue
        try:
            meeting = await import_recording(
                rec_id,
                rec.get("meeting_title"),
                session=None,
                meeting_number=rec.get("meeting_number"),
            )
            imported.append(meeting)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "zoom.import_failed",
                extra={"recording_id": rec_id, "error": str(exc)},
            )
    return imported
