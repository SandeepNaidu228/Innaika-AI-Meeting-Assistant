
from pydantic import BaseModel, ConfigDict, Field

from app.models import ParticipantRole


class ParticipantCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=256)
    email: str | None = Field(default=None, max_length=320)
    role: ParticipantRole = ParticipantRole.ATTENDEE
    participant_id: str | None = Field(default=None, max_length=256)
    participant_link: str | None = Field(default=None, max_length=1024)


class ParticipantRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    meeting_id: str
    name: str
    email: str | None = None
    role: ParticipantRole
    # Platform id + join link, carried over from a live-meeting upload
    # (or set manually on create).
    participant_id: str | None = None
    participant_link: str | None = None
