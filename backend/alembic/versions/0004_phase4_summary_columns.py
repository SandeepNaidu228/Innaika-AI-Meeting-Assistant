"""Phase 4: extend Summary table with model, generated_at, needs_manual_review

Revision ID: 0004_phase4_summary_columns
Revises: 0003_phase3_external_source
Create Date: 2026-07-22 00:00:00.000000

The ``summaries`` table was created in 0001_initial with only the five
content columns. Spec v2 §3.1 adds three provenance columns
(``model``, ``generated_at``, ``needs_manual_review``) that the LLM
summary job needs to populate. We add them here with ``batch_alter_table``
so the same migration is portable between SQLite and Postgres.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_phase4_summary_columns"
down_revision: Union[str, None] = "0003_phase3_external_source"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("summaries") as batch_op:
        batch_op.add_column(sa.Column("model", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("generated_at", sa.DateTime(), nullable=True))
        batch_op.add_column(
            sa.Column("needs_manual_review", sa.Boolean(), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("summaries") as batch_op:
        batch_op.drop_column("needs_manual_review")
        batch_op.drop_column("generated_at")
        batch_op.drop_column("model")
