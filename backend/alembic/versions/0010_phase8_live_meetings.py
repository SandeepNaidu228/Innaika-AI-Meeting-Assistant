"""Phase 8: live meeting sessions + live participants

Revision ID: 0010_phase8_live_meetings
Revises: 0009_processing_stage
Create Date: 2026-08-10 00:00:00.000000

The Dashboard platform buttons (Zoom / Teams / Google Meet) simulate
starting a meeting locally. ``live_meetings`` stores the meeting number,
topic, host, start/end times and duration; ``live_participants`` stores
each participant's display name, participant id, live participant link
and email. When the recorded video is uploaded, the live meeting is
converted into a regular ``meetings`` row and the participants are
copied into ``participants``.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0010_phase8_live_meetings"
down_revision: Union[str, None] = "0009_processing_stage"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "live_meetings",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("meeting_number", sa.String(length=32), nullable=False),
        sa.Column("topic", sa.String(length=512), nullable=False),
        sa.Column("host_name", sa.String(length=256), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "ACTIVE", "ENDED", "UPLOADED", name="live_meeting_status"
            ),
            nullable=False,
            server_default="ACTIVE",
        ),
        sa.Column(
            "meeting_id",
            sa.String(length=36),
            sa.ForeignKey("meetings.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("meeting_number"),
    )
    op.create_index(
        "ix_live_meetings_status", "live_meetings", ["status"]
    )
    op.create_index(
        "ix_live_meetings_created_at", "live_meetings", ["created_at"]
    )

    op.create_table(
        "live_participants",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("live_meeting_id", sa.String(length=36), nullable=False),
        sa.Column("display_name", sa.String(length=256), nullable=False),
        sa.Column("participant_id", sa.String(length=256), nullable=True),
        sa.Column("participant_link", sa.String(length=1024), nullable=True),
        sa.Column("email", sa.String(length=320), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["live_meeting_id"],
            ["live_meetings.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_live_participants_live_meeting_id",
        "live_participants",
        ["live_meeting_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_live_participants_live_meeting_id", table_name="live_participants"
    )
    op.drop_table("live_participants")
    op.drop_index("ix_live_meetings_created_at", table_name="live_meetings")
    op.drop_index("ix_live_meetings_status", table_name="live_meetings")
    op.drop_table("live_meetings")
    op.execute("DROP TYPE IF EXISTS live_meeting_status")
