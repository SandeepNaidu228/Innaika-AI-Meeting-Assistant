from datetime import datetime

from pydantic import BaseModel, Field


class RecordingStartRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=512)


class RecordingStartResponse(BaseModel):
    meeting_id: str
    started_at: datetime


class RecordingStopResponse(BaseModel):
    meeting_id: str
    status: str
    ended_at: datetime
