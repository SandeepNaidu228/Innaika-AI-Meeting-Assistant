"""Phase 6: create jira_links table for FR-10

Revision ID: 0006_phase6_jira_links
Revises: 0005_phase5_action_items
Create Date: 2026-07-22 00:00:00.000000

Spec §3.1 defines the ``JiraLink`` entity. The model was added to
``app.models`` in Phase 1 as a placeholder; the table was never
created via migration. Phase 6 introduces migration 0006 which
creates the ``jira_links`` table with the §3.1 columns:

- ``id`` (UUID, PK)
- ``action_item_id`` (UUID, FK → ``action_items.id``, UNIQUE)
- ``meeting_id`` (UUID, FK → ``meetings.id``, indexed for fast lookup)
- ``jira_key`` (String(64), NOT NULL) — e.g. ``PROJ-123``
- ``jira_url`` (String(1024), NOT NULL) — the Jira browse URL
- ``created_at`` (DateTime, NOT NULL)
- ``error_message`` (Text, nullable) — populated on a failed push

The ``action_item_id`` column is a 1:1 mapping (UNIQUE) — one
JiraLink per action item. Failed pushes also write a row (with
empty ``jira_key`` / ``jira_url``) so the user can see which items
failed; the ``error_message`` column is the audit-trail column.

We use ``batch_alter_table`` for portability between SQLite and
Postgres. An additional index on ``meeting_id`` is added to keep
``GET /api/meetings/{id}/jira/links`` cheap.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_phase6_jira_links"
down_revision: Union[str, None] = "0005_phase5_action_items"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "jira_links",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("action_item_id", sa.String(length=36), nullable=False),
        sa.Column("meeting_id", sa.String(length=36), nullable=False),
        sa.Column("jira_key", sa.String(length=64), nullable=False),
        sa.Column("jira_url", sa.String(length=1024), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["action_item_id"],
            ["action_items.id"],
            name="fk_jira_links_action_item_id_action_items",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id"],
            ["meetings.id"],
            name="fk_jira_links_meeting_id_meetings",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "action_item_id", name="uq_jira_links_action_item_id"
        ),
    )
    # Explicit index on ``meeting_id`` so the list-by-meeting query is
    # O(log n) even for meetings with many action items.
    op.create_index(
        "ix_jira_links_meeting_id", "jira_links", ["meeting_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_jira_links_meeting_id", table_name="jira_links")
    op.drop_table("jira_links")
