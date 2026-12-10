"""Phase 8: real platform live-meeting session HTTP surface.

Endpoints
---------
- ``POST   /api/live-meetings/start`` — start tracking a real platform
  meeting (id/join link required; auto-detects the live Zoom meeting
  when zoom is configured and no id is given).
- ``GET    /api/live-meetings`` — recent live meetings (for the dashboard).
- ``GET    /api/live-meetings/{id}`` — meeting details + participants.
- ``POST   /api/live-meetings/{id}/participants`` — add a participant.
- ``DELETE /api/live-meetings/{id}/participants/{pid}`` — remove a participant.
- ``POST   /api/live-meetings/{id}/end`` — record end time + duration and
  collect/update the real platform details + participants.
- ``POST   /api/live-meetings/{id}/upload`` — attach the recorded video,
  creating the real Meeting and starting the processing pipeline.
- ``DELETE /api/live-meetings/{id}`` — discard an un-uploaded meeting.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, File, Form, UploadFile, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.schemas.live_meeting import (
    LiveMeetingListResponse,
    LiveMeetingRead,
    LiveMeetingStartRequest,
    LiveMeetingUploadResponse,
    LiveParticipantCreate,
    LiveParticipantRead,
)
from app.services import live_meetings as service

logger = logging.getLogger("ama.routes.live_meetings")

router = APIRouter(prefix="/api/live-meetings", tags=["live-meetings"])


@router.post(
    "/start",
    response_model=LiveMeetingRead,
    status_code=status.HTTP_201_CREATED,
)
async def start_live_meeting(
    payload: LiveMeetingStartRequest,
    session: AsyncSession = Depends(get_db),
) -> LiveMeetingRead:
    return await service.start_live_meeting(
        session,
        platform=payload.platform,
        meeting_number=payload.meeting_number,
        topic=payload.topic,
        host_name=payload.host_name,
    )


@router.get("", response_model=LiveMeetingListResponse)
async def list_live_meetings(
    session: AsyncSession = Depends(get_db),
) -> LiveMeetingListResponse:
    items = await service.list_live_meetings(session)
    return LiveMeetingListResponse(items=items)


@router.post(
    "/detect",
    response_model=LiveMeetingListResponse,
)
async def detect_ended_meetings(
    payload: DetectMeetingsRequest | None = None,
    session: AsyncSession = Depends(get_db),
) -> LiveMeetingListResponse:
    """Manually trigger the ended-meeting detection poll for every
    configured platform (or a single platform via ``platform``).

    Returns the newly detected meetings (empty when nothing is
    configured or nothing new ended). Platform API failures surface as
    a 502 ``{PLATFORM}_DETECT_FAILED``. The scheduler also runs this on
    each platform's poll cadence (silently).
    """
    notes: list[str] = []
    items = await service.detect_ended_meetings(
        session,
        platform=payload.platform if payload else None,
        raise_on_error=True,
        notes=notes,
    )
    return LiveMeetingListResponse(items=items, notes=notes)


@router.get("/{live_id}", response_model=LiveMeetingRead)
async def get_live_meeting(
    live_id: str,
    session: AsyncSession = Depends(get_db),
) -> LiveMeetingRead:
    return await service.get_live_meeting(session, live_id)


@router.post(
    "/{live_id}/participants",
    response_model=LiveParticipantRead,
    status_code=status.HTTP_201_CREATED,
)
async def add_participant(
    live_id: str,
    payload: LiveParticipantCreate,
    session: AsyncSession = Depends(get_db),
) -> LiveParticipantRead:
    return await service.add_participant(session, live_id, payload)


@router.delete("/{live_id}/participants/{participant_id}")
async def remove_participant(
    live_id: str,
    participant_id: str,
    session: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    await service.remove_participant(session, live_id, participant_id)
    return {"status": "removed", "id": participant_id}


class FetchParticipantsRequest(BaseModel):
    """Optional new meeting id to use before fetching (e.g. the real Zoom id)."""

    meeting_number: str | None = None


class DetectMeetingsRequest(BaseModel):
    """Optional platform filter; when omitted every configured platform is checked."""

    platform: str | None = None


@router.post(
    "/{live_id}/fetch-participants",
    response_model=LiveMeetingRead,
)
async def fetch_participants(
    live_id: str,
    payload: FetchParticipantsRequest | None = None,
    session: AsyncSession = Depends(get_db),
) -> LiveMeetingRead:
    return await service.fetch_participants_from_platform(
        session,
        live_id,
        meeting_number=payload.meeting_number if payload else None,
    )


@router.post("/{live_id}/end", response_model=LiveMeetingRead)
async def end_live_meeting(
    live_id: str,
    session: AsyncSession = Depends(get_db),
) -> LiveMeetingRead:
    return await service.end_live_meeting(session, live_id)


@router.post(
    "/{live_id}/upload",
    response_model=LiveMeetingUploadResponse,
)
async def upload_live_recording(
    live_id: str,
    file: UploadFile = File(...),
    title: str | None = Form(default=None),
    session: AsyncSession = Depends(get_db),
) -> LiveMeetingUploadResponse:
    return await service.upload_recording(session, live_id, file, title=title)


@router.delete("/{live_id}")
async def discard_live_meeting(
    live_id: str,
    session: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    await service.discard_live_meeting(session, live_id)
    return {"status": "discarded", "id": live_id}
