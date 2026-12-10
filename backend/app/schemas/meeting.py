from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models import ExternalSource, MeetingSource, MeetingStatus


class MeetingCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=512)


class MeetingRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    ended_at: datetime | None = None
    status: MeetingStatus
    duration_seconds: float | None = None
    source: MeetingSource
    original_filename: str | None = None
    storage_path: str
    language: str | None = None
    # Live pipeline stage set by the pipeline while the meeting is
    # PROCESSING (e.g. "TRANSCRIBING", "DIARIZING", "GENERATING_SUMMARY").
    # The frontend maps it to a human-readable label. Null when the
    # meeting is not currently processing.
    processing_stage: str | None = None
    error_message: str | None = None
    external_source: ExternalSource | None = None
    external_recording_id: str | None = None
    # Platform meeting id carried over from a live-meeting upload (e.g.
    # the Zoom meeting number, Teams meeting id or Meet code).
    external_meeting_id: str | None = None


class MeetingListResponse(BaseModel):
    items: list[MeetingRead]
    total: int
    limit: int
    offset: int
