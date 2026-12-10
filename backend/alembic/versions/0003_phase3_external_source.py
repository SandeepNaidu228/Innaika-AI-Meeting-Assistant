"""Phase 3: add external_source and external_recording_id to meetings

Revision ID: 0003_phase3_external_source
Revises: 0002_phase2_users_notifications
Create Date: 2026-07-22 00:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_phase3_external_source"
down_revision: Union[str, None] = "0002_phase2_users_notifications"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    # --- Add external_source enum type (Postgres only) ---
    if is_postgres:
        op.execute(
            "CREATE TYPE external_source AS ENUM "
            "('LOCAL', 'ZOOM', 'TEAMS', 'GOOGLE_MEET')"
        )

    external_source = sa.Enum(
        "LOCAL", "ZOOM", "TEAMS", "GOOGLE_MEET", name="external_source"
    )
    external_source.create(bind, checkfirst=True)

    with op.batch_alter_table("meetings") as batch_op:
        batch_op.add_column(
            sa.Column("external_source", external_source.copy(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("external_recording_id", sa.String(length=256), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("meetings") as batch_op:
        batch_op.drop_column("external_recording_id")
        batch_op.drop_column("external_source")
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TYPE IF EXISTS external_source")
