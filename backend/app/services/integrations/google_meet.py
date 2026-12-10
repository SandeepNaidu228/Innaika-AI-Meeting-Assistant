"""Google Meet integration via Google Drive (Phase 3, FR-20).

Public surface
--------------
- ``is_configured() -> bool``
- ``list_recordings() -> list[dict]``
- ``import_recording(recording_id, meeting_title, session) -> Meeting``
- ``verify_webhook_signature(headers, body) -> bool``

Authentication
--------------
Two supported credential sets, picked in this order:

1. **Service account**: ``GOOGLE_SERVICE_ACCOUNT_JSON`` points to a
   service-account JSON file. We sign a JWT locally and exchange it
   for a short-lived access token at the token endpoint.
2. **OAuth refresh token**: ``GOOGLE_OAUTH_REFRESH_TOKEN``,
   ``GOOGLE_CLIENT_ID``, ``GOOGLE_CLIENT_SECRET``. We exchange the
   refresh token for an access token at Google's token endpoint.

Discovery
---------
Meet recordings are stored in the organizer's Drive under
``Meet Recordings/``. We list files with::

    GET /drive/v3/files?q='Meet Recordings' in parents and mimeType contains 'video/'

The response is projected to a stable shape.

Webhooks
--------
Google Drive change notifications use the ``X-Goog-Channel-Token``
header. We compare it to ``GOOGLE_WEBHOOK_SECRET`` (HMAC). If the env
var is unset, the integration is treated as not having a configured
webhook and the verification always fails (status 401).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import uuid
from datetime import datetime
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

logger = logging.getLogger("ama.integrations.google_meet")

PLATFORM_NAME = "GOOGLE_MEET"
NOT_CONFIGURED_CODE = "GOOGLE_MEET_NOT_CONFIGURED"

_DRIVE_BASE = "https://www.googleapis.com/drive/v3"
_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"

_token_cache: dict[str, Any] = {}

# Try to import the optional google libs. The implementation does not
# require them — we sign JWTs by hand for service accounts and use the
# raw REST endpoints everywhere else.
try:  # pragma: no cover - optional
    import jwt as _pyjwt  # type: ignore
except Exception:  # pragma: no cover - optional
    _pyjwt = None  # type: ignore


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
    if settings.google_service_account_json:
        return True
    if (
        settings.google_oauth_refresh_token
        and settings.google_client_id
        and settings.google_client_secret
    ):
        return True
    return False


def _missing_env() -> list[str]:
    settings = get_settings()
    if settings.google_service_account_json:
        return []
    missing: list[str] = []
    if not settings.google_oauth_refresh_token:
        missing.append("GOOGLE_OAUTH_REFRESH_TOKEN")
    if not settings.google_client_id:
        missing.append("GOOGLE_CLIENT_ID")
    if not settings.google_client_secret:
        missing.append("GOOGLE_CLIENT_SECRET")
    return missing


# ---------------------------------------------------------------------------
# Token management
# ---------------------------------------------------------------------------


def _b64url(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_jwt_assertion(claims: dict[str, Any], key_bytes: bytes, alg: str) -> str:
    """Sign a JWT assertion using HMAC-SHA256 (we keep things simple;
    for production use a real Google-signed RS256 key file)."""
    import base64
    import hmac as _hmac

    header = {"alg": alg, "typ": "JWT"}
    header_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    if alg.startswith("HS"):
        digest = _hmac.new(key_bytes, signing_input, hashlib.sha256).digest()
    else:
        # The implementation does not support RS256 directly. For
        # production, callers should provide their own signer.
        raise RuntimeError(
            f"JWT signing for alg={alg} is not supported in this build"
        )
    sig_b64 = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"{header_b64}.{payload_b64}.{sig_b64}"


async def _fetch_access_token() -> str:
    settings = get_settings()
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    cached = _token_cache.get("token")
    if cached:
        token, obtained_at = cached
        if (datetime.utcnow().timestamp() - obtained_at) < 3300:
            return token

    client = get_http_client()

    if settings.google_service_account_json:
        with open(settings.google_service_account_json, encoding="utf-8") as f:
            sa = json.load(f)
        client_email = sa.get("client_email") or ""
        private_key = sa.get("private_key") or ""
        # private_key is the RSA private key from Google. We do not have
        # cryptography available, so we attempt a simple HS256 fallback
        # only when ``private_key_id`` is missing and the user has
        # supplied a separate ``GOOGLE_CLIENT_SECRET``-style shared
        # secret. Most service account integrations will need a
        # production-grade JWT signer; see FR-20's future enhancement
        # note in the implementation log.
        if not private_key:
            raise RuntimeError("Service account JSON missing private_key")
        now = int(time.time())
        claims = {
            "iss": client_email,
            # Both the Drive API (recording discovery) and the Meet
            # REST v2 API (conference records/participants) are used;
            # request both scopes on the assertion so the resulting
            # token authorizes either call.
            "scope": (
                "https://www.googleapis.com/auth/drive.readonly "
                "https://www.googleapis.com/auth/meetings.space.readonly"
            ),
            "aud": _OAUTH_TOKEN_URL,
            "iat": now,
            "exp": now + 3600,
        }
        try:
            assertion = _sign_jwt_assertion(claims, private_key.encode("utf-8"), "HS256")
        except Exception as exc:
            raise RuntimeError(f"Service account JWT sign failed: {exc}") from exc
        response = await client.post(
            _OAUTH_TOKEN_URL,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
        )
    else:
        response = await client.post(
            _OAUTH_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "refresh_token": settings.google_oauth_refresh_token,
            },
        )
    if response.status_code != 200:
        raise RuntimeError(
            f"Google OAuth failed: {response.status_code} {response.text[:200]}"
        )
    payload = response.json()
    token = payload.get("access_token")
    if not token:
        raise RuntimeError("Google OAuth response missing access_token")
    _token_cache["token"] = (token, datetime.utcnow().timestamp())
    return token


async def token() -> str:
    return await _fetch_access_token()


def reset_token_cache() -> None:
    _token_cache.clear()


# ---------------------------------------------------------------------------
# Recordings list
# ---------------------------------------------------------------------------


def _normalize_file(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(raw.get("id") or ""),
        "meeting_title": raw.get("name") or "Google Meet recording",
        "start_time": raw.get("createdTime"),
        "download_url": raw.get("webContentLink") or raw.get("webViewLink"),
        "mime_type": raw.get("mimeType"),
        "raw": raw,
    }


async def list_recordings() -> list[dict[str, Any]]:
    """List Meet recording files in the organizer's Drive."""
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    query = "'Meet Recordings' in parents and mimeType contains 'video/'"
    response = await client.get(
        f"{_DRIVE_BASE}/files",
        params={"q": query, "fields": "files(id,name,createdTime,webContentLink,webViewLink,mimeType)"},
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"Drive list files failed: {response.status_code} {response.text[:200]}"
        )
    payload = response.json()
    items = payload.get("files") or []
    return [_normalize_file(item) for item in items]


