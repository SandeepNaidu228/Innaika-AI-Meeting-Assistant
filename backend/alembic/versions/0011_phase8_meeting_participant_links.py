"""Phase 8: store platform meeting id + participant join links on the final Meeting

Revision ID: 0011_phase8_meeting_participant_links
Revises: 0010_phase8_live_meetings
Create Date: 2026-08-10 00:00:00.000000

When a recorded video is uploaded from a live meeting, the platform
meeting id (e.g. the Zoom meeting number) is stored on the ``meetings``
row as ``external_meeting_id`` and each participant's platform id and
join link are copied onto the ``participants`` row so the detail page
can render them.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011_phase8_meeting_participant_links"
down_revision: Union[str, None] = "0010_phase8_live_meetings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "meetings",
        sa.Column("external_meeting_id", sa.String(length=256), nullable=True),
    )
    op.add_column(
        "participants",
        sa.Column("participant_id", sa.String(length=256), nullable=True),
    )
    op.add_column(
        "participants",
        sa.Column("participant_link", sa.String(length=1024), nullable=True),
    )
    # ``meeting_number`` can hold a pasted full join URL (Teams links
    # are passed through to Microsoft Graph untouched), so widen the
    # column beyond the 32 chars that fit generated ids. Batch mode is
    # required because SQLite cannot ``ALTER COLUMN``.
    with op.batch_alter_table("live_meetings") as batch_op:
        batch_op.alter_column(
            "meeting_number",
            existing_type=sa.String(length=32),
            type_=sa.String(length=512),
            existing_nullable=False,
        )


def downgrade() -> None:
    op.drop_column("participants", "participant_link")
    op.drop_column("participants", "participant_id")
    op.drop_column("meetings", "external_meeting_id")
