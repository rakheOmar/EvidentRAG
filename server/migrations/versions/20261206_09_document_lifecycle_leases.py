"""Add document ingestion leases, attempt counter, and lifecycle constraints."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261206_09"
down_revision = "20261206_08"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column(
            "ingestion_attempts",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "documents",
        sa.Column("lease_token", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "documents",
        sa.Column("lease_until", postgresql.TIMESTAMP(timezone=True), nullable=True),
    )
    op.alter_column(
        "documents",
        "status",
        existing_type=sa.Text(),
        server_default="queued",
        existing_nullable=False,
    )
    op.execute(
        sa.text(
            "UPDATE documents SET lease_token = NULL, lease_until = NULL "
            "WHERE status NOT IN ('processing', 'publishing')"
        )
    )
    op.create_check_constraint(
        "ck_documents_status",
        "documents",
        "status IN ('pending', 'queued', 'processing', 'publishing', 'ready', "
        "'ready_with_warnings', 'failed', 'deleted', 'cancelled')",
    )
    op.create_check_constraint(
        "ck_documents_ingestion_attempts",
        "documents",
        "ingestion_attempts >= 0",
    )
    op.create_check_constraint(
        "ck_documents_lease_state",
        "documents",
        "(status NOT IN ('processing', 'publishing') "
        "AND lease_token IS NULL AND lease_until IS NULL) "
        "OR (status IN ('processing', 'publishing') "
        "AND (lease_token IS NULL) = (lease_until IS NULL))",
    )


def downgrade() -> None:
    op.drop_constraint("ck_documents_lease_state", "documents", type_="check")
    op.drop_constraint("ck_documents_ingestion_attempts", "documents", type_="check")
    op.drop_constraint("ck_documents_status", "documents", type_="check")
    op.alter_column(
        "documents",
        "status",
        existing_type=sa.Text(),
        server_default="pending",
        existing_nullable=False,
    )
    op.drop_column("documents", "lease_until")
    op.drop_column("documents", "lease_token")
    op.drop_column("documents", "ingestion_attempts")
