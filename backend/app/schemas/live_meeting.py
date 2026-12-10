"""Pydantic schemas for Phase 8 live-meeting sessions."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.live_meeting import LiveMeetingStatus


class LiveParticipantRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    live_meeting_id: str
    display_name: str
    participant_id: str | None = None
    participant_link: str | None = None
    email: str | None = None


class LiveMeetingRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    platform: str
    meeting_number: str
    topic: str
    host_name: str
    started_at: datetime
    ended_at: datetime | None = None
    duration_seconds: float | None = None
    status: LiveMeetingStatus
    meeting_id: str | None = None
    participants: list[LiveParticipantRead] = []


class LiveMeetingListResponse(BaseModel):
    items: list[LiveMeetingRead]
    # Human-readable notes about degraded detection (e.g. a Zoom token
    # whose scopes only allow cloud recordings, so past meetings can't
    # be listed directly). Empty when detection ran at full fidelity.
    notes: list[str] = []


class LiveMeetingStartRequest(BaseModel):
    platform: str = Field(
        ..., description="Platform slug: zoom | teams | google_meet"
    )
    meeting_number: str | None = Field(
        default=None,
        description=(
            "Real platform meeting id or join link. No random ids are "
            "generated — required unless a live Zoom meeting is "
            "auto-detected (zoom only, when the integration is configured)."
        ),
    )
    topic: str | None = None
    host_name: str | None = None


class LiveParticipantCreate(BaseModel):
    display_name: str = Field(..., min_length=1)
    participant_id: str | None = None
    participant_link: str | None = None
    email: str | None = None


class LiveMeetingUploadResponse(BaseModel):
    meeting_id: str
    meeting_title: str
    participants: int
