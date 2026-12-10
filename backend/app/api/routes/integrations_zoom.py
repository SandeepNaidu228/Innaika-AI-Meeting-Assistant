"""FR-18: Zoom integration HTTP surface.

Endpoints
---------
- GET  /api/integrations/zoom/status
- GET  /api/integrations/zoom/recordings
- POST /api/integrations/zoom/recordings/{recording_id}/import
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.schemas.meeting import MeetingRead
from app.services.integrations import zoom as zoom_service
from app.services.integrations.base import IntegrationNotConfigured

logger = logging.getLogger("ama.routes.integrations.zoom")

router = APIRouter(prefix="/api/integrations/zoom", tags=["integrations-zoom"])


class ZoomStatusResponse(BaseModel):
    platform: str = "ZOOM"
    configured: bool
    missing: list[str] = []


class ZoomRecording(BaseModel):
    id: str
    meeting_title: str
    start_time: str | None = None
    download_url: str | None = None
    file_type: str | None = None


class ZoomRecordingsResponse(BaseModel):
    available: bool
    reason: str | None = None
    recordings: list[ZoomRecording] = []


class ZoomImportRequest(BaseModel):
    meeting_title: str | None = None


def _not_configured(exc: IntegrationNotConfigured) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": zoom_service.NOT_CONFIGURED_CODE,
            "message": str(exc),
            "details": {
                "platform": exc.platform,
                "missing_env_vars": exc.missing,
            },
        },
    )


@router.get("/status", response_model=ZoomStatusResponse)
async def zoom_status() -> ZoomStatusResponse:
    """Lightweight probe — never raises. Returns configured + which env vars are missing."""
    return ZoomStatusResponse(
        platform="ZOOM",
        configured=zoom_service.is_configured(),
        missing=zoom_service._missing_env() if not zoom_service.is_configured() else [],
    )


@router.get("/recordings", response_model=ZoomRecordingsResponse)
async def list_zoom_recordings(
    session: AsyncSession = Depends(get_db),
) -> ZoomRecordingsResponse:
    try:
        items = await zoom_service.list_recordings()
    except IntegrationNotConfigured as exc:
        raise _not_configured(exc) from exc
    return ZoomRecordingsResponse(
        available=True,
        recordings=[
            ZoomRecording(
                id=item.get("id", ""),
                meeting_title=item.get("meeting_title", ""),
                start_time=item.get("start_time"),
                download_url=item.get("download_url"),
                file_type=item.get("file_type"),
            )
            for item in items
        ],
    )


@router.post(
    "/recordings/{recording_id}/import",
    response_model=MeetingRead,
    status_code=status.HTTP_201_CREATED,
)
async def import_zoom_recording(
    recording_id: str,
    payload: ZoomImportRequest | None = None,
    session: AsyncSession = Depends(get_db),
) -> MeetingRead:
    title = payload.meeting_title if payload else None
    try:
        meeting = await zoom_service.import_recording(
            recording_id, title, session=session
        )
    except IntegrationNotConfigured as exc:
        raise _not_configured(exc) from exc
    return MeetingRead.model_validate(meeting)
