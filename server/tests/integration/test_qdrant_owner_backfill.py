from __future__ import annotations

import os
from uuid import uuid4

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.models import (
    Filter,
    IsEmptyCondition,
    PayloadField,
    PointStruct,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import DatabaseSettings, QdrantSettings
from app.infrastructure.db.models import Base, Document, Evidence, Source
from app.infrastructure.db.session import build_database_url
from app.infrastructure.qdrant.client import QdrantStore
from app.infrastructure.qdrant.owner_backfill import backfill_legacy_owners


@pytest.mark.integration
async def test_backfill_resolves_mixed_owners_and_is_safe_across_pages() -> None:
    database_name = os.getenv("TEST_POSTGRES_DB")
    qdrant_url = os.getenv("TEST_QDRANT_URL")
    if not database_name or not qdrant_url:
        pytest.skip(
            "set TEST_POSTGRES_DB and TEST_QDRANT_URL to isolated test services"
        )
    if not (database_name.startswith("test_") or database_name.endswith("_test")):
        pytest.fail("refusing to use a database not clearly named as disposable")

    db_settings = DatabaseSettings(
        host=os.getenv("TEST_POSTGRES_HOST", "localhost"),
        port=int(os.getenv("TEST_POSTGRES_PORT", "25432")),
        user=os.getenv("TEST_POSTGRES_USER", "evidentrag_test"),
        password=os.getenv("TEST_POSTGRES_PASSWORD", "evidentrag_test"),
        db=database_name,
    )
    engine = create_async_engine(build_database_url(db_settings))
    collection = f"test_owner_backfill_{uuid4().hex}"
    qdrant = AsyncQdrantClient(url=qdrant_url)
    store = QdrantStore(
        QdrantSettings(
            url=qdrant_url, evidence_collection=collection, vector_dimensions=3
        ),
        qdrant,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        source_ids = [uuid4(), uuid4()]
        document_ids = [uuid4(), uuid4()]
        evidence_ids = [uuid4() for _ in range(7)]
        async with session_factory() as session:
            session.add_all(
                [
                    Source(
                        id=source_ids[0],
                        owner_id="owner-a",
                        source_key=f"backfill-a-{uuid4()}",
                        title="A",
                    ),
                    Source(
                        id=source_ids[1],
                        owner_id="owner-b",
                        source_key=f"backfill-b-{uuid4()}",
                        title="B",
                    ),
                    *[
                        Document(
                            id=document_ids[index],
                            title=f"doc-{index}",
                            slug=f"backfill-{uuid4()}",
                            source_path=f"backfill/{uuid4()}",
                            source_id=source_ids[index],
                            content_hash=f"hash-{uuid4()}",
                            page_count=1,
                        )
                        for index in range(2)
                    ],
                    *[
                        Evidence(
                            id=evidence_id,
                            document_id=document_ids[index % 2],
                            locator=f"backfill-{uuid4()}",
                            content="test evidence",
                            content_hash=f"evidence-hash-{uuid4()}",
                            context_header="",
                            page=1,
                            chunk_index=index,
                            token_count=2,
                        )
                        for index, evidence_id in enumerate(evidence_ids)
                    ],
                ]
            )
            await session.commit()

        await store.ensure_collection()
        await store.upsert_points(
            [
                PointStruct(
                    id=str(evidence_id),
                    vector={"dense": [1.0, 0.0, 0.0]},
                    payload=(
                        {"owner_id": "already-owned"}
                        if index == 6
                        else {"owner_id": None}
                        if index == 0
                        else {"document_id": f"legacy-{index}"}
                    ),
                )
                for index, evidence_id in enumerate(evidence_ids)
            ]
        )

        raced_id = str(evidence_ids[1])
        did_race = False

        # Use the production SQL resolver by invoking the real backfill entry point.
        # The wrapper injects a concurrent owner write between selection and update.
        original_method = store.backfill_missing_owners

        async def wrapped_backfill(resolve_owners, *, batch_size: int = 256) -> int:
            async def wrapped_resolver(ids: list[str]) -> dict[str, str]:
                nonlocal did_race
                if not did_race and raced_id in ids:
                    did_race = True
                    await qdrant.set_payload(
                        collection,
                        payload={"owner_id": "concurrent-owner"},
                        points=[raced_id],
                        wait=True,
                    )
                return await resolve_owners(ids)

            return await original_method(wrapped_resolver, batch_size=batch_size)

        store.backfill_missing_owners = wrapped_backfill  # type: ignore[method-assign]
        submitted = await backfill_legacy_owners(session_factory, store, batch_size=2)
        assert submitted == 6
        assert did_race

        points, _ = await qdrant.scroll(
            collection, limit=20, with_payload=True, with_vectors=False
        )
        owners = {
            str(point.id): point.payload.get("owner_id")
            for point in points
            if point.payload is not None
        }
        assert owners[str(evidence_ids[0])] == "owner-a"
        assert owners[raced_id] == "concurrent-owner"
        for index in range(2, 6):
            assert owners[str(evidence_ids[index])] == (
                "owner-a" if index % 2 == 0 else "owner-b"
            )
        assert owners[str(evidence_ids[6])] == "already-owned"

        # No missing-owner points remain; repeating the real command is idempotent.
        store.backfill_missing_owners = original_method  # type: ignore[method-assign]
        assert await backfill_legacy_owners(session_factory, store, batch_size=2) == 0

        # Verify the real server's IsEmpty semantics: missing/null and an empty
        # array are all candidates, so the update filter cannot distinguish a
        # concurrently introduced malformed empty array from a legacy point.
        empty_case_ids = [str(uuid4()) for _ in range(3)]
        await store.upsert_points(
            [
                PointStruct(
                    id=empty_case_ids[0],
                    vector={"dense": [1.0, 0.0, 0.0]},
                    payload={"case": "absent"},
                ),
                PointStruct(
                    id=empty_case_ids[1],
                    vector={"dense": [1.0, 0.0, 0.0]},
                    payload={"owner_id": None},
                ),
                PointStruct(
                    id=empty_case_ids[2],
                    vector={"dense": [1.0, 0.0, 0.0]},
                    payload={"owner_id": []},
                ),
            ]
        )
        empty_points, _ = await qdrant.scroll(
            collection,
            scroll_filter=Filter(
                must=[
                    IsEmptyCondition(is_empty=PayloadField(key="owner_id")),
                ]
            ),
            limit=20,
            with_payload=True,
            with_vectors=False,
        )
        empty_matches = {str(point.id) for point in empty_points}
        assert set(empty_case_ids).issubset(empty_matches)
    finally:
        await qdrant.delete_collection(collection)
        await store.close()
        await engine.dispose()
