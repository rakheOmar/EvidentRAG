from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from qdrant_client.http.models import (
    Filter,
    HasIdCondition,
    IsEmptyCondition,
    PayloadField,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import get_settings
from app.infrastructure.db.models import Document, Evidence, Source
from app.infrastructure.db.session import create_engine, create_session_factory
from app.infrastructure.qdrant.client import PAYLOAD_OWNER_ID, QdrantStore


async def backfill_missing_owners(
    qdrant_store: QdrantStore,
    resolve_owners: Callable[[list[str]], Awaitable[dict[str, str]]],
    *,
    batch_size: int = 256,
) -> int:
    """Submit owner updates for legacy points, refusing malformed existing values.

    The collection-wide audit is paginated. Qdrant cannot express a conditional
    selector for every malformed payload type, so malformed values require manual
    remediation rather than an unsafe overwrite. The caller must quiesce writers
    to the collection for the audit and update passes: IsEmpty also selects empty
    arrays, so a malformed value written after the audit could otherwise be
    overwritten.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be positive")

    client = qdrant_store.client
    collection = qdrant_store.collection

    offset = None
    malformed: list[str] = []
    malformed_count = 0
    while True:
        points, next_offset = await client.scroll(
            collection,
            limit=batch_size,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for point in points:
            payload = point.payload or {}
            owner_id = payload.get(PAYLOAD_OWNER_ID)
            if (
                PAYLOAD_OWNER_ID in payload
                and owner_id is not None
                and (not isinstance(owner_id, str) or not owner_id.strip())
            ):
                malformed_count += 1
                if len(malformed) < 20:
                    malformed.append(str(point.id))
        if next_offset is None:
            break
        offset = next_offset
    if malformed:
        raise RuntimeError(
            "malformed owner_id payloads require manual remediation; "
            f"found {malformed_count} point(s), sample IDs: {', '.join(malformed)}"
        )

    missing_owner = IsEmptyCondition(is_empty=PayloadField(key=PAYLOAD_OWNER_ID))
    offset = None
    submitted = 0
    while True:
        points, next_offset = await client.scroll(
            collection,
            scroll_filter=Filter(must=[missing_owner]),
            limit=batch_size,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        if not points:
            break

        point_ids = [str(point.id) for point in points]
        owners = await resolve_owners(point_ids)
        unresolved = [
            point_id
            for point_id in point_ids
            if point_id not in owners
            or not isinstance(owners[point_id], str)
            or not owners[point_id].strip()
        ]
        unexpected = [point_id for point_id in owners if point_id not in point_ids]
        if unresolved or unexpected:
            failed_ids = unresolved or unexpected
            raise RuntimeError(
                "could not resolve ownership for "
                f"{len(failed_ids)} missing-owner Qdrant point(s); "
                f"sample IDs: {', '.join(failed_ids[:20])}"
            )

        # Recheck emptiness when writing so a concurrently written non-empty
        # owner is preserved. Writers still need to be quiesced: IsEmpty also
        # selects empty arrays, which could represent a malformed concurrent write.
        for point_id, owner_id in owners.items():
            await client.set_payload(
                collection,
                payload={PAYLOAD_OWNER_ID: owner_id},
                points=Filter(
                    must=[missing_owner, HasIdCondition(has_id=[point_id])],
                ),
                wait=True,
            )
            submitted += 1

        if next_offset is None:
            break
        offset = next_offset
    return submitted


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

    return await backfill_missing_owners(
        qdrant_store,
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
