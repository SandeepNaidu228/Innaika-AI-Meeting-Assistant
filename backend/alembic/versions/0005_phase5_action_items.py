"""Phase 5: extend ActionItem table with FR-9 columns

Revision ID: 0005_phase5_action_items
Revises: 0004_phase4_summary_columns
Create Date: 2026-07-22 00:00:00.000000

Spec §3.1 adds the following columns to ``action_items`` (the FR-9
LLM-extracted action item rows):

- ``owner_name_raw`` — the name as it appeared in the transcript before
  fuzzy resolution.
- ``due_date_source`` — enum (``LLM`` | ``NL_PARSER`` | ``MANUAL``).
- ``confidence`` — LLM confidence (float, nullable).
- ``source_text`` — the transcript snippet the item was extracted from.
- ``updated_at`` — timestamp of the last update.

We also convert the existing ``status`` column from a free-form
``VARCHAR(32)`` to a proper ``action_item_status`` enum
(``OPEN`` | ``DONE`` | ``CANCELLED``) — the legacy Phase 1 schema
declared it as a plain string column with the default ``"OPEN"``. We
use ``batch_alter_table`` to remain portable between SQLite and
Postgres; the enum values map to the existing rows (all legacy
values were either ``"OPEN"`` or another status; the migration
assumes existing values are one of the three enum members, which
matches the Phase 1 default).

The ``owner_id`` column gains a foreign key constraint to ``users.id``
(``ON DELETE SET NULL``) so the ORM ``relationship`` loader and
referential integrity are both in place.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_phase5_action_items"
down_revision: Union[str, None] = "0004_phase4_summary_columns"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1) New columns
    with op.batch_alter_table("action_items") as batch_op:
        batch_op.add_column(sa.Column("owner_name_raw", sa.String(length=256), nullable=True))
        batch_op.add_column(
            sa.Column(
                "due_date_source",
                sa.Enum("LLM", "NL_PARSER", "MANUAL", name="due_date_source"),
                nullable=True,
            )
        )
        batch_op.add_column(sa.Column("confidence", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("source_text", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("created_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("updated_at", sa.DateTime(), nullable=True))
        # Convert the legacy ``status VARCHAR(32)`` column to a typed enum.
        # We do this in two steps: alter the column type + create the
        # enum type, then map the old defaults to ``OPEN``.
        batch_op.alter_column(
            "status",
            existing_type=sa.String(length=32),
            type_=sa.Enum("OPEN", "DONE", "CANCELLED", name="action_item_status"),
            existing_nullable=False,
            postgresql_using=(
                "status::text::action_item_status"
            ),
        )

    # 2) Backfill ``created_at`` / ``updated_at`` for existing rows so
    #    the NOT NULL constraints we add below don't fail. The
    #    ``batch_alter_table`` operations above declared them
    #    nullable=True to allow this; now we tighten them.
    op.execute(
        "UPDATE action_items SET "
        "created_at = COALESCE(created_at, CURRENT_TIMESTAMP), "
        "updated_at = COALESCE(updated_at, CURRENT_TIMESTAMP)"
    )

    # 3) Tighten the new timestamp columns to NOT NULL.
    with op.batch_alter_table("action_items") as batch_op:
        batch_op.alter_column("created_at", existing_type=sa.DateTime(), nullable=False)
        batch_op.alter_column("updated_at", existing_type=sa.DateTime(), nullable=False)

    # 4) Foreign key from ``action_items.owner_id`` to ``users.id``.
    #    The legacy Phase 1 column had no FK constraint; the spec
    #    adds one in §3.1. We use ``batch_alter_table`` so the same
    #    migration is portable between SQLite and Postgres.
    with op.batch_alter_table("action_items") as batch_op:
        batch_op.create_foreign_key(
            "fk_action_items_owner_id_users",
            "users",
            ["owner_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("action_items") as batch_op:
        batch_op.drop_constraint("fk_action_items_owner_id_users", type_="foreignkey")
        batch_op.alter_column(
            "status",
            existing_type=sa.Enum("OPEN", "DONE", "CANCELLED", name="action_item_status"),
            type_=sa.String(length=32),
            existing_nullable=False,
        )
        batch_op.drop_column("updated_at")
        batch_op.drop_column("created_at")
        batch_op.drop_column("source_text")
        batch_op.drop_column("confidence")
        batch_op.drop_column("due_date_source")
        batch_op.drop_column("owner_name_raw")
    # The enum types (``action_item_status``, ``due_date_source``)
    # are left in place on Postgres; SQLite does not have a separate
    # type to drop. A follow-up migration can DROP TYPE if needed.
