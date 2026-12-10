"""Phase 8: simulated live-meeting session models.

When the user clicks a platform button (Zoom / Teams / Google Meet) on
the Dashboard, the app simulates starting a meeting locally: a
``LiveMeeting`` row captures the meeting number, topic, host, start/end
times and duration, and ``LiveParticipant`` rows capture each
participant's display name, participant id, live participant link and
email. Once the user uploads the recorded video, the service turns the
``LiveMeeting`` into a real ``Meeting`` (copying the metadata + creating
``Participant`` rows) and runs the normal processing pipeline.
"""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    Enum,
    Float,
    ForeignKey,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.utcnow()


class LiveMeetingStatus(str, enum.Enum):  # noqa: UP042
    ACTIVE = "ACTIVE"
    ENDED = "ENDED"
    UPLOADED = "UPLOADED"


class LiveMeeting(Base):
    __tablename__ = "live_meetings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    # Platform slug used by the UI: ``zoom`` | ``teams`` | ``google_meet``.
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    # Human-readable meeting id shown to the user, e.g. "829 9403 1257".
    # Wide enough to hold a pasted full join URL (Teams links are
    # passed through to Microsoft Graph as-is).
    meeting_number: Mapped[str] = mapped_column(
        String(512), nullable=False, unique=True
    )
    # Topic / title of the meeting.
    topic: Mapped[str] = mapped_column(String(512), nullable=False)
    host_name: Mapped[str] = mapped_column(String(256), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime, default=_now, nullable=False
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[LiveMeetingStatus] = mapped_column(
        Enum(LiveMeetingStatus, name="live_meeting_status"),
        default=LiveMeetingStatus.ACTIVE,
        nullable=False,
    )
    # The real Meeting created when the recorded video is uploaded.
    meeting_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("meetings.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_now, onupdate=_now, nullable=False
    )

    participants: Mapped[list["LiveParticipant"]] = relationship(
        back_populates="live_meeting", cascade="all, delete-orphan"
    )


class LiveParticipant(Base):
    __tablename__ = "live_participants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    live_meeting_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("live_meetings.id", ondelete="CASCADE"),
        nullable=False,
    )
    display_name: Mapped[str] = mapped_column(String(256), nullable=False)
    # External participant id (e.g. a Zoom participant id) when known.
    participant_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # Link to the live participant / meeting page when known.
    participant_link: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_now, nullable=False
    )

    live_meeting: Mapped["LiveMeeting"] = relationship(
        back_populates="participants"
    )
