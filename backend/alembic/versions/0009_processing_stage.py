"""Add processing_stage to meetings for live pipeline stage display

Revision ID: 0009_processing_stage
Revises: 0008_phase2_live_foundation
Create Date: 2026-08-06 00:00:00.000000

The pipeline sets ``meetings.processing_stage`` as it advances through
its phases (TRANSCRIBING, DIARIZING, GENERATING_SUMMARY, ...). The
frontend renders this as a live "processing status" badge without
needing extra JobRun rows. The column is nullable so existing rows are
unaffected.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009_processing_stage"
down_revision: Union[str, None] = "0008_phase2_live_foundation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("meetings") as batch_op:
        batch_op.add_column(
            sa.Column("processing_stage", sa.String(length=64), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("meetings") as batch_op:
        batch_op.drop_column("processing_stage")
