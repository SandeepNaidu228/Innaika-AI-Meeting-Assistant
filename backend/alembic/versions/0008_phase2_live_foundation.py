"""Phase 2 (V2): live meeting foundation — 6 new tables + 4 extended tables

Revision ID: 0008_phase2_live_foundation
Revises: 0007_phase7_embedding_chunks
Create Date: 2026-08-05 00:00:00.000000

This migration creates the six new tables introduced by the V2 live-meeting
expansion and adds nullable columns to four existing tables.

New tables:
  - meeting_sessions (defined in Phase 1, wired up here)
  - bot_runs (defined in Phase 1, wired up here)
  - live_transcript_events
  - participant_events
  - notification_logs
  - integration_accounts

Extended tables (all new columns are nullable or have a server default so
existing batch rows are unaffected):
  - meetings: source_platform, join_url, live_status, bot_status
  - transcript_segments: source_type (default "BATCH")
  - summaries: generated_mode (default "BATCH")
  - action_items: owner_email, assignment_confidence

We use ``batch_alter_table`` for SQLite + Postgres portability on the
column additions, and ``op.create_table`` for the new tables (matching
the 0002 migration pattern). Enum types are created explicitly on
Postgres and inline on SQLite.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008_phase2_live_foundation"
down_revision: Union[str, None] = "0007_phase7_embedding_chunks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    # --- Create enum types on Postgres ---
    if is_postgres:
        op.execute(
            "CREATE TYPE live_session_status AS ENUM "
            "('SCHEDULED', 'ACTIVE', 'PAUSED', 'ENDED', 'FAILED')"
        )
        op.execute(
            "CREATE TYPE bot_run_status AS ENUM "
            "('SCHEDULED', 'JOINING', 'ACTIVE', 'LEAVING', 'ENDED', 'FAILED')"
        )
        op.execute(
            "CREATE TYPE participant_event_type AS ENUM ('JOINED', 'LEFT')"
        )
        op.execute(
            "CREATE TYPE notification_log_channel AS ENUM ('EMAIL', 'PUSH')"
        )
        op.execute(
            "CREATE TYPE notification_log_status AS ENUM "
            "('QUEUED', 'SENT', 'FAILED')"
        )

    # --- meeting_sessions table ---
    op.create_table(
        "meeting_sessions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "meeting_id",
            sa.String(length=36),
            sa.ForeignKey("meetings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "SCHEDULED", "ACTIVE", "PAUSED", "ENDED", "FAILED",
                name="live_session_status",
            ),
            nullable=False,
            server_default="SCHEDULED",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
    )
    op.create_index(
        "ix_meeting_sessions_meeting_id", "meeting_sessions", ["meeting_id"]
    )

    # --- bot_runs table ---
    op.create_table(
        "bot_runs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "meeting_session_id",
            sa.String(length=36),
            sa.ForeignKey("meeting_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("platform", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "SCHEDULED", "JOINING", "ACTIVE", "LEAVING", "ENDED", "FAILED",
                name="bot_run_status",
            ),
            nullable=False,
            server_default="SCHEDULED",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
    )
    op.create_index(
        "ix_bot_runs_meeting_session_id", "bot_runs", ["meeting_session_id"]
    )

    # --- live_transcript_events table ---
    op.create_table(
        "live_transcript_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "meeting_session_id",
            sa.String(length=36),
            sa.ForeignKey("meeting_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("speaker_label", sa.String(length=64), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("is_final", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("start_time", sa.Float(), nullable=True),
        sa.Column("end_time", sa.Float(), nullable=True),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
    )
    op.create_index(
        "ix_live_transcript_events_meeting_session_id",
        "live_transcript_events",
        ["meeting_session_id"],
    )
    # Composite index for ordered transcript retrieval per session.
    op.create_index(
        "ix_live_transcript_events_session_sequence",
        "live_transcript_events",
        ["meeting_session_id", "sequence"],
    )

    # --- participant_events table ---
    op.create_table(
        "participant_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "meeting_session_id",
            sa.String(length=36),
            sa.ForeignKey("meeting_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "event_type",
            sa.Enum("JOINED", "LEFT", name="participant_event_type"),
            nullable=False,
        ),
        sa.Column("display_name", sa.String(length=256), nullable=False),
        sa.Column(
            "resolved_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("resolution_confidence", sa.Float(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
    )
    op.create_index(
        "ix_participant_events_meeting_session_id",
        "participant_events",
        ["meeting_session_id"],
    )

    # --- notification_logs table ---
    op.create_table(
        "notification_logs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "channel",
            sa.Enum("EMAIL", "PUSH", name="notification_log_channel"),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(length=128), nullable=False),
        sa.Column("recipient", sa.String(length=320), nullable=False),
        sa.Column(
            "status",
            sa.Enum("QUEUED", "SENT", "FAILED", name="notification_log_status"),
            nullable=False,
            server_default="QUEUED",
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
    )

    # --- integration_accounts table ---
    op.create_table(
        "integration_accounts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("platform", sa.String(length=64), nullable=False),
        sa.Column("external_account_id", sa.String(length=256), nullable=False),
        sa.Column("access_token_encrypted", sa.String(length=1024), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
    )
    op.create_index(
        "ix_integration_accounts_user_id",
        "integration_accounts",
        ["user_id"],
    )

    # --- Extend existing tables (additive, nullable / server default) ---
    with op.batch_alter_table("meetings") as batch_op:
        batch_op.add_column(
            sa.Column("source_platform", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(
            sa.Column("join_url", sa.String(length=1024), nullable=True)
        )
        batch_op.add_column(
            sa.Column("live_status", sa.String(length=32), nullable=True)
        )
        batch_op.add_column(
            sa.Column("bot_status", sa.String(length=32), nullable=True)
        )

    with op.batch_alter_table("transcript_segments") as batch_op:
        batch_op.add_column(
            sa.Column(
                "source_type",
                sa.String(length=16),
                nullable=False,
                server_default="BATCH",
            )
        )

    with op.batch_alter_table("summaries") as batch_op:
        batch_op.add_column(
            sa.Column(
                "generated_mode",
                sa.String(length=16),
                nullable=False,
                server_default="BATCH",
            )
        )

    with op.batch_alter_table("action_items") as batch_op:
        batch_op.add_column(
            sa.Column("owner_email", sa.String(length=320), nullable=True)
        )
        batch_op.add_column(
            sa.Column("assignment_confidence", sa.Float(), nullable=True)
        )


def downgrade() -> None:
    # --- Drop extended columns ---
    with op.batch_alter_table("action_items") as batch_op:
        batch_op.drop_column("assignment_confidence")
        batch_op.drop_column("owner_email")

    with op.batch_alter_table("summaries") as batch_op:
        batch_op.drop_column("generated_mode")

    with op.batch_alter_table("transcript_segments") as batch_op:
        batch_op.drop_column("source_type")

    with op.batch_alter_table("meetings") as batch_op:
        batch_op.drop_column("bot_status")
        batch_op.drop_column("live_status")
        batch_op.drop_column("join_url")
        batch_op.drop_column("source_platform")

    # --- Drop new tables ---
    op.drop_index(
        "ix_integration_accounts_user_id", table_name="integration_accounts"
    )
    op.drop_table("integration_accounts")

    op.drop_table("notification_logs")

    op.drop_index(
        "ix_participant_events_meeting_session_id",
        table_name="participant_events",
    )
    op.drop_table("participant_events")

    op.drop_index(
        "ix_live_transcript_events_session_sequence",
        table_name="live_transcript_events",
    )
    op.drop_index(
        "ix_live_transcript_events_meeting_session_id",
        table_name="live_transcript_events",
    )
    op.drop_table("live_transcript_events")

    op.drop_index("ix_bot_runs_meeting_session_id", table_name="bot_runs")
    op.drop_table("bot_runs")

    op.drop_index("ix_meeting_sessions_meeting_id", table_name="meeting_sessions")
    op.drop_table("meeting_sessions")

    # --- Drop enum types on Postgres ---
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TYPE IF EXISTS notification_log_status")
        op.execute("DROP TYPE IF EXISTS notification_log_channel")
        op.execute("DROP TYPE IF EXISTS participant_event_type")
        op.execute("DROP TYPE IF EXISTS bot_run_status")
        op.execute("DROP TYPE IF EXISTS live_session_status")