from __future__ import annotations

import os
from importlib.metadata import version
from uuid import uuid4

import httpx
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.models import PointStruct, SparseVector

from app.core.config import QdrantSettings
from app.infrastructure.qdrant.client import QdrantStore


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
        await store.upsert_points(
            [
                PointStruct(
                    id=1,
                    vector={
                        "dense": [1.0, 0.0, 0.0],
                        "sparse": SparseVector(
                            indices=[3256819748, 2299776251], values=[1.0, 1.0]
                        ),
                    },
                    payload={
                        "eligible": True,
                        "owner_id": "test-owner",
                        "content": "evidence retrieval",
                    },
                ),
                PointStruct(
                    id=2,
                    vector={
                        "dense": [1.0, 0.0, 0.0],
                        "sparse": SparseVector(
                            indices=[3256819748, 2299776251], values=[1.0, 1.0]
                        ),
                    },
                    payload={
                        "eligible": False,
                        "owner_id": "test-owner",
                        "content": "hidden evidence",
                    },
                ),
            ]
        )
        results = await store.hybrid_search(
            query_text="evidence retrieval",
            dense_vector=[1.0, 0.0, 0.0],
            owner_id="test-owner",
        )
        assert [point.payload["content"] for point in results if point.payload] == [
            "evidence retrieval"
        ]
    finally:
        await client.delete_collection(collection)
        await store.close()
