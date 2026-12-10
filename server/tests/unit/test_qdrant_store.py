from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from qdrant_client.http.models import (
    FieldCondition,
    Fusion,
    FusionQuery,
    Modifier,
    PayloadSchemaType,
    PointStruct,
    SparseVector,
)

from app.core.config import QdrantSettings
from app.infrastructure.qdrant.client import (
    DENSE_VECTOR_NAME,
    PAYLOAD_BOUNDING_BOX,
    PAYLOAD_CHUNK_INDEX,
    PAYLOAD_CONTEXT_HEADER,
    PAYLOAD_DOCUMENT_ID,
    PAYLOAD_DOCUMENT_SLUG,
    PAYLOAD_DOCUMENT_TITLE,
    PAYLOAD_ELIGIBLE,
    PAYLOAD_EVIDENCE_ID,
    PAYLOAD_KIND,
    PAYLOAD_LOCATOR,
    PAYLOAD_NEAREST_TEXT_LOCATOR,
    PAYLOAD_OWNER_ID,
    PAYLOAD_PAGE,
    PAYLOAD_SOURCE_ID,
    SPARSE_VECTOR_NAME,
    EvidenceVectorRecord,
    QdrantStore,
)


class TestBuildSparseVector:
    def test_returns_sparse_vector_with_matching_indices_and_values(
        self,
    ) -> None:
        result = QdrantStore.build_sparse_vector("hello")

        assert isinstance(result, SparseVector)
        assert len(result.indices) == len(result.values)
        assert len(result.indices) == 1
        assert result.values[0] == 1.0

    @pytest.mark.parametrize(
        ("text", "expected_values"),
        [
            ("", []),
            ("a RAG x", [1.0]),
            ("cat sat hat", [1.0, 1.0, 1.0]),
        ],
        ids=["empty", "short-tokens-filtered", "distinct-tokens"],
    )
    def test_filters_tokens_and_counts_distinct_terms(
        self,
        text: str,
        expected_values: list[float],
    ) -> None:
        result = QdrantStore.build_sparse_vector(text)

        assert isinstance(result, SparseVector)
        assert len(result.indices) == len(expected_values)
        assert result.values == expected_values

    def test_repeated_token_increases_value(self) -> None:
        single = QdrantStore.build_sparse_vector("hello")
        repeated = QdrantStore.build_sparse_vector("hello hello hello")

        assert single.indices == repeated.indices
        assert repeated.values == [3.0]

    def test_case_insensitive_tokens_map_to_same_index(self) -> None:
        upper = QdrantStore.build_sparse_vector("Hello")
        lower = QdrantStore.build_sparse_vector("hello")

        assert upper.indices == lower.indices

    def test_deterministic_output(self) -> None:
        first = QdrantStore.build_sparse_vector("the cat sat on the mat")
        second = QdrantStore.build_sparse_vector("the cat sat on the mat")

        assert first.indices == second.indices
        assert first.values == second.values


@pytest.fixture
def settings() -> QdrantSettings:
    return QdrantSettings(
        url="http://qdrant:6333",
        evidence_collection="evidentrag_evidence",
        vector_dimensions=1024,
    )


