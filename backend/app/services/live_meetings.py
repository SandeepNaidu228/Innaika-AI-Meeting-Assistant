"""Phase 8: real platform live-meeting session service.

Only real meetings are tracked — no fake ids are ever generated.
:func:`start_live_meeting` requires a real platform meeting id or join
link (or auto-detects the user's in-progress Zoom meeting when zoom is
configured) and, when the platform API is configured, validates it and
pulls the real topic / host / start time. The service captures the
meeting number, topic, host and start time, lets the caller add
participants (display name, participant id, live participant link,
email), records the end time/duration, and — when the meeting ends —
auto-collects the real platform details and participant report so the
live meeting's data is updated. Finally :func:`upload_recording`
converts the live meeting into a real ``Meeting`` row (copying the
metadata and participant list) so the normal processing pipeline can
run and name speakers after the participants.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.models import (
    ExternalSource,
    Meeting,
    MeetingSource,
    MeetingStatus,
    Participant,
    ParticipantRole,
    SpeakerMapping,
    TranscriptSegment,
    User,
)
from app.models.live_meeting import LiveMeeting, LiveMeetingStatus, LiveParticipant
from app.pipeline import start_pipeline_background
from app.schemas.live_meeting import (
    LiveMeetingRead,
    LiveMeetingUploadResponse,
    LiveParticipantCreate,
    LiveParticipantRead,
)
from app.services.integrations.base import IntegrationNotConfigured
from app.services.storage import get_storage

logger = logging.getLogger("ama.live_meetings")

# ---------------------------------------------------------------------------
# File validation (mirrors routes/meetings.py + routes/recording.py)
# ---------------------------------------------------------------------------

ALLOWED_EXTENSIONS = {
    ".mp3", ".wav", ".mp4", ".webm", ".m4a", ".m4b", ".m4v", ".mov",
    ".mkv", ".aac", ".ogg", ".oga", ".opus", ".flac", ".wma", ".mpg",
    ".mpeg", ".avi", ".3gp",
}

ALLOWED_MIME_TYPES = {
    "audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav", "audio/wave",
    "video/mp4", "audio/webm", "video/webm", "audio/mp4", "audio/x-m4a",
    "video/x-m4v", "video/quicktime", "audio/aac", "audio/x-aac",
    "audio/ogg", "audio/x-ogg", "video/ogg", "audio/opus", "audio/flac",
    "audio/x-flac", "audio/x-ms-wma", "video/x-msvideo", "video/mpeg",
    "video/x-matroska", "audio/x-matroska", "video/3gpp", "audio/3gpp",
}

_PLATFORM_TO_SOURCE = {
    "zoom": ExternalSource.ZOOM,
    "teams": ExternalSource.TEAMS,
    "google_meet": ExternalSource.GOOGLE_MEET,
}


def _ext_of(filename: str) -> str:
    return Path(filename).suffix.lower()


_ZOOM_LINK_RE = re.compile(r"/(?:j|wc/join)/(\d+)")
_MEET_LINK_RE = re.compile(r"meet\.google\.com/([a-z0-9]{3}-[a-z0-9]{4}-[a-z0-9]{3})")


def _normalize_meeting_number(value: str) -> str:
    """Accept a plain meeting id or a full platform join link.

    ``https://zoom.us/j/82994031257?pwd=...`` → ``82994031257`` and
    ``https://meet.google.com/abc-defg-hij`` → ``abc-defg-hij``.
    Teams join URLs are passed through untouched — Microsoft Graph
    resolves them natively. Plain ids pass through unchanged.
    """
    value = value.strip()
    match = _ZOOM_LINK_RE.search(value)
    if match:
        return match.group(1)
    match = _MEET_LINK_RE.search(value)
    if match:
        return match.group(1)
    return value


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _default_host(session: AsyncSession) -> str:
    user = (
        await session.execute(select(User).order_by(User.created_at).limit(1))
    ).scalar_one_or_none()
    return user.name if user else "Host"


async def _load_live_meeting(
    session: AsyncSession, live_id: str
) -> LiveMeeting:
    lm = (
        await session.execute(
            select(LiveMeeting)
            .options(selectinload(LiveMeeting.participants))
            .where(LiveMeeting.id == live_id)
        )
    ).scalar_one_or_none()
    if lm is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "LIVE_MEETING_NOT_FOUND",
                "message": f"Live meeting {live_id} not found",
                "details": {},
            },
        )
    return lm


def _to_read(
    lm: LiveMeeting, participants: list[LiveParticipant] | None = None
) -> LiveMeetingRead:
    if participants is None:
        participants = lm.participants
    return LiveMeetingRead(
        id=lm.id,
        platform=lm.platform,
        meeting_number=lm.meeting_number,
        topic=lm.topic,
        host_name=lm.host_name,
        started_at=lm.started_at,
        ended_at=lm.ended_at,
        duration_seconds=lm.duration_seconds,
        status=lm.status,
        meeting_id=lm.meeting_id,
        participants=[
            LiveParticipantRead.model_validate(p) for p in participants
        ],
    )


async def _fetch_platform_details(
    platform: str, meeting_number: str
) -> dict:
    """Fetch real meeting metadata from the platform API when configured.

    Returns ``{}`` when the integration is not configured (the caller
    keeps whatever topic/host the user provided). When the API rejects
    the id, raises ``502 {PLATFORM}_FETCH_FAILED`` so a fake or
    nonexistent meeting can never be saved as a live meeting.
    """
    from app.services.integrations import google_meet as meet_service
    from app.services.integrations import teams as teams_service
    from app.services.integrations import zoom as zoom_service

    service = {
        "zoom": zoom_service,
        "teams": teams_service,
        "google_meet": meet_service,
    }[platform]
    if not service.is_configured():
        return {}
    api_meeting_id = (
        meeting_number.replace(" ", "") if platform == "zoom" else meeting_number
    )
    try:
        return await service.fetch_meeting_details(api_meeting_id)
    except Exception as exc:  # noqa: BLE001 - surface API failures to the UI
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": f"{platform.upper()}_FETCH_FAILED",
                "message": str(exc),
                "details": {},
            },
        ) from exc


# ---------------------------------------------------------------------------
# Session lifecycle
# ---------------------------------------------------------------------------


async def start_live_meeting(
    session: AsyncSession,
    platform: str,
    meeting_number: str | None = None,
    topic: str | None = None,
    host_name: str | None = None,
) -> LiveMeetingRead:
    if platform not in _PLATFORM_TO_SOURCE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "UNKNOWN_PLATFORM",
                "message": (
                    f"Unknown platform '{platform}'; expected one of "
                    "zoom, teams, google_meet"
                ),
                "details": {"platform": platform},
            },
        )

    # No random ids: only real platform meetings are tracked. A pasted
    # join link is normalized down to the meeting id, and (zoom only)
    # an empty id auto-detects the user's currently in-progress meeting.
    cleaned = _normalize_meeting_number(meeting_number) if meeting_number else ""
    if not cleaned and platform == "zoom":
        from app.services.integrations import zoom as zoom_service

        if zoom_service.is_configured():
            try:
                ongoing = await zoom_service.list_ongoing_meetings()
            except Exception as exc:  # noqa: BLE001 - auto-detect is best-effort
                logger.info(
                    "live_meetings.ongoing_lookup_failed",
                    extra={"error": str(exc)},
                )
                ongoing = []
            if ongoing:
                first = ongoing[0]
                cleaned = first["meeting_id"]
                topic = topic or (first.get("topic") or None)

    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "MEETING_NUMBER_REQUIRED",
                "message": (
                    "A real meeting id or join link is required — the app never "
                    "generates fake meeting ids. Paste the platform meeting link "
                    "or id, or leave the field empty to auto-detect your live "
                    "Zoom meeting."
                ),
                "details": {"platform": platform},
            },
        )

    # Zoom ids are stored without the display spaces (``82994031257``
    # not ``829 9403 1257``) so they match the ended-meeting detection
    # and fetch flows, which always use the plain digits. This keeps the
    # ``meeting_number`` unique constraint meaningful.
    if platform == "zoom":
        cleaned = cleaned.replace(" ", "")

    # Compare against the normalized value and its spaced variant so a
    # legacy row stored with display spaces is still caught (409, not a
    # raw unique-constraint 500).
    existing = (
        await session.execute(
            select(LiveMeeting.id).where(
                LiveMeeting.meeting_number.in_([cleaned, cleaned.replace(" ", "")])
            )
        )
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "MEETING_ALREADY_TRACKED",
                "message": f"Meeting {cleaned} is already tracked as a live meeting",
                "details": {"meeting_number": cleaned},
            },
        )

    # Validate the id against the platform API when configured and pull
    # the real metadata, so only genuine meetings are saved.
    details = await _fetch_platform_details(platform, cleaned)
    started_at = datetime.utcnow()
    if details.get("topic"):
        topic = topic or details["topic"]
    if details.get("host_name"):
        host_name = host_name or details["host_name"]
    if details.get("start_time"):
        started_at = details["start_time"]

    display = {
        "zoom": "Zoom",
        "teams": "Teams",
        "google_meet": "Google Meet",
    }[platform]
    lm = LiveMeeting(
        id=str(uuid.uuid4()),
        platform=platform,
        meeting_number=cleaned,
        topic=(topic or f"{display} meeting").strip(),
        host_name=(host_name or await _default_host(session)).strip() or "Host",
        started_at=started_at,
        # The real duration is only known once the meeting ends
        # (``end_live_meeting`` computes it) — never assume it early.
        duration_seconds=None,
        status=LiveMeetingStatus.ACTIVE,
    )
    session.add(lm)
    await session.commit()
    await session.refresh(lm)
    # A freshly committed row has no loaded ``participants`` collection;
    # pass an empty list so the read model never triggers a lazy load.
    return _to_read(lm, participants=[])


async def list_live_meetings(session: AsyncSession) -> list[LiveMeetingRead]:
    rows = (
        await session.execute(
            select(LiveMeeting)
            .options(selectinload(LiveMeeting.participants))
            .order_by(LiveMeeting.created_at.desc())
            .limit(50)
        )
    ).scalars().unique().all()
    return [_to_read(lm) for lm in rows]


async def get_live_meeting(
    session: AsyncSession, live_id: str
) -> LiveMeetingRead:
    return _to_read(await _load_live_meeting(session, live_id))


async def end_live_meeting(
    session: AsyncSession, live_id: str
) -> LiveMeetingRead:
    lm = await _load_live_meeting(session, live_id)
    if lm.status == LiveMeetingStatus.UPLOADED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ALREADY_UPLOADED",
                "message": "Recording already uploaded for this meeting",
                "details": {},
            },
        )
    if lm.status != LiveMeetingStatus.ENDED:
        lm.ended_at = datetime.utcnow()
        if lm.started_at:
            lm.duration_seconds = max(
                0.0, (lm.ended_at - lm.started_at).total_seconds()
            )
        lm.status = LiveMeetingStatus.ENDED
        await session.commit()
        await session.refresh(lm)
        # The meeting just ended — pull the real details + participant
        # report from the platform so the live meeting's data is updated
        # (best-effort; ending never depends on the platform API).
        await _collect_ended_meeting_data(session, lm)
    return _to_read(lm)


async def discard_live_meeting(
    session: AsyncSession, live_id: str
) -> None:
    lm = await _load_live_meeting(session, live_id)
    if lm.status == LiveMeetingStatus.UPLOADED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ALREADY_UPLOADED",
                "message": "Recording already uploaded for this meeting",
                "details": {},
            },
        )
    await session.delete(lm)
    await session.commit()


async def _collect_ended_meeting_data(
    session: AsyncSession, lm: LiveMeeting
) -> None:
    """Best-effort data collection after a live meeting ends.

    For platforms with a configured API, re-fetches the meeting details
    (topic / host / start time) and the participant report (names, ids,
    join links, emails) and updates the live meeting. Failures are
    logged and swallowed — ending the meeting must never depend on the
    platform API.
    """
    from app.services.integrations import google_meet as meet_service
    from app.services.integrations import teams as teams_service
    from app.services.integrations import zoom as zoom_service

    service = {
        "zoom": zoom_service,
        "teams": teams_service,
        "google_meet": meet_service,
    }.get(lm.platform)
    if service is None or not service.is_configured():
        return
    api_meeting_id = (
        lm.meeting_number.replace(" ", "")
        if lm.platform == "zoom"
        else lm.meeting_number
    )
    try:
        details = await service.fetch_meeting_details(api_meeting_id)
        if details.get("topic"):
            lm.topic = details["topic"]
        if details.get("host_name"):
            lm.host_name = details["host_name"]
        if details.get("start_time"):
            lm.started_at = details["start_time"]
        participants = await service.fetch_meeting_participants(api_meeting_id)
        existing = {
            p.participant_id or p.display_name for p in lm.participants
        }
        added = 0
        for item in participants:
            key = item["participant_id"] or item["display_name"]
            if key in existing:
                continue
            session.add(
                LiveParticipant(
                    id=str(uuid.uuid4()),
                    live_meeting_id=lm.id,
                    display_name=item["display_name"],
                    participant_id=item["participant_id"] or None,
                    participant_link=item.get("participant_link") or "",
                    email=item["email"],
                )
            )
            existing.add(key)
            added += 1
        await session.commit()
        if added:
            await session.refresh(lm, attribute_names=["participants"])
        logger.info(
            "live_meetings.ended_data_collected",
            extra={
                "live_id": lm.id,
                "platform": lm.platform,
                "participants_added": added,
            },
        )
    except Exception as exc:  # noqa: BLE001 - best-effort collection
        logger.info(
            "live_meetings.ended_data_collect_failed",
            extra={"live_id": lm.id, "platform": lm.platform, "error": str(exc)},
        )


# ---------------------------------------------------------------------------
# Participants
# ---------------------------------------------------------------------------


async def add_participant(
    session: AsyncSession,
    live_id: str,
    payload: LiveParticipantCreate,
) -> LiveParticipantRead:
    lm = await _load_live_meeting(session, live_id)
    if lm.status == LiveMeetingStatus.UPLOADED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ALREADY_UPLOADED",
                "message": "Recording already uploaded for this meeting",
                "details": {},
            },
        )
    lp = LiveParticipant(
        id=str(uuid.uuid4()),
        live_meeting_id=lm.id,
        display_name=payload.display_name.strip(),
        participant_id=(payload.participant_id or "").strip() or None,
        participant_link=(payload.participant_link or "").strip() or None,
        email=(payload.email or "").strip() or None,
    )
    session.add(lp)
    await session.commit()
    await session.refresh(lp)
    return LiveParticipantRead.model_validate(lp)


async def remove_participant(
    session: AsyncSession, live_id: str, participant_id: str
) -> None:
    lm = await _load_live_meeting(session, live_id)
    if lm.status == LiveMeetingStatus.UPLOADED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ALREADY_UPLOADED",
                "message": "Recording already uploaded for this meeting",
                "details": {},
            },
        )
    lp = (
        await session.execute(
            select(LiveParticipant).where(
                LiveParticipant.id == participant_id,
                LiveParticipant.live_meeting_id == lm.id,
            )
        )
    ).scalar_one_or_none()
    if lp is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "LIVE_PARTICIPANT_NOT_FOUND",
                "message": "Participant not found in this live meeting",
                "details": {},
            },
        )
    await session.delete(lp)
    await session.commit()


async def fetch_participants_from_platform(
    session: AsyncSession,
    live_id: str,
    meeting_number: str | None = None,
) -> LiveMeetingRead:
    """Auto-fetch meeting + participant details from the platform API.

    When ``meeting_number`` is provided it replaces the live meeting's
    displayed id first (so a real platform id / join link can be used).
    Meeting metadata (topic, host name, start time) fetched from the
    platform replaces the simulated values, and the participants are
    fetched and appended (deduplicated by participant id, falling back
    to display name); each keeps the platform-provided join link.

    Supported platforms: Zoom (meeting + report APIs), Teams (Microsoft
    Graph online meetings), Google Meet (Meet v2 conference records —
    times + participants only; no topic/host are exposed). Raises 503
    ``{PLATFORM}_NOT_CONFIGURED`` when the integration is not
    configured and 502 ``{PLATFORM}_FETCH_FAILED`` on API errors.
    """
    lm = await _load_live_meeting(session, live_id)
    if lm.status == LiveMeetingStatus.UPLOADED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ALREADY_UPLOADED",
                "message": "Recording already uploaded for this meeting",
                "details": {},
            },
        )

    if meeting_number is not None:
        cleaned = _normalize_meeting_number(meeting_number)
        if not cleaned:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_MEETING_NUMBER",
                    "message": "meeting_number cannot be empty",
                    "details": {},
                },
            )
        lm.meeting_number = cleaned
        await session.commit()

    # Imported lazily so the feature flag stays cheap when unused.
    from app.services.integrations import google_meet as meet_service
    from app.services.integrations import teams as teams_service
    from app.services.integrations import zoom as zoom_service

    platform_services = {
        "zoom": zoom_service,
        "teams": teams_service,
        "google_meet": meet_service,
    }
    service = platform_services[lm.platform]

    # Zoom meeting numbers are displayed with spaces; the API needs the
    # digits. Teams/Meet ids pass through unchanged (they may be URLs).
    api_meeting_id = (
        lm.meeting_number.replace(" ", "")
        if lm.platform == "zoom"
        else lm.meeting_number
    )
    try:
        # Fetch the metadata first so a bad id fails fast before the
        # (heavier) participants call.
        details = await service.fetch_meeting_details(api_meeting_id)
        fetched = await service.fetch_meeting_participants(api_meeting_id)
    except IntegrationNotConfigured as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": service.NOT_CONFIGURED_CODE,
                "message": str(exc),
                "details": {
                    "platform": exc.platform,
                    "missing_env_vars": exc.missing,
                },
            },
        ) from exc
    except Exception as exc:  # noqa: BLE001 - surface API failures to the UI
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": f"{lm.platform.upper()}_FETCH_FAILED",
                "message": str(exc),
                "details": {},
            },
        ) from exc

    # Replace the simulated topic / host / start time with the real
    # platform values when the API returned them (Google Meet exposes
    # none of these, so its simulated values are kept).
    if details.get("topic"):
        lm.topic = details["topic"]
    if details.get("host_name"):
        lm.host_name = details["host_name"]
    if details.get("start_time"):
        lm.started_at = details["start_time"]

    existing = {
        p.participant_id or p.display_name for p in lm.participants
    }
    added = 0
    for item in fetched:
        key = item["participant_id"] or item["display_name"]
        if key in existing:
            continue
        session.add(
            LiveParticipant(
                id=str(uuid.uuid4()),
                live_meeting_id=lm.id,
                display_name=item["display_name"],
                participant_id=item["participant_id"] or None,
                participant_link=item.get("participant_link") or "",
                email=item["email"],
            )
        )
        existing.add(key)
        added += 1
    await session.commit()
    logger.info(
        "live_meetings.participants_fetched",
        extra={
            "live_id": lm.id,
            "platform": lm.platform,
            "meeting_number": lm.meeting_number,
            "fetched": len(fetched),
            "added": added,
        },
    )
    # The in-session ``participants`` collection was already loaded
    # (empty) before the inserts; refresh it so the read model reflects
    # the newly added rows instead of the stale identity-map state.
    await session.refresh(lm, attribute_names=["participants"])
    return _to_read(lm)


# ---------------------------------------------------------------------------
# Auto-detection of ended real platform meetings
# ---------------------------------------------------------------------------

# Default topic / host shown when the platform API doesn't expose them
# (Meet has neither; Teams enriches them from the meeting itself).
_PLATFORM_DEFAULTS = {
    "zoom": ("Zoom meeting", "Zoom host"),
    "teams": ("Teams meeting", "Teams host"),
    "google_meet": ("Google Meet meeting", "Meet host"),
}


def _platform_api_id(platform: str, meeting_number: str) -> str:
    """The id form the platform API expects (Zoom numbers are stored
    without display spaces)."""
    return meeting_number.replace(" ", "") if platform == "zoom" else meeting_number


def _dedupe_key(platform: str, meeting_number: str) -> str:
    return _platform_api_id(platform, meeting_number)


async def detect_ended_meetings(
    session: AsyncSession,
    platform: str | None = None,
    *,
    raise_on_error: bool = False,
    notes: list[str] | None = None,
) -> list[LiveMeetingRead]:
    """Poll the platform APIs for recently ended meetings and surface them
    as live meetings.

    Called by the scheduler (and a manual Dashboard trigger) so a real
    meeting the user held in Zoom / Teams / Google Meet pops into the
    website with its meeting id, topic, host and start/end times —
    before the recording is uploaded. The user then uploads the recorded
    video manually from the popup and the normal pipeline (transcribe →
    summarize → action items → auto email) takes over.

    When ``platform`` is None (the default) every configured platform is
    checked; otherwise only that platform. Idempotent: meetings already
    detected (a ``LiveMeeting`` with the same ``meeting_number``) or
    already uploaded/imported (a ``Meeting`` with the same platform +
    ``external_meeting_id``) are skipped. Each detected meeting's
    participants are fetched from the platform's report API and stored
    with their join links/emails; for Zoom the host is added as a
    participant when the report omits them, so the host is always
    included in the automatic summary email recipients.

    When ``raise_on_error`` is True (manual trigger), a platform API
    failure raises a 502 ``{PLATFORM}_DETECT_FAILED`` HTTPException
    instead of silently returning an empty list. When ``notes`` is a
    list, human-readable warnings about degraded detection (e.g. a Zoom
    token whose scopes only allow cloud recordings) are appended so the
    UI can explain why few/no meetings were found.

    Returns the newly detected meetings as read models.
    """
    from app.services.integrations import google_meet as meet_service
    from app.services.integrations import teams as teams_service
    from app.services.integrations import zoom as zoom_service

    platform_services = {
        "zoom": zoom_service,
        "teams": teams_service,
        "google_meet": meet_service,
    }
    if platform is not None and platform not in platform_services:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "UNKNOWN_PLATFORM",
                "message": (
                    f"Unknown platform '{platform}'; expected one of "
                    "zoom, teams, google_meet"
                ),
                "details": {"platform": platform},
            },
        )
    platforms = [platform] if platform else list(platform_services)
    created: list[LiveMeeting] = []

    for name in platforms:
        service = platform_services[name]
        if not service.is_configured():
            continue
        try:
            past = await service.list_past_meetings(days=30)
            if name == "zoom" and notes is not None:
                source = zoom_service.last_past_meetings_source()
                if source == "recordings":
                    notes.append(
                        "Zoom: your app token can only read cloud recordings "
                        "(the meeting:read:list_meetings scope is missing), so "
                        "only meetings with a cloud recording are detected. "
                        "Add that scope in Zoom Marketplace (then restart the "
                        "backend) to list all past meetings automatically."
                    )
        except Exception as exc:  # noqa: BLE001 - polling must never crash
            logger.warning(
                "live_meetings.detect_failed",
                extra={"platform": name, "error": str(exc)},
            )
            if raise_on_error:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail={
                        "code": f"{name.upper()}_DETECT_FAILED",
                        "message": str(exc),
                        "details": {},
                    },
                ) from exc
            continue
        if not past:
            continue

        # Platform meeting numbers are stored without display spaces
        # (Zoom) so legacy spaced rows still dedupe against the API's
        # plain ids instead of tripping the unique constraint.
        known_live = {
            _dedupe_key(name, value or "")
            for value in (
                await session.execute(select(LiveMeeting.meeting_number))
            ).scalars().all()
        }
        known_meetings = set(
            (
                await session.execute(
                    select(Meeting.external_meeting_id).where(
                        Meeting.external_source == _PLATFORM_TO_SOURCE[name],
                        Meeting.external_meeting_id.is_not(None),
                    )
                )
            ).scalars().all()
        )

        default_topic, default_host = _PLATFORM_DEFAULTS[name]
        for item in past:
            meeting_id = item["meeting_id"]
            if _dedupe_key(name, meeting_id) in known_live or meeting_id in known_meetings:
                continue
            start_time = item.get("start_time")
            duration_min = int(item.get("duration_min") or 0)
            ended_at = (
                start_time + timedelta(minutes=duration_min)
                if start_time is not None
                else None
            )
            host_email = item.get("host_email") or ""
            lm = LiveMeeting(
                id=str(uuid.uuid4()),
                platform=name,
                meeting_number=meeting_id,
                topic=(item.get("topic") or default_topic).strip(),
                host_name=(host_email or default_host).strip() or default_host,
                started_at=start_time or datetime.utcnow(),
                ended_at=ended_at,
                duration_seconds=(
                    float(duration_min * 60) if duration_min else None
                ),
                status=LiveMeetingStatus.ENDED,
            )
            session.add(lm)
            created.append(lm)
            known_live.add(_dedupe_key(name, meeting_id))

    if not created:
        return []

    await session.commit()

    # Enrich (Teams subject/organizer) + attach participants for the
    # newly detected meetings. The Zoom host is added as a participant
    # (using their email) when the report omits them, so the automatic
    # summary email always reaches the host too.
    for lm in created:
        service = platform_services[lm.platform]
        api_meeting_id = _platform_api_id(lm.platform, lm.meeting_number)
        # Call records carry no subject/organizer — pull them from the
        # online meeting so the card shows the real topic + host.
        if lm.platform == "teams":
            try:
                details = await service.fetch_meeting_details(api_meeting_id)
                if details.get("topic"):
                    lm.topic = details["topic"]
                if details.get("host_name"):
                    lm.host_name = details["host_name"]
                elif details.get("host_email"):
                    lm.host_name = details["host_email"]
            except Exception as exc:  # noqa: BLE001 - enrichment is best-effort
                logger.info(
                    "live_meetings.teams_enrich_failed",
                    extra={"meeting_number": lm.meeting_number, "error": str(exc)},
                )
        try:
            fetched = await service.fetch_meeting_participants(api_meeting_id)
        except Exception as exc:  # noqa: BLE001 - participants are best-effort
            logger.info(
                "live_meetings.detect_participants_failed",
                extra={
                    "platform": lm.platform,
                    "meeting_number": lm.meeting_number,
                    "error": str(exc),
                },
            )
            fetched = []
        seen: set[str] = set()
        host_email = (lm.host_name or "").lower().strip()
        has_host = False
        for p in fetched:
            key = p["participant_id"] or p["display_name"]
            if key in seen:
                continue
            seen.add(key)
            if p["email"] and p["email"].lower() == host_email:
                has_host = True
            session.add(
                LiveParticipant(
                    id=str(uuid.uuid4()),
                    live_meeting_id=lm.id,
                    display_name=p["display_name"],
                    participant_id=p["participant_id"] or None,
                    participant_link=p.get("participant_link") or "",
                    email=p["email"],
                )
            )
        if (
            lm.platform == "zoom"
            and lm.host_name
            and lm.host_name != _PLATFORM_DEFAULTS["zoom"][1]
            and not has_host
        ):
            session.add(
                LiveParticipant(
                    id=str(uuid.uuid4()),
                    live_meeting_id=lm.id,
                    display_name=lm.host_name,
                    participant_id=None,
                    participant_link=f"https://zoom.us/j/{lm.meeting_number}",
                    email=lm.host_name,
                )
            )
    await session.commit()

    for lm in created:
        await session.refresh(lm, attribute_names=["participants"])
    logger.info(
        "live_meetings.detected",
        extra={"count": len(created), "meeting_ids": [lm.meeting_number for lm in created]},
    )
    return [_to_read(lm) for lm in created]


async def detect_ended_zoom_meetings(
    session: AsyncSession,
    *,
    raise_on_error: bool = False,
) -> list[LiveMeetingRead]:
    """Backward-compatible wrapper: detect ended meetings for Zoom only."""
    return await detect_ended_meetings(
        session, platform="zoom", raise_on_error=raise_on_error
    )


# ---------------------------------------------------------------------------
# Upload the recorded video → real Meeting + pipeline
# ---------------------------------------------------------------------------


async def upload_recording(
    session: AsyncSession,
    live_id: str,
    file,
    title: str | None = None,
) -> LiveMeetingUploadResponse:
    """Attach the recorded video to the live meeting.

    Creates a real ``Meeting`` (copying topic, host metadata, start/end
    times and duration), copies the live participants into
    ``participants``, then kicks off the normal processing pipeline so
    the transcript's speaker labels are later auto-mapped to the
    participant names.
    """
    lm = await _load_live_meeting(session, live_id)
    if lm.status == LiveMeetingStatus.UPLOADED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ALREADY_UPLOADED",
                "message": "Recording already uploaded for this meeting",
                "details": {},
            },
        )

    ext = _ext_of(file.filename or "") or ".mp4"
    mime = (file.content_type or "").lower()
    if ext not in ALLOWED_EXTENSIONS and mime not in ALLOWED_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={
                "code": "UNSUPPORTED_MEDIA_TYPE",
                "message": f"Unsupported file type: ext={ext}, mime={mime}",
                "details": {"ext": ext, "mime": mime},
            },
        )

    settings = get_settings()
    contents = await file.read()
    if len(contents) > settings.max_upload_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={
                "code": "FILE_TOO_LARGE",
                "message": f"File exceeds {settings.max_upload_mb} MB",
                "details": {"max_bytes": settings.max_upload_bytes},
            },
        )

    storage = get_storage()
    meeting_id = str(uuid.uuid4())
    relative_path = await storage.save_bytes(
        contents, f"{meeting_id}{ext}", subdir="recordings"
    )

    meeting_title = (title or lm.topic).strip() or f"{lm.platform} meeting"
    meeting = Meeting(
        id=meeting_id,
        title=meeting_title,
        status=MeetingStatus.UPLOADED,
        source=MeetingSource.UPLOAD,
        original_filename=file.filename,
        storage_path=relative_path,
        started_at=lm.started_at,
        ended_at=lm.ended_at,
        duration_seconds=lm.duration_seconds,
        external_source=_PLATFORM_TO_SOURCE.get(lm.platform, ExternalSource.LOCAL),
        # The platform meeting id (e.g. Zoom meeting number) is carried
        # over so the detail page can show/rebuild the join link.
        external_meeting_id=lm.meeting_number,
    )
    session.add(meeting)

    copied = 0
    for lp in lm.participants:
        session.add(
            Participant(
                meeting_id=meeting_id,
                name=lp.display_name,
                email=lp.email,
                role=(
                    ParticipantRole.ORGANIZER
                    if lp.display_name == lm.host_name
                    else ParticipantRole.ATTENDEE
                ),
                # Fetched platform ids/join links ride along so the
                # detail page shows them.
                participant_id=lp.participant_id,
                participant_link=lp.participant_link,
            )
        )
        copied += 1

    lm.meeting_id = meeting_id
    lm.status = LiveMeetingStatus.UPLOADED
    await session.commit()
    await session.refresh(meeting)

    if not settings.disable_autopipeline:
        start_pipeline_background(meeting.id)

    return LiveMeetingUploadResponse(
        meeting_id=meeting.id,
        meeting_title=meeting.title,
        participants=copied,
    )


# ---------------------------------------------------------------------------
# Speaker auto-mapping (called by the pipeline once the meeting is READY)
# ---------------------------------------------------------------------------


async def auto_map_speakers_to_participants(
    session: AsyncSession, meeting_id: str
) -> None:
    """Name the meeting's detected speakers (post-READY pipeline hook).

    Idempotent, and deliberately CONSERVATIVE about names: a detected
    speaker label (``SPEAKER_00``, ...) is only ever replaced by a REAL
    participant name. Meetings created from a live-meeting upload that
    copied a participant roster have their speakers matched to that
    roster (most talkative label → first participant, with the
    ORGANIZER getting the first slot) — real names, not guesses.

    Everything else (regular uploads, live uploads without a roster)
    keeps its ``SPEAKER_00``-style labels; no synthetic display names
    are invented, because naming a speaker without evidence would
    falsely identify them. The user can still assign real names on the
    Edit Speakers page afterwards — that flow stamps real names and
    overrides these mappings.
    """
    participants = (
        await session.execute(
            select(Participant).where(Participant.meeting_id == meeting_id)
        )
    ).scalars().all()
    if not participants:
        return
    await _map_to_participants(session, meeting_id, participants)


async def _map_to_participants(
    session: AsyncSession,
    meeting_id: str,
    participants: list[Participant],
) -> None:
    """Map the most talkative speaker labels to the participant roster.

    Only runs when the meeting has a real participant roster (a
    live-meeting upload). Speakers are ordered by segment count and
    assigned to the roster in order, with the ORGANIZER first. Writes
    ``SpeakerMapping`` rows and stamps the participant's name onto the
    matching segments.
    """
    label_rows = (
        await session.execute(
            select(
                TranscriptSegment.speaker_label,
                func.count(TranscriptSegment.id),
            )
            .where(TranscriptSegment.meeting_id == meeting_id)
            .group_by(TranscriptSegment.speaker_label)
        )
    ).all()
    if not label_rows:
        return

    mapped_rows = (
        await session.execute(
            select(SpeakerMapping.speaker_label).where(
                SpeakerMapping.meeting_id == meeting_id
            )
        )
    ).scalars().all()
    already_mapped = set(mapped_rows)

    ordered_participants = sorted(
        participants,
        key=lambda p: (p.role != ParticipantRole.ORGANIZER, p.id),
    )
    unmapped = [
        (label, count)
        for label, count in sorted(
            label_rows, key=lambda r: r[1], reverse=True
        )
        if label not in already_mapped
    ]

    for i, (label, _count) in enumerate(unmapped):
        participant = ordered_participants[i % len(ordered_participants)]
        session.add(
            SpeakerMapping(
                id=str(uuid.uuid4()),
                meeting_id=meeting_id,
                speaker_label=label,
                participant_id=participant.id,
            )
        )
        await session.execute(
            update(TranscriptSegment)
            .where(
                TranscriptSegment.meeting_id == meeting_id,
                TranscriptSegment.speaker_label == label,
            )
            .values(speaker_name=participant.name)
        )
    await session.commit()
