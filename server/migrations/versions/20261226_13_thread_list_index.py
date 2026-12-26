"""Index owner-scoped thread lists in display order."""

import sqlalchemy as sa
from alembic import op

revision = "20261226_13"
down_revision = "20261209_12"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_threads_owner_updated_created",
        "threads",
        ["owner_id", sa.text("updated_at DESC"), sa.text("created_at DESC")],
    )


def downgrade() -> None:
    op.drop_index("ix_threads_owner_updated_created", table_name="threads")
