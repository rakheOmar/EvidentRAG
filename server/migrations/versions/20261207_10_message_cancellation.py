"""Add the cancelled message state and the outstanding-job lookup index."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261207_10"
down_revision = "20261206_09"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_messages_status", "messages", type_="check")
    op.create_check_constraint(
        "ck_messages_status",
        "messages",
        "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
    )
    op.create_index(
        "ix_job_records_outstanding_message",
        "job_records",
        [sa.text("(payload ->> 'message_id')")],
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )


def downgrade() -> None:
    cancelled = op.get_bind().execute(
        sa.text("SELECT count(*) FROM messages WHERE status = 'cancelled'")
    )
    if cancelled.scalar_one():
        raise RuntimeError(
            "cannot downgrade: messages still have status 'cancelled'; "
            "re-map or delete them before downgrading"
        )
    op.drop_index("ix_job_records_outstanding_message", table_name="job_records")
    op.drop_constraint("ck_messages_status", "messages", type_="check")
    op.create_check_constraint(
        "ck_messages_status",
        "messages",
        "status IN ('pending', 'running', 'completed', 'failed')",
    )
