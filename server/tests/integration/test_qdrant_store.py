from __future__ import annotations

import os
from importlib.metadata import version
from uuid import uuid4

import httpx
import pytest
from qdrant_client import AsyncQdrantClient

from app.core.config import QdrantSettings
from app.infrastructure.qdrant.client import EvidenceVectorRecord, QdrantStore


@pytest.mark.integration
async def test_document_point_verification_requires_named_dense_vector() -> None:
    client = AsyncQdrantClient(":memory:")
    store = QdrantStore(
        QdrantSettings(
            url="", evidence_collection=f"test_{uuid4().hex}", vector_dimensions=3
        ),
        client,
    )
    document_id = str(uuid4())
    evidence_id = str(uuid4())
    try:
        await store.ensure_collection()
        await store.upsert_evidence(
            [
                EvidenceVectorRecord(
                    evidence_id=evidence_id,
                    document_id=document_id,
                    source_id=str(uuid4()),
                    owner_id="test-owner",
                    eligible=False,
                    dense_vector=[1.0, 0.0, 0.0],
                    sparse_text="evidence retrieval",
                )
            ]
        )
        assert await store.has_document_points(document_id, [evidence_id]) is True
        await client.delete_vectors(
            store.collection, points=[evidence_id], vectors=["dense"], wait=True
        )
        assert await store.has_document_points(document_id, [evidence_id]) is False
    finally:
        await client.close()


@pytest.mark.integration
async def test_batch_eligibility_only_changes_requested_documents() -> None:
    url = os.getenv("TEST_QDRANT_URL", ":memory:")
    client = AsyncQdrantClient(url)
    store = QdrantStore(QdrantSettings(url, f"test_{uuid4().hex}", 3), client)
    first, second, unrelated = (str(uuid4()) for _ in range(3))
    try:
        await store.ensure_collection()
        await store.upsert_evidence(
            [
                EvidenceVectorRecord(
                    evidence_id=str(uuid4()),
                    document_id=document_id,
                    source_id=str(uuid4()),
                    owner_id="test-owner",
                    eligible=False,
                    dense_vector=[1.0, 0.0, 0.0],
                    sparse_text="test",
                )
                for document_id in (first, first, second, unrelated)
            ]
        )
        await store.set_documents_eligibility([first, second], True)
        await store.set_documents_eligibility([], True)
        points, _ = await client.scroll(store.collection)
        assert len(points) == 4
        for point in points:
            assert point.payload
            expected = point.payload["document_id"] != unrelated
            assert point.payload["eligible"] is expected
    finally:
        await client.delete_collection(store.collection)
        await store.close()


@pytest.mark.integration
async def test_eligible_evidence_is_retrievable_from_qdrant() -> None:
    url = os.getenv("TEST_QDRANT_URL")
    if not url:
        pytest.skip("set TEST_QDRANT_URL to a disposable Qdrant instance")
    collection = f"test_evidence_{uuid4().hex}"
    settings = QdrantSettings(
        url=url, evidence_collection=collection, vector_dimensions=3
    )
    async with httpx.AsyncClient() as http:
        response = await http.get(url)
        response.raise_for_status()
    server_version = response.json()["version"].split(".")[:2]
    assert server_version == version("qdrant-client").split(".")[:2]
    client = AsyncQdrantClient(url=url)
    store = QdrantStore(settings, client)
    try:
        await store.ensure_collection()
        eligible_id = str(uuid4())
        hidden_id = str(uuid4())
        await store.upsert_evidence(
            [
                EvidenceVectorRecord(
                    evidence_id=eligible_id,
                    document_id=str(uuid4()),
                    source_id=str(uuid4()),
                    owner_id="test-owner",
                    eligible=True,
                    dense_vector=[1.0, 0.0, 0.0],
                    sparse_text="evidence retrieval",
                    locator="eligible-c0",
                ),
                EvidenceVectorRecord(
                    evidence_id=hidden_id,
                    document_id=str(uuid4()),
                    source_id=str(uuid4()),
                    owner_id="test-owner",
                    eligible=False,
                    dense_vector=[1.0, 0.0, 0.0],
                    sparse_text="hidden evidence",
                    locator="hidden-c0",
                ),
            ]
        )
        results = await store.hybrid_search(
            query_text="evidence retrieval",
            dense_vector=[1.0, 0.0, 0.0],
            owner_id="test-owner",
        )
        assert [point.payload["locator"] for point in results if point.payload] == [
            "eligible-c0"
        ]
    finally:
        await client.delete_collection(collection)
        await store.close()
