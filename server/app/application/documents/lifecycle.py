from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.infrastructure.db.models import Document, Source

VALID_DOCUMENT_STATUSES = (
    "pending",
    "queued",
    "processing",
    "publishing",
    "ready",
    "ready_with_warnings",
    "failed",
    "deleted",
    "cancelled",
)
CLAIMABLE_DOCUMENT_STATUSES = ("pending", "queued")
LEASED_DOCUMENT_STATUSES = ("processing", "publishing")
READY_DOCUMENT_STATUSES = ("ready", "ready_with_warnings")
TERMINAL_DELETED_STATUSES = ("deleted", "cancelled")


def document_lease_active(
    document: object,
    lease_seconds: int,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True when a leased document attempt is still within its active window."""
    current_time = now or datetime.now(UTC)
    lease_token = getattr(document, "lease_token", None)
    lease_until = getattr(document, "lease_until", None)
    if isinstance(lease_until, datetime):
        if lease_until.tzinfo is None:
            lease_until = lease_until.replace(tzinfo=UTC)
        return lease_token is not None and lease_until > current_time

    updated_at = getattr(document, "updated_at", None)
    if not isinstance(updated_at, datetime):
        return False
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=UTC)
    return current_time - updated_at < timedelta(seconds=lease_seconds)


def document_is_retrievable(
    document: object,
    source: object | None = None,
) -> bool:
    """Return True iff the document is promoted, ready, and its source is not deleted."""
    if source is not None and getattr(source, "deleted_at", None) is not None:
        return False
    return bool(getattr(document, "is_current", False)) and (
        getattr(document, "status", None) in READY_DOCUMENT_STATUSES
    )


def document_is_retryable(
    document: object,
    source: object | None,
    lease_seconds: int,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True for failed documents or expired repairable attempts on live sources."""
    if source is not None and getattr(source, "deleted_at", None) is not None:
        return False
    status = getattr(document, "status", None)
    if status == "failed":
        return True
    if status in LEASED_DOCUMENT_STATUSES:
        return not document_lease_active(document, lease_seconds, now=now)
    return False


async def reconcile_source_eligibility(
    session_factory,
    qdrant_store,
    source_id: uuid.UUID,
) -> None:
    """Sync Qdrant eligibility for all versions of a source after PG state is committed."""
    async with session_factory() as session:
        source = await session.get(Source, source_id)
        versions = list(
            await session.scalars(
                select(Document).where(Document.source_id == source_id)
            )
        )
    targets = [
        (version.id, document_is_retrievable(version, source)) for version in versions
    ]
    # Promote eligible versions before revoking superseded ones to avoid search gaps.
    targets.sort(key=lambda item: not item[1])
    for version_id, eligible in targets:
        await qdrant_store.set_document_eligibility(str(version_id), eligible)
