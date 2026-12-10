"""FR-19: Microsoft Teams integration HTTP surface.

Endpoints
---------
- GET  /api/integrations/teams/status
- GET  /api/integrations/teams/recordings
- POST /api/integrations/teams/recordings/{recording_id}/import
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.schemas.meeting import MeetingRead
from app.services.integrations import teams as teams_service
from app.services.integrations.base import IntegrationNotConfigured

logger = logging.getLogger("ama.routes.integrations.teams")

router = APIRouter(prefix="/api/integrations/teams", tags=["integrations-teams"])


class TeamsStatusResponse(BaseModel):
    platform: str = "TEAMS"
    configured: bool
    missing: list[str] = []


class TeamsRecording(BaseModel):
    id: str
    meeting_title: str
    start_time: str | None = None
    end_time: str | None = None


class TeamsRecordingsResponse(BaseModel):
    available: bool
    reason: str | None = None
    recordings: list[TeamsRecording] = []


class TeamsImportRequest(BaseModel):
    meeting_title: str | None = None


def _not_configured(exc: IntegrationNotConfigured) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": teams_service.NOT_CONFIGURED_CODE,
            "message": str(exc),
            "details": {
                "platform": exc.platform,
                "missing_env_vars": exc.missing,
            },
        },
    )


@router.get("/status", response_model=TeamsStatusResponse)
async def teams_status() -> TeamsStatusResponse:
    return TeamsStatusResponse(
        platform="TEAMS",
        configured=teams_service.is_configured(),
        missing=teams_service._missing_env() if not teams_service.is_configured() else [],
    )


@router.get("/recordings", response_model=TeamsRecordingsResponse)
async def list_teams_recordings(
    session: AsyncSession = Depends(get_db),
) -> TeamsRecordingsResponse:
    try:
        items = await teams_service.list_recordings()
    except IntegrationNotConfigured as exc:
        raise _not_configured(exc) from exc
    return TeamsRecordingsResponse(
        available=True,
        recordings=[
            TeamsRecording(
                id=item.get("id", ""),
                meeting_title=item.get("meeting_title", ""),
                start_time=item.get("start_time"),
                end_time=item.get("end_time"),
            )
            for item in items
        ],
    )


@router.post(
    "/recordings/{recording_id}/import",
    response_model=MeetingRead,
    status_code=status.HTTP_201_CREATED,
)
async def import_teams_recording(
    recording_id: str,
    payload: TeamsImportRequest | None = None,
    session: AsyncSession = Depends(get_db),
) -> MeetingRead:
    title = payload.meeting_title if payload else None
    try:
        meeting = await teams_service.import_recording(
            recording_id, title, session=session
        )
    except IntegrationNotConfigured as exc:
        raise _not_configured(exc) from exc
    return MeetingRead.model_validate(meeting)
