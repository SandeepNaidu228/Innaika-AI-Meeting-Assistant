from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.models import JobStatus, JobType


class JobRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    meeting_id: str
    job_type: JobType
    status: JobStatus
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error_message: str | None = None
