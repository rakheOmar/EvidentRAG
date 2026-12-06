"""Add delayed retries to durable job records."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261206_08"
down_revision = "20261206_07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "job_records",
        sa.Column(
            "available_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.drop_index("ix_job_records_queued", table_name="job_records")
    op.create_index(
        "ix_job_records_queued",
        "job_records",
        ["available_at", "id"],
        postgresql_where=sa.text("status = 'queued'"),
    )


def downgrade() -> None:
    op.drop_index("ix_job_records_queued", table_name="job_records")
    op.create_index(
        "ix_job_records_queued",
        "job_records",
        ["created_at", "id"],
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.drop_column("job_records", "available_at")
