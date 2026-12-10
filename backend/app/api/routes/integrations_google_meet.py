"""FR-20: Google Meet integration HTTP surface.

Endpoints
---------
- GET  /api/integrations/google_meet/status
- GET  /api/integrations/google_meet/recordings
- POST /api/integrations/google_meet/recordings/{recording_id}/import
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.schemas.meeting import MeetingRead
from app.services.integrations import google_meet as google_service
from app.services.integrations.base import IntegrationNotConfigured

logger = logging.getLogger("ama.routes.integrations.google_meet")

router = APIRouter(
    prefix="/api/integrations/google_meet", tags=["integrations-google-meet"]
)


class GoogleMeetStatusResponse(BaseModel):
    platform: str = "GOOGLE_MEET"
    configured: bool
    missing: list[str] = []


class GoogleMeetRecording(BaseModel):
    id: str
    meeting_title: str
    start_time: str | None = None
    download_url: str | None = None
    mime_type: str | None = None


class GoogleMeetRecordingsResponse(BaseModel):
    available: bool
    reason: str | None = None
    recordings: list[GoogleMeetRecording] = []


class GoogleMeetImportRequest(BaseModel):
    meeting_title: str | None = None


def _not_configured(exc: IntegrationNotConfigured) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": google_service.NOT_CONFIGURED_CODE,
            "message": str(exc),
            "details": {
                "platform": exc.platform,
                "missing_env_vars": exc.missing,
            },
        },
    )


@router.get("/status", response_model=GoogleMeetStatusResponse)
async def google_meet_status() -> GoogleMeetStatusResponse:
    return GoogleMeetStatusResponse(
        platform="GOOGLE_MEET",
        configured=google_service.is_configured(),
        missing=(
            google_service._missing_env()
            if not google_service.is_configured()
            else []
        ),
    )


@router.get("/recordings", response_model=GoogleMeetRecordingsResponse)
async def list_google_meet_recordings(
    session: AsyncSession = Depends(get_db),
) -> GoogleMeetRecordingsResponse:
    try:
        items = await google_service.list_recordings()
    except IntegrationNotConfigured as exc:
        raise _not_configured(exc) from exc
    return GoogleMeetRecordingsResponse(
        available=True,
        recordings=[
            GoogleMeetRecording(
                id=item.get("id", ""),
                meeting_title=item.get("meeting_title", ""),
                start_time=item.get("start_time"),
                download_url=item.get("download_url"),
                mime_type=item.get("mime_type"),
            )
            for item in items
        ],
    )


@router.post(
    "/recordings/{recording_id}/import",
    response_model=MeetingRead,
    status_code=status.HTTP_201_CREATED,
)
async def import_google_meet_recording(
    recording_id: str,
    payload: GoogleMeetImportRequest | None = None,
    session: AsyncSession = Depends(get_db),
) -> MeetingRead:
    title = payload.meeting_title if payload else None
    try:
        meeting = await google_service.import_recording(
            recording_id, title, session=session
        )
    except IntegrationNotConfigured as exc:
        raise _not_configured(exc) from exc
    return MeetingRead.model_validate(meeting)
