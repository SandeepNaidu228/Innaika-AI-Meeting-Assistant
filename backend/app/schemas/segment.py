
from pydantic import BaseModel, ConfigDict, Field


class SegmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    meeting_id: str
    speaker_label: str
    speaker_name: str | None = None
    start_time: float
    end_time: float
    text: str
    confidence: float | None = None


class SegmentUpdate(BaseModel):
    text: str | None = None
    speaker_label: str | None = None


class SpeakerMappingRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    meeting_id: str
    speaker_label: str
    participant_id: str | None = None


class SpeakerListEntry(BaseModel):
    speaker_label: str
    segment_count: int
    participant_id: str | None = None
    participant_name: str | None = None


class SpeakerListResponse(BaseModel):
    items: list[SpeakerListEntry]
    # Distinct speaker count for the meeting (unique diarization labels,
    # not transcript-row count).
    speaker_count: int = 0


class SpeakerMapRequest(BaseModel):
    participant_id: str | None = None


class SpeakerMapBulkRequest(BaseModel):
    mapping: dict[str, str | None] = Field(default_factory=dict)


class SpeakerMappingUpdate(BaseModel):
    speaker_label: str
    participant_id: str | None = None