async def test_ensure_collection_creates_collection_when_missing(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    mock_client.collection_exists.return_value = False

    store = QdrantStore(settings=settings, client=mock_client)
    await store.ensure_collection()

    mock_client.collection_exists.assert_awaited_once_with("evidentrag_evidence")
    mock_client.create_collection.assert_awaited_once()
    args, kwargs = mock_client.create_collection.call_args
    assert args[0] == "evidentrag_evidence"
    assert set(kwargs["vectors_config"].keys()) == {"dense"}
    assert kwargs["vectors_config"]["dense"].size == 1024
    assert kwargs["sparse_vectors_config"]["sparse"].modifier == Modifier.IDF
    mock_client.create_payload_index.assert_has_awaits(
        [
            call(
                "evidentrag_evidence",
                field_name="eligible",
                field_schema=PayloadSchemaType.BOOL,
            ),
            call(
                "evidentrag_evidence",
                field_name="document_id",
                field_schema=PayloadSchemaType.KEYWORD,
            ),
            call(
                "evidentrag_evidence",
                field_name="source_id",
                field_schema=PayloadSchemaType.KEYWORD,
            ),
        ]
    )


async def test_ensure_collection_preserves_existing_collection(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    mock_client.collection_exists.return_value = True
    mock_client.get_collection.return_value = SimpleNamespace(
        config=SimpleNamespace(
            params=SimpleNamespace(vectors={"dense": SimpleNamespace(size=1024)})
        )
    )

    store = QdrantStore(settings=settings, client=mock_client)
    await store.ensure_collection()

    mock_client.create_collection.assert_not_called()
    assert mock_client.create_payload_index.await_count == 4


async def test_ensure_collection_rejects_dimension_mismatch(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    mock_client.collection_exists.return_value = True
    mock_client.get_collection.return_value = SimpleNamespace(
        config=SimpleNamespace(
            params=SimpleNamespace(vectors={"dense": SimpleNamespace(size=768)})
        )
    )

    store = QdrantStore(settings=settings, client=mock_client)

    with pytest.raises(RuntimeError, match="Reindex the collection before startup"):
        await store.ensure_collection()


async def test_upsert_points_calls_client_with_collection_and_points(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()

    store = QdrantStore(settings=settings, client=mock_client)
    await store.upsert_points([])

    mock_client.upsert.assert_awaited_once_with(
        "evidentrag_evidence", points=[], wait=True
    )


async def test_upsert_evidence_builds_typed_points_and_skips_empty_records(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    store = QdrantStore(settings=settings, client=mock_client)

    await store.upsert_evidence([])
    mock_client.upsert.assert_not_awaited()

    record = EvidenceVectorRecord(
        evidence_id="ev-1",
        document_id="doc-1",
        source_id="src-1",
        owner_id="owner-1",
        eligible=False,
        dense_vector=[0.25, 0.75],
        sparse_text="Header\n\nPassage text",
        page=3,
        locator="doc-1:c0",
        context_header="Header",
        kind="visual",
        nearest_text_locator="doc-1:c1",
        bounding_box={"l": 1.0, "t": 2.0, "r": 3.0, "b": 4.0},
        document_title="Doc Title",
        document_slug="doc-slug",
        chunk_index=0,
    )
    await store.upsert_evidence([record])

    mock_client.upsert.assert_awaited_once()
    args, kwargs = mock_client.upsert.call_args
    assert args[0] == "evidentrag_evidence"
    assert kwargs["wait"] is True
    points = kwargs["points"]
    assert len(points) == 1
    point = points[0]
    assert isinstance(point, PointStruct)
    assert point.id == "ev-1"
    assert isinstance(point.vector, dict)
    assert point.vector[DENSE_VECTOR_NAME] == [0.25, 0.75]
    expected_sparse = QdrantStore.build_sparse_vector("Header\n\nPassage text")
    assert point.vector[SPARSE_VECTOR_NAME] == expected_sparse
    assert point.payload == {
        PAYLOAD_EVIDENCE_ID: "ev-1",
        PAYLOAD_DOCUMENT_ID: "doc-1",
        PAYLOAD_SOURCE_ID: "src-1",
        PAYLOAD_OWNER_ID: "owner-1",
        PAYLOAD_ELIGIBLE: False,
        PAYLOAD_PAGE: 3,
        PAYLOAD_LOCATOR: "doc-1:c0",
        PAYLOAD_CONTEXT_HEADER: "Header",
        PAYLOAD_KIND: "visual",
        PAYLOAD_NEAREST_TEXT_LOCATOR: "doc-1:c1",
        PAYLOAD_BOUNDING_BOX: {"l": 1.0, "t": 2.0, "r": 3.0, "b": 4.0},
        PAYLOAD_DOCUMENT_TITLE: "Doc Title",
        PAYLOAD_DOCUMENT_SLUG: "doc-slug",
        PAYLOAD_CHUNK_INDEX: 0,
    }


async def test_reset_collection_recreates_existing_collection(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    mock_client.collection_exists.return_value = True

    store = QdrantStore(settings=settings, client=mock_client)
    await store.reset_collection()

    mock_client.collection_exists.assert_awaited_once_with("evidentrag_evidence")
    mock_client.delete_collection.assert_awaited_once_with("evidentrag_evidence")
    mock_client.create_collection.assert_awaited_once()


async def test_hybrid_search_queries_qdrant_with_dense_sparse_and_rrf(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    mock_response = type("Response", (), {"points": ["p1", "p2"]})()
    mock_client.query_points.return_value = mock_response

    store = QdrantStore(settings=settings, client=mock_client)
    result = await store.hybrid_search(
        owner_id="owner-123",
        query_text="what does EvidentRAG say about citations?",
        dense_vector=[0.1, 0.2],
        dense_limit=20,
        sparse_limit=20,
        fused_limit=20,
    )

    assert result == ["p1", "p2"]
    mock_client.query_points.assert_awaited_once()
    args, kwargs = mock_client.query_points.call_args
    assert args[0] == "evidentrag_evidence"
    assert isinstance(kwargs["query"], FusionQuery)
    assert kwargs["query"].fusion == Fusion.RRF
    assert kwargs["limit"] == 20
    assert kwargs["with_payload"] is True
    query_filter = kwargs["query_filter"]
    assert len(query_filter.must) == 2
    assert isinstance(query_filter.must[0], FieldCondition)
    assert query_filter.must[0].key == "eligible"
    assert query_filter.must[0].match.value is True
    assert query_filter.must[1].key == "owner_id"
    assert query_filter.must[1].match.value == "owner-123"

    prefetch = kwargs["prefetch"]
    assert len(prefetch) == 2
    assert prefetch[0].using == "dense"
    assert prefetch[0].query == [0.1, 0.2]
    assert prefetch[0].limit == 20
    assert prefetch[0].filter.must[0].key == "owner_id"
    assert prefetch[1].using == "sparse"
    assert isinstance(prefetch[1].query, SparseVector)
    assert prefetch[1].filter.must[0].key == "owner_id"
    expected_sparse = QdrantStore.build_sparse_vector(
        "what does EvidentRAG say about citations?"
    )
    assert prefetch[1].query.indices == expected_sparse.indices
    assert prefetch[1].query.values == expected_sparse.values
    assert prefetch[1].limit == 20


async def test_has_document_points_verifies_exact_point_ids_and_count(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    store = QdrantStore(settings=settings, client=mock_client)

    mock_client.count.return_value = SimpleNamespace(count=2)
    mock_client.retrieve.return_value = [
        SimpleNamespace(
            id="p1",
            payload={"document_id": "doc-1"},
            vector={"dense": [1.0] * settings.vector_dimensions},
        ),
        SimpleNamespace(
            id="p2",
            payload={"document_id": "doc-1"},
            vector={"dense": [1.0] * settings.vector_dimensions},
        ),
    ]
    assert await store.has_document_points("doc-1", ["p1", "p2"]) is True

    invalid_vectors = (
        None,
        [],
        [1.0],
        [1.0] * (settings.vector_dimensions - 1),
        ["not-a-number"] * settings.vector_dimensions,
        [float("nan")] * settings.vector_dimensions,
    )
    for invalid_dense in invalid_vectors:
        mock_client.count.return_value = SimpleNamespace(count=1)
        mock_client.retrieve.return_value = [
            SimpleNamespace(
                id="p1",
                payload={"document_id": "doc-1"},
                vector={"dense": invalid_dense},
            ),
        ]
        assert await store.has_document_points("doc-1", ["p1"]) is False

    assert mock_client.retrieve.await_args.kwargs["with_vectors"] == ["dense"]

    mock_client.count.return_value = SimpleNamespace(count=1)
    mock_client.retrieve.return_value = [
        SimpleNamespace(id="p1", payload={"document_id": "doc-1"}, vector=None),
    ]
    assert await store.has_document_points("doc-1", ["p1"]) is False

    mock_client.count.return_value = SimpleNamespace(count=3)
    mock_client.retrieve.return_value = [
        SimpleNamespace(id="p1", payload={"document_id": "doc-1"}),
        SimpleNamespace(id="p2", payload={"document_id": "doc-1"}),
    ]
    assert await store.has_document_points("doc-1", ["p1", "p2"]) is False

    mock_client.count.return_value = SimpleNamespace(count=0)
    assert await store.has_document_points("doc-1", []) is True

    mock_client.count.return_value = SimpleNamespace(count=1)
    assert await store.has_document_points("doc-1", []) is False


async def test_has_document_points_rejects_duplicate_expected_ids(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    store = QdrantStore(settings=settings, client=mock_client)
    mock_client.count.return_value = SimpleNamespace(count=2)
    mock_client.retrieve.return_value = [
        SimpleNamespace(
            id="p1",
            payload={"document_id": "doc-1"},
            vector={"dense": [1.0] * settings.vector_dimensions},
        ),
    ]

    assert await store.has_document_points("doc-1", ["p1", "p1"]) is False
