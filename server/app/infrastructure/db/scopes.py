from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import Select, select

from app.infrastructure.db.models import Document, Evidence, Source


def owned_documents_stmt(owner_id: str) -> Select[tuple[Document]]:
    """Select documents whose parent source belongs to ``owner_id``."""
    return (
        select(Document)
        .join(Source, Source.id == Document.source_id)
        .where(Source.owner_id == owner_id)
    )


def owned_evidence_stmt(owner_id: str) -> Select[tuple[Evidence]]:
    """Select evidence rows whose document's source belongs to ``owner_id``."""
    return (
        select(Evidence)
        .join(Document, Document.id == Evidence.document_id)
        .join(Source, Source.id == Document.source_id)
        .where(Source.owner_id == owner_id)
    )


async def owned_evidence_ids(
    session,
    owner_id: str,
    candidate_ids: Iterable[UUID],
) -> set[UUID]:
    """Return the subset of ``candidate_ids`` owned by ``owner_id``."""
    ids = list(candidate_ids)
    if not ids:
        return set()
    rows = await session.scalars(
        owned_evidence_stmt(owner_id)
        .with_only_columns(Evidence.id)
        .where(Evidence.id.in_(ids))
    )
    return set(rows)
