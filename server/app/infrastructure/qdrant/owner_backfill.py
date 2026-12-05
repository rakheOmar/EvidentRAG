from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import get_settings
from app.infrastructure.db.models import Document, Evidence, Source
from app.infrastructure.db.session import create_engine, create_session_factory
from app.infrastructure.qdrant.client import QdrantStore


async def backfill_legacy_owners(
    session_factory: async_sessionmaker,
    qdrant_store: QdrantStore,
    *,
    batch_size: int = 256,
) -> int:
    async def resolve_owners(point_ids: list[str]) -> dict[str, str]:
        try:
            evidence_ids = [UUID(point_id) for point_id in point_ids]
        except ValueError as error:
            raise RuntimeError(
                "could not resolve ownership for non-Evidence Qdrant point id"
            ) from error

        async with session_factory() as session:
            rows = (
                await session.execute(
                    select(Evidence.id, Source.owner_id)
                    .join(Document, Evidence.document_id == Document.id)
                    .join(Source, Document.source_id == Source.id)
                    .where(Evidence.id.in_(evidence_ids))
                )
            ).all()
        return {str(evidence_id): owner_id for evidence_id, owner_id in rows}

    return await qdrant_store.backfill_missing_owners(
        resolve_owners,
        batch_size=batch_size,
    )


async def run() -> int:
    settings = get_settings()
    engine = create_engine(settings.db)
    store = QdrantStore(settings.qdrant)
    try:
        return await backfill_legacy_owners(
            create_session_factory(engine),
            store,
        )
    finally:
        await store.close()
        await engine.dispose()


def main() -> None:
    import asyncio

    submitted = asyncio.run(run())
    print(f"Submitted owner_id updates for {submitted} Qdrant points.")
