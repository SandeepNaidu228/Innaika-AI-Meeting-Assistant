"""Phase 2: add users and notifications tables, extend job_type enum

Revision ID: 0002_phase2_users_notifications
Revises: 0001_initial
Create Date: 2026-07-22 00:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_phase2_users_notifications"
down_revision: Union[str, None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    # --- Extend the existing job_type enum (Postgres only) ---
    # SQLite stores the enum as a CHECK constraint on a VARCHAR; the new
    # value is added in the Python ``JobType`` and will be accepted by
    # SQLAlchemy's runtime validation. The CHECK constraint is rebuilt
    # automatically when ``Base.metadata.create_all`` runs against a
    # fresh database.
    if is_postgres:
        op.execute("ALTER TYPE job_type ADD VALUE IF NOT EXISTS 'NOTIFY'")
        op.execute("ALTER TYPE job_type ADD VALUE IF NOT EXISTS 'SUMMARIZE'")
        op.execute("ALTER TYPE job_type ADD VALUE IF NOT EXISTS 'EXTRACT_ACTIONS'")
        op.execute("ALTER TYPE job_type ADD VALUE IF NOT EXISTS 'JIRA'")
        op.execute("ALTER TYPE job_type ADD VALUE IF NOT EXISTS 'EMBED'")
        op.execute("ALTER TYPE job_type ADD VALUE IF NOT EXISTS 'ZOOM_POLL'")
        op.execute("ALTER TYPE job_type ADD VALUE IF NOT EXISTS 'TEAMS_POLL'")
        op.execute("ALTER TYPE job_type ADD VALUE IF NOT EXISTS 'MEET_POLL'")
        op.execute("ALTER TYPE meeting_status ADD VALUE IF NOT EXISTS 'EMAILED'")
        # New enum types that don't exist in Phase 1.
        op.execute("CREATE TYPE user_role AS ENUM ('MEMBER', 'MANAGER', 'ADMIN')")
        op.execute(
            "CREATE TYPE notification_channel AS ENUM ('EMAIL')"
        )
        op.execute(
            "CREATE TYPE notification_kind AS ENUM "
            "('SUMMARY', 'ACTION_ITEM_ASSIGNED', 'JIRA_CREATED')"
        )
        op.execute(
            "CREATE TYPE notification_status AS ENUM "
            "('QUEUED', 'SENT', 'FAILED', 'SKIPPED')"
        )

    # --- users table ---
    user_role = sa.Enum(
        "MEMBER", "MANAGER", "ADMIN", name="user_role"
    )
    user_role.create(bind, checkfirst=True)
    op.create_table(
        "users",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("name", sa.String(length=256), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False, unique=True),
        sa.Column(
            "role",
            user_role.copy(),
            nullable=False,
            server_default="MEMBER",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
    )

    # --- notifications table ---
    notification_channel = sa.Enum("EMAIL", name="notification_channel")
    notification_channel.create(bind, checkfirst=True)
    notification_kind = sa.Enum(
        "SUMMARY", "ACTION_ITEM_ASSIGNED", "JIRA_CREATED", name="notification_kind"
    )
    notification_kind.create(bind, checkfirst=True)
    notification_status = sa.Enum(
        "QUEUED", "SENT", "FAILED", "SKIPPED", name="notification_status"
    )
    notification_status.create(bind, checkfirst=True)
    op.create_table(
        "notifications",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "meeting_id",
            sa.String(length=36),
            sa.ForeignKey("meetings.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("recipient_email", sa.String(length=320), nullable=False),
        sa.Column(
            "channel",
            notification_channel.copy(),
            nullable=False,
            server_default="EMAIL",
        ),
        sa.Column("kind", notification_kind.copy(), nullable=False),
        sa.Column("subject", sa.String(length=512), nullable=False),
        sa.Column(
            "status",
            notification_status.copy(),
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
        sa.Column("sent_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_notifications_meeting_id", "notifications", ["meeting_id"]
    )
    op.create_index(
        "ix_notifications_user_id", "notifications", ["user_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_notifications_user_id", table_name="notifications")
    op.drop_index("ix_notifications_meeting_id", table_name="notifications")
    op.drop_table("notifications")
    op.drop_table("users")
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TYPE IF EXISTS notification_status")
        op.execute("DROP TYPE IF EXISTS notification_kind")
        op.execute("DROP TYPE IF EXISTS notification_channel")
        op.execute("DROP TYPE IF EXISTS user_role")
        # We don't drop the new job_type / meeting_status values because
        # Postgres does not support removing enum values via DROP VALUE.
        # A down-migration of the enum would require recreating the type.