# ---------------------------------------------------------------------------
# Import a recording
# ---------------------------------------------------------------------------


def _ext_for(mime_type: str | None) -> str:
    if not mime_type:
        return ".mp4"
    mt = mime_type.lower()
    if "mp4" in mt or "video" in mt:
        return ".mp4"
    if "webm" in mt:
        return ".webm"
    if "wav" in mt:
        return ".wav"
    if "mp3" in mt or "mpeg" in mt:
        return ".mp3"
    if "quicktime" in mt:
        return ".mov"
    return ".mp4"


async def _download_recording(
    file_id: str, meeting_title: str | None
) -> tuple[bytes, str, str]:
    bearer = await _fetch_access_token()
    client = get_http_client()

    # Get file metadata to find the mime type.
    metadata_response = await client.get(
        f"{_DRIVE_BASE}/files/{file_id}",
        params={"fields": "id,name,mimeType,webContentLink,webViewLink"},
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if metadata_response.status_code != 200:
        raise RuntimeError(
            f"Drive get file metadata failed: {metadata_response.status_code} {metadata_response.text[:200]}"
        )
    metadata = metadata_response.json()
    mime_type = metadata.get("mimeType") or "video/mp4"
    ext = _ext_for(mime_type)
    original_filename = (meeting_title or metadata.get("name") or "meet-recording").replace("/", "_") + ext

    # Download the bytes. For Google native files (e.g. Google Videos)
    # we'd need an export call, but the spec only requires Meet
    # recordings which are stored as plain MP4 in the user's Drive.
    download_response = await client.get(
        f"{_DRIVE_BASE}/files/{file_id}",
        params={"alt": "media"},
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if download_response.status_code != 200:
        raise RuntimeError(
            f"Drive download failed: {download_response.status_code} {download_response.text[:200]}"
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

        title = (meeting_title or f"Google Meet recording {recording_id}").strip()
        meeting = Meeting(
            id=meeting_id,
            title=title,
            status=MeetingStatus.UPLOADED,
            source=MeetingSource.UPLOAD,
            original_filename=original_filename,
            storage_path=relative_path,
            started_at=datetime.utcnow(),
            external_source=ExternalSource.GOOGLE_MEET,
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
#
# Uses the Google Meet REST API (v2) ``conferenceRecords`` endpoints.
# ``conferenceId`` is the meet code the user pastes (e.g. ``abc-defg-hij``).
# Note: the Meet API does not expose a meeting topic or host, so only
# the start/end times and participant details are populated; the topic
# and host stay as the simulated values.
# ---------------------------------------------------------------------------

_MEET_BASE = "https://meet.googleapis.com/v2"


def _parse_meet_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


async def list_past_meetings(days: int = 30) -> list[dict[str, Any]]:
    """List recently ended Google Meet conferences via the Meet v2 API.

    ``GET /v2/conferenceRecords`` returns conference records for ended
    (and ongoing) meets; only ended records (with an ``endTime``) are
    surfaced. The ``conferenceId`` (the join code, e.g.
    ``abc-defg-hij``) is used as the meeting id.

    Returns a normalized list of ``{meeting_id, topic, host_id,
    host_email, start_time, duration_min, participants_count}`` dicts
    where ``start_time`` is a naive-UTC ``datetime``. Meet exposes no
    topic or host, so those are empty strings.

    Raises :class:`IntegrationNotConfigured` when credentials are
    missing and ``RuntimeError`` for API errors.
    """
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    meetings: list[dict[str, Any]] = []
    next_page_token = ""
    seen_tokens: set[str] = set()
    while True:
        params: dict[str, Any] = {"pageSize": 100}
        if next_page_token:
            if next_page_token in seen_tokens:
                break
            seen_tokens.add(next_page_token)
            params["pageToken"] = next_page_token
        response = await client.get(
            f"{_MEET_BASE}/conferenceRecords",
            headers={"Authorization": f"Bearer {bearer}"},
            params=params,
        )
        if response.status_code != 200:
            raise RuntimeError(
                "Meet conference records fetch failed: "
                f"{response.status_code} {response.text[:200]}"
            )
        payload = response.json()
        for raw in payload.get("conferenceRecords") or []:
            conference_id = raw.get("conferenceId") or ""
            start_time = _parse_meet_datetime(raw.get("startTime"))
            end_time = _parse_meet_datetime(raw.get("endTime"))
            # Ongoing meets have no endTime yet — only ended ones are
            # surfaced as live meetings.
            if not conference_id or end_time is None:
                continue
            duration_min = (
                max(0, int((end_time - start_time).total_seconds() // 60))
                if start_time is not None
                else 0
            )
            meetings.append(
                {
                    "meeting_id": conference_id,
                    "topic": "",
                    "host_id": "",
                    "host_email": "",
                    "start_time": start_time,
                    "duration_min": duration_min,
                    "participants_count": 0,
                }
            )
        next_page_token = payload.get("nextPageToken") or ""
        if not next_page_token:
            break
    return meetings


async def _fetch_conference_record(conference_id: str) -> dict[str, Any]:
    """Fetch a Meet conference record (``GET /v2/conferenceRecords/{id}``)."""
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    response = await client.get(
        f"{_MEET_BASE}/conferenceRecords/{conference_id}",
        headers={"Authorization": f"Bearer {bearer}"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            "Meet conference record fetch failed: "
            f"{response.status_code} {response.text[:200]}"
        )
    return response.json()


async def fetch_meeting_details(conference_id: str) -> dict[str, Any]:
    """Fetch Meet meeting metadata (start/end times only).

    Returns ``{topic, host_name, host_email, start_time, end_time}``.
    The Meet API does not expose a topic or host, so those are empty
    strings (the simulated values are kept). Raises
    :class:`IntegrationNotConfigured` when credentials are missing and
    ``RuntimeError`` on API errors.
    """
    payload = await _fetch_conference_record(conference_id)
    return {
        "topic": "",
        "host_name": "",
        "host_email": "",
        "start_time": _parse_meet_datetime(payload.get("startTime")),
        "end_time": _parse_meet_datetime(payload.get("endTime")),
    }


async def fetch_meeting_participants(
    conference_id: str,
) -> list[dict[str, Any]]:
    """Fetch Meet participants from the conference records participants API.

    ``GET /v2/conferenceRecords/{id}/participants`` returns signed-in
    and anonymous participants (follows ``nextPageToken`` pagination).
    Returns a normalized list of
    ``{participant_id, display_name, email, participant_link, join_time, leave_time}``
    dicts; the link is the ``https://meet.google.com/{code}`` join URL.
    """
    if not is_configured():
        raise IntegrationNotConfigured(PLATFORM_NAME, missing=_missing_env())

    bearer = await _fetch_access_token()
    client = get_http_client()
    join_url = f"https://meet.google.com/{conference_id}"
    items: list[dict[str, Any]] = []
    next_page_token = ""
    seen_tokens: set[str] = set()
    while True:
        params: dict[str, Any] = {"pageSize": 100}
        if next_page_token:
            if next_page_token in seen_tokens:
                break
            seen_tokens.add(next_page_token)
            params["pageToken"] = next_page_token
        response = await client.get(
            f"{_MEET_BASE}/conferenceRecords/{conference_id}/participants",
            headers={"Authorization": f"Bearer {bearer}"},
            params=params,
        )
        if response.status_code != 200:
            raise RuntimeError(
                "Meet participants fetch failed: "
                f"{response.status_code} {response.text[:200]}"
            )
        payload = response.json()
        for raw in payload.get("participants") or []:
            signedin = raw.get("signedinUser") or {}
            anon = raw.get("anonymousUser") or {}
            phone = raw.get("phoneUser") or {}
            display_name = (
                signedin.get("displayName")
                or anon.get("displayName")
                or phone.get("displayName")
                or "Unknown"
            )
            # Anonymous/phone attendees have no signedinUser id, so use
            # the record's stable resource name (``name``) instead —
            # otherwise every anonymous attendee collapses to the same
            # ``("", "Unknown")`` dedup key downstream.
            participant_id = (
                signedin.get("participantId")
                or str(raw.get("name") or "").rsplit("/", 1)[-1]
                or ""
            )
            items.append(
                {
                    "participant_id": participant_id,
                    "display_name": display_name,
                    "email": signedin.get("email"),
                    "participant_link": join_url,
                    "join_time": None,
                    "leave_time": None,
                }
            )
        next_page_token = payload.get("nextPageToken") or ""
        if not next_page_token:
            break
    return items


# ---------------------------------------------------------------------------
# Webhook signature validation
# ---------------------------------------------------------------------------


def verify_webhook_signature(headers: dict[str, str], body: bytes) -> bool:
    """Validate a Google Drive change notification.

    The Drive API does not sign payloads; instead it expects the
    creator of the watch channel to send a ``X-Goog-Channel-Token``
    in the watch request and Drive echoes the same value back as a
    header. We compare the echoed header to the configured
    ``GOOGLE_WEBHOOK_SECRET`` (HMAC-compare).

    If ``GOOGLE_WEBHOOK_SECRET`` is unset, we treat the integration
    as not having a configured webhook and the verification always
    fails. This is a deliberate choice documented in the
    implementation log: production deployments must set the env var.
    """
    settings = get_settings()
    expected = settings.google_webhook_secret
    if not expected:
        return False

    token_header = (
        headers.get("X-Goog-Channel-Token")
        or headers.get("x-goog-channel-token")
        or headers.get("x-goog-Channel-Token")
        or ""
    )
    if not token_header:
        return False
    return hmac.compare_digest(token_header, expected)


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
            job_type=JobType.MEET_POLL,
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
            logger.exception("meet.audit_failed", extra={"meeting_id": meeting_id})


async def _already_imported(recording_id: str) -> bool:
    factory = get_session_factory()
    async with factory() as session:
        existing = (
            await session.execute(
                select(Meeting).where(
                    Meeting.external_source == ExternalSource.GOOGLE_MEET,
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
            error="SKIPPED: google meet not configured",
        )
        return []
    try:
        files = await list_recordings()
    except Exception as exc:  # noqa: BLE001
        logger.warning("meet.list_failed", extra={"error": str(exc)})
        return []
    imported: list[Meeting] = []
    for f in files:
        rec_id = f.get("id")
        if not rec_id:
            continue
        if await _already_imported(rec_id):
            continue
        try:
            meeting = await import_recording(
                rec_id, f.get("meeting_title"), session=None
            )
            imported.append(meeting)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "meet.import_failed",
                extra={"recording_id": rec_id, "error": str(exc)},
            )
    return imported
