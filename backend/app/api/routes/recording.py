import logging
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
    status,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.models import Meeting, MeetingSource, MeetingStatus
from app.pipeline import start_pipeline_background
from app.schemas.recording import RecordingStartResponse, RecordingStopResponse
from app.services.storage import get_storage

logger = logging.getLogger("ama.routes.recording")

router = APIRouter(prefix="/api/meetings/recording", tags=["recording"])

ALLOWED_EXTENSIONS = {
    ".webm",
    ".wav",
    ".mp3",
    ".mp4",
    ".ogg",
    ".m4a",
    ".mov",
    ".aac",
    ".opus",
    ".flac",
}


def _ext_of(filename: str) -> str:
    return Path(filename).suffix.lower()


@router.post("/start", response_model=RecordingStartResponse, status_code=status.HTTP_201_CREATED)
async def start_recording(
    title: str = Form(...),
    session: AsyncSession = Depends(get_db),
) -> RecordingStartResponse:
    meeting_id = str(uuid.uuid4())
    now = datetime.utcnow()
    meeting = Meeting(
        id=meeting_id,
        title=title.strip(),
        status=MeetingStatus.UPLOADED,
        source=MeetingSource.RECORDING,
        original_filename=None,
        storage_path="",
        started_at=now,
    )
    session.add(meeting)
    await session.commit()
    await session.refresh(meeting)
    return RecordingStartResponse(meeting_id=meeting.id, started_at=now)


@router.post(
    "/{meeting_id}/stop",
    response_model=RecordingStopResponse,
)
async def stop_recording(
    meeting_id: str,
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_db),
) -> RecordingStopResponse:
    meeting = (
        await session.execute(select(Meeting).where(Meeting.id == meeting_id))
    ).scalar_one_or_none()
    if meeting is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "MEETING_NOT_FOUND",
                "message": f"Meeting {meeting_id} not found",
                "details": {},
            },
        )
    if meeting.source != MeetingSource.RECORDING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "NOT_A_RECORDING",
                "message": "Meeting was not started via recording",
                "details": {},
            },
        )
    if meeting.storage_path and meeting.ended_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ALREADY_STOPPED",
                "message": "Recording has already been stopped",
                "details": {},
            },
        )

    ext = _ext_of(file.filename or ".webm") or ".webm"
    if ext not in ALLOWED_EXTENSIONS:
        ext = ".webm"

    storage = get_storage()
    storage_key = f"{meeting.id}{ext}"
    relative_path = await storage.save_bytes(
        await file.read(), storage_key, subdir="recordings"
    )

    meeting.storage_path = relative_path
    meeting.original_filename = file.filename or f"recording{ext}"
    meeting.ended_at = datetime.utcnow()
    await session.commit()
    await session.refresh(meeting)

    if not get_settings().disable_autopipeline:
        start_pipeline_background(meeting.id)

    return RecordingStopResponse(
        meeting_id=meeting.id,
        status=meeting.status.value,
        ended_at=meeting.ended_at,
    )
