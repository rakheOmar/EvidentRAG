"""Persist owner attribution on durable query jobs."""

import sqlalchemy as sa
from alembic import op

revision = "20261208_11"
down_revision = "20261207_10"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("job_records", sa.Column("owner_id", sa.Text(), nullable=True))
    op.execute(
        sa.text(
            """
            UPDATE job_records AS job
            SET owner_id = thread.owner_id
            FROM messages AS message
            JOIN threads AS thread ON thread.id = message.thread_id
            WHERE job.job_type = 'query'
              AND job.owner_id IS NULL
              AND job.payload ->> 'message_id' = message.id::text
            """
        )
    )


def downgrade() -> None:
    op.drop_column("job_records", "owner_id")
