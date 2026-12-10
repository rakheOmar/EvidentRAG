"""Add demo owner to threads."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261205_04"
down_revision = "20260715_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "threads",
        sa.Column("owner_id", sa.Text(), nullable=True),
    )
    op.execute("UPDATE threads SET owner_id = 'demo-owner' WHERE owner_id IS NULL")
    op.alter_column("threads", "owner_id", nullable=False)


def downgrade() -> None:
    op.drop_column("threads", "owner_id")
