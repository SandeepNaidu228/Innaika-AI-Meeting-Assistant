from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.models import NotificationChannel, NotificationKind, NotificationStatus


class NotificationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    meeting_id: str | None
    user_id: str | None
    recipient_email: str
    channel: NotificationChannel
    kind: NotificationKind
    subject: str
    status: NotificationStatus
    error_message: str | None = None
    created_at: datetime
    sent_at: datetime | None = None


class NotificationListResponse(BaseModel):
    items: list[NotificationRead]
    total: int
    limit: int
    offset: int
