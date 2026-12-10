import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.utcnow()


class MeetingStatus(str, enum.Enum):  # noqa: UP042
    UPLOADED = "UPLOADED"
    PROCESSING = "PROCESSING"
    READY = "READY"
    FAILED = "FAILED"
    EMAILED = "EMAILED"


class MeetingSource(str, enum.Enum):  # noqa: UP042
    UPLOAD = "UPLOAD"
    RECORDING = "RECORDING"


class ExternalSource(str, enum.Enum):  # noqa: UP042
    LOCAL = "LOCAL"
    ZOOM = "ZOOM"
    TEAMS = "TEAMS"
    GOOGLE_MEET = "GOOGLE_MEET"


class ParticipantRole(str, enum.Enum):  # noqa: UP042
    ATTENDEE = "ATTENDEE"
    ORGANIZER = "ORGANIZER"
    MANAGER = "MANAGER"
    PROJECT_LEAD = "PROJECT_LEAD"


class UserRole(str, enum.Enum):  # noqa: UP042
    MEMBER = "MEMBER"
    MANAGER = "MANAGER"
    ADMIN = "ADMIN"


class NotificationChannel(str, enum.Enum):  # noqa: UP042
    EMAIL = "EMAIL"


class NotificationKind(str, enum.Enum):  # noqa: UP042
    SUMMARY = "SUMMARY"
    ACTION_ITEM_ASSIGNED = "ACTION_ITEM_ASSIGNED"
    JIRA_CREATED = "JIRA_CREATED"


class NotificationStatus(str, enum.Enum):  # noqa: UP042
    QUEUED = "QUEUED"
    SENT = "SENT"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class DueDateSource(str, enum.Enum):  # noqa: UP042
    LLM = "LLM"
    NL_PARSER = "NL_PARSER"
    MANUAL = "MANUAL"


class ActionItemStatus(str, enum.Enum):  # noqa: UP042
    OPEN = "OPEN"
    DONE = "DONE"
    CANCELLED = "CANCELLED"


class JobType(str, enum.Enum):  # noqa: UP042
    TRANSCRIBE = "TRANSCRIBE"
    DIARIZE = "DIARIZE"
    EMAIL = "EMAIL"
    SUMMARIZE = "SUMMARIZE"
    EXTRACT_ACTIONS = "EXTRACT_ACTIONS"
    JIRA = "JIRA"
    EMBED = "EMBED"
    ZOOM_POLL = "ZOOM_POLL"
    TEAMS_POLL = "TEAMS_POLL"
    MEET_POLL = "MEET_POLL"
    NOTIFY = "NOTIFY"


class JobStatus(str, enum.Enum):  # noqa: UP042
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class Meeting(Base):
    __tablename__ = "meetings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_now, onupdate=_now, nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[MeetingStatus] = mapped_column(
        Enum(MeetingStatus, name="meeting_status"),
        default=MeetingStatus.UPLOADED,
        nullable=False,
    )
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[MeetingSource] = mapped_column(
        Enum(MeetingSource, name="meeting_source"), nullable=False
    )
    original_filename: Mapped[str | None] = mapped_column(String(512), nullable=True)
    storage_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Human-readable pipeline stage set by the pipeline as it advances
    # (e.g. "TRANSCRIBING", "DIARIZING", "GENERATING_SUMMARY"). Used by
    # the frontend to render a live processing status without extra job
    # rows. Cleared when the meeting reaches READY/FAILED.
    processing_stage: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_source: Mapped[ExternalSource | None] = mapped_column(
        Enum(ExternalSource, name="external_source"), nullable=True
    )
    external_recording_id: Mapped[str | None] = mapped_column(
        String(256), nullable=True
    )
    # Platform meeting id for live-meeting uploads (e.g. the Zoom
    # meeting number, Teams meeting id or Meet code). Set when a
    # recorded video is uploaded from a live meeting so the detail page
    # can show/rebuild the join link.
    external_meeting_id: Mapped[str | None] = mapped_column(
        String(256), nullable=True
    )

    participants: Mapped[list["Participant"]] = relationship(
        back_populates="meeting", cascade="all, delete-orphan"
    )
    segments: Mapped[list["TranscriptSegment"]] = relationship(
        back_populates="meeting", cascade="all, delete-orphan"
    )
    speaker_mappings: Mapped[list["SpeakerMapping"]] = relationship(
        back_populates="meeting", cascade="all, delete-orphan"
    )
    job_runs: Mapped[list["JobRun"]] = relationship(
        back_populates="meeting", cascade="all, delete-orphan"
    )
    notifications: Mapped[list["Notification"]] = relationship(
        back_populates="meeting"
    )


class Participant(Base):
    __tablename__ = "participants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    meeting_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    role: Mapped[ParticipantRole] = mapped_column(
        Enum(ParticipantRole, name="participant_role"),
        default=ParticipantRole.ATTENDEE,
        nullable=False,
    )
    # Copied from the live participant on a live-meeting upload so the
    # detail page can show the platform participant id and join link.
    participant_id: Mapped[str | None] = mapped_column(
        String(256), nullable=True
    )
    participant_link: Mapped[str | None] = mapped_column(
        String(1024), nullable=True
    )

    meeting: Mapped["Meeting"] = relationship(back_populates="participants")


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role"),
        default=UserRole.MEMBER,
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)

    notifications: Mapped[list["Notification"]] = relationship(
        back_populates="user"
    )


