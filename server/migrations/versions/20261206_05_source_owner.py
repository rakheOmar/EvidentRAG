"""Add ownership to Sources."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261206_05"
down_revision = "20261205_04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sources", sa.Column("owner_id", sa.Text(), nullable=True))
    op.execute("UPDATE sources SET owner_id = 'demo-owner' WHERE owner_id IS NULL")
    op.alter_column("sources", "owner_id", nullable=False)
    op.drop_constraint("sources_source_key_key", "sources", type_="unique")
    op.create_unique_constraint(
        "uq_sources_owner_source_key", "sources", ["owner_id", "source_key"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_sources_owner_source_key", "sources", type_="unique")
    op.create_unique_constraint("sources_source_key_key", "sources", ["source_key"])
    op.drop_column("sources", "owner_id")
