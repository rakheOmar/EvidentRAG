"""Add ingestion_progress column to documents."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "20260715_03"
down_revision = "20260714_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("ingestion_progress", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("documents", "ingestion_progress")