class TranscriptSegment(Base):
    __tablename__ = "transcript_segments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    meeting_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False
    )
    speaker_label: Mapped[str] = mapped_column(String(64), nullable=False, default="SPEAKER_00")
    speaker_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    start_time: Mapped[float] = mapped_column(Float, nullable=False)
    end_time: Mapped[float] = mapped_column(Float, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)

    meeting: Mapped["Meeting"] = relationship(back_populates="segments")


class SpeakerMapping(Base):
    __tablename__ = "speaker_mappings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    meeting_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False
    )
    speaker_label: Mapped[str] = mapped_column(String(64), nullable=False)
    participant_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("participants.id", ondelete="SET NULL"), nullable=True
    )

    meeting: Mapped["Meeting"] = relationship(back_populates="speaker_mappings")


class JobRun(Base):
    __tablename__ = "job_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    meeting_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False
    )
    job_type: Mapped[JobType] = mapped_column(
        Enum(JobType, name="job_type"), nullable=False
    )
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, name="job_status"),
        default=JobStatus.PENDING,
        nullable=False,
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    meeting: Mapped["Meeting"] = relationship(back_populates="job_runs")


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    meeting_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("meetings.id", ondelete="SET NULL"), nullable=True
    )
    user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    recipient_email: Mapped[str] = mapped_column(String(320), nullable=False)
    channel: Mapped[NotificationChannel] = mapped_column(
        Enum(NotificationChannel, name="notification_channel"),
        default=NotificationChannel.EMAIL,
        nullable=False,
    )
    kind: Mapped[NotificationKind] = mapped_column(
        Enum(NotificationKind, name="notification_kind"), nullable=False
    )
    subject: Mapped[str] = mapped_column(String(512), nullable=False)
    status: Mapped[NotificationStatus] = mapped_column(
        Enum(NotificationStatus, name="notification_status"),
        default=NotificationStatus.QUEUED,
        nullable=False,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    meeting: Mapped["Meeting | None"] = relationship(back_populates="notifications")
    user: Mapped["User | None"] = relationship(back_populates="notifications")


class Summary(Base):
    __tablename__ = "summaries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    meeting_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False
    )
    executive_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The list-shaped fields are stored as JSON-encoded text in SQLite and as
    # ``JSONB`` on Postgres (see the Phase 4 migration). The Pydantic schema
    # (``backend.app.schemas.summary.SummaryRead``) decodes them on read.
    key_points: Mapped[str | None] = mapped_column(Text, nullable=True)
    decisions: Mapped[str | None] = mapped_column(Text, nullable=True)
    risks: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_steps: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Phase 4 additions: provenance + fallback flag.
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    needs_manual_review: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class ActionItem(Base):
    __tablename__ = "action_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    meeting_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False
    )
    task: Mapped[str] = mapped_column(Text, nullable=False)
    # Foreign key into ``users`` is added in migration 0005 with a true
    # FK constraint; for backward compatibility with the existing schema
    # we keep the column as a free-form string column.
    owner_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # Phase 5 additions (per spec §3.1):
    owner_name_raw: Mapped[str | None] = mapped_column(String(256), nullable=True)
    due_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    due_date_source: Mapped[DueDateSource | None] = mapped_column(
        Enum(DueDateSource, name="due_date_source"), nullable=True
    )
    status: Mapped[ActionItemStatus] = mapped_column(
        Enum(ActionItemStatus, name="action_item_status"),
        default=ActionItemStatus.OPEN,
        nullable=False,
    )
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    source_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_now, onupdate=_now, nullable=False
    )

    # Relationship loader for owner fuzzy matching (Phase 5).
    owner: Mapped["User | None"] = relationship("User", foreign_keys=[owner_id])


class JiraLink(Base):
    __tablename__ = "jira_links"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    # ``action_item_id`` is a 1:1 mapping (one JiraLink per action
    # item); the unique constraint enforces that. The FK is to
    # ``action_items.id``; if the action item is deleted, the link is
    # also deleted (CASCADE).
    action_item_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("action_items.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    meeting_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False
    )
    jira_key: Mapped[str] = mapped_column(String(64), nullable=False)
    jira_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_now, nullable=False
    )
    # Populated on a failed push. When this is non-null, ``jira_key``
    # and ``jira_url`` are empty strings.
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class EmbeddingSourceType(str, enum.Enum):  # noqa: UP042
    TRANSCRIPT = "TRANSCRIPT"
    SUMMARY = "SUMMARY"
    DECISION = "DECISION"
    ACTION_ITEM = "ACTION_ITEM"


class EmbeddingChunk(Base):
    __tablename__ = "embedding_chunks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    meeting_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # The ChromaDB id (chunk.id is used as the vector id by the FR-21
    # contract). Indexed for fast lookup during re-embed (the
    # transcript-edit handler deletes the old rows by meeting_id and
    # re-creates them).
    vector_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    # Spec FR-21: source_type is one of TRANSCRIPT | SUMMARY |
    # DECISION | ACTION_ITEM. The column is the discriminator used by
    # the chat prompt to prefix chunks with their provenance.
    source_type: Mapped[EmbeddingSourceType] = mapped_column(
        Enum(EmbeddingSourceType, name="embedding_source_type"),
        nullable=False,
    )
    speaker_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    start_time: Mapped[float | None] = mapped_column(Float, nullable=True)
    end_time: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)


# Phase 8: simulated live-meeting sessions (Dashboard platform buttons).
from app.models.live_meeting import (  # noqa: E402
    LiveMeeting,
    LiveMeetingStatus,
    LiveParticipant,
)


def register_all() -> None:
    pass
