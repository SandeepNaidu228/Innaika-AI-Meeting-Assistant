"""Phase 7: extend embedding_chunks with FR-21 columns

Revision ID: 0007_phase7_embedding_chunks
Revises: 0006_phase6_jira_links
Create Date: 2026-07-22 00:00:00.000000

Spec §3.1 defines the ``EmbeddingChunk`` entity. The Phase 1 schema
created the table with only the four core columns
(``id``, ``meeting_id``, ``chunk_index``, ``text``, ``vector_id``)
as a placeholder. Phase 7 promotes the entity to a real citizen of
the schema with the following new columns:

- ``source_type`` (enum: ``TRANSCRIPT`` | ``SUMMARY`` | ``DECISION`` |
  ``ACTION_ITEM``) — discriminator used by the chat prompt to prefix
  chunks with their provenance. NOT NULL with a default of
  ``TRANSCRIPT`` so the migration is non-destructive on any rows the
  Phase 1 placeholder might have left behind (in practice the table
  has never held real data).
- ``speaker_label`` (String(64), nullable) — copied from the
  ``TranscriptSegment`` row for ``TRANSCRIPT`` chunks; ``None`` for
  the other source types.
- ``start_time`` / ``end_time`` (Float, nullable) — copied from the
  segment for ``TRANSCRIPT`` chunks; ``None`` for the other source
  types.
- ``created_at`` (DateTime, NOT NULL, defaulted to UTC now) — audit
  column used to order chunks when no other signal is available.

We also add an explicit index on ``meeting_id`` so the re-embed path
(``PATCH /segments/{id}``) can cheaply delete the old chunks for a
meeting. The Phase 1 schema did not create that index.

We use ``batch_alter_table`` for SQLite + Postgres portability.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007_phase7_embedding_chunks"
down_revision: Union[str, None] = "0006_phase6_jira_links"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("embedding_chunks") as batch_op:
        batch_op.add_column(
            sa.Column(
                "source_type",
                sa.Enum(
                    "TRANSCRIPT",
                    "SUMMARY",
                    "DECISION",
                    "ACTION_ITEM",
                    name="embedding_source_type",
                ),
                nullable=False,
                server_default="TRANSCRIPT",
            )
        )
        batch_op.add_column(
            sa.Column("speaker_label", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(
            sa.Column("start_time", sa.Float(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("end_time", sa.Float(), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            )
        )
        # Explicit index on meeting_id for the re-embed path.
        batch_op.create_index(
            "ix_embedding_chunks_meeting_id", ["meeting_id"], unique=False
        )
        # Explicit index on vector_id for parity with the
        # spec-mandated metadata key; also speeds up the
        # delete-by-vector-id path during re-embed.
        batch_op.create_index(
            "ix_embedding_chunks_vector_id", ["vector_id"], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table("embedding_chunks") as batch_op:
        batch_op.drop_index("ix_embedding_chunks_vector_id")
        batch_op.drop_index("ix_embedding_chunks_meeting_id")
        batch_op.drop_column("created_at")
        batch_op.drop_column("end_time")
        batch_op.drop_column("start_time")
        batch_op.drop_column("speaker_label")
        batch_op.drop_column("source_type")
    # The enum type is left in place on Postgres; SQLite does not
    # have a separate type to drop. A follow-up migration can
    # DROP TYPE if needed.
