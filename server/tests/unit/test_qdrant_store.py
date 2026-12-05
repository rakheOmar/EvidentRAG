from __future__ import annotations

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, call

import pytest
from qdrant_client.http.models import (
    FieldCondition,
    Filter,
    Fusion,
    FusionQuery,
    HasIdCondition,
    IsEmptyCondition,
    Modifier,
    PayloadSchemaType,
    SparseVector,
)

from app.core.config import QdrantSettings
from app.infrastructure.qdrant.client import QdrantStore


class TestTextToSparseVector:
    def test_returns_sparse_vector_with_matching_indices_and_values(
        self,
    ) -> None:
        result = QdrantStore._text_to_sparse_vector("hello")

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
        result = QdrantStore._text_to_sparse_vector(text)

        assert isinstance(result, SparseVector)
        assert len(result.indices) == len(expected_values)
        assert result.values == expected_values

    def test_repeated_token_increases_value(self) -> None:
        single = QdrantStore._text_to_sparse_vector("hello")
        repeated = QdrantStore._text_to_sparse_vector("hello hello hello")

        assert single.indices == repeated.indices
        assert repeated.values == [3.0]

    def test_case_insensitive_tokens_map_to_same_index(self) -> None:
        upper = QdrantStore._text_to_sparse_vector("Hello")
        lower = QdrantStore._text_to_sparse_vector("hello")

        assert upper.indices == lower.indices

    def test_deterministic_output(self) -> None:
        first = QdrantStore._text_to_sparse_vector("the cat sat on the mat")
        second = QdrantStore._text_to_sparse_vector("the cat sat on the mat")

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


async def test_backfill_missing_owners_paginates_and_only_sets_unowned_points(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    pages = [
        (
            [
                SimpleNamespace(id="evidence-1", payload={"document_id": "doc-1"}),
                SimpleNamespace(id="evidence-2", payload={"document_id": "doc-2"}),
            ],
            "cursor-2",
        ),
        (
            [SimpleNamespace(id="evidence-3", payload={"document_id": "doc-3"})],
            None,
        ),
    ]
    mock_client.scroll.side_effect = [*pages, *pages]
    resolved: list[list[str]] = []

    async def resolve(ids: list[str]) -> dict[str, str]:
        resolved.append(ids)
        return {point_id: f"owner-{point_id[-1]}" for point_id in ids}

    store = QdrantStore(settings=settings, client=mock_client)
    submitted = await store.backfill_missing_owners(resolve, batch_size=2)

    assert submitted == 3
    assert resolved == [["evidence-1", "evidence-2"], ["evidence-3"]]
    assert [item.kwargs["offset"] for item in mock_client.scroll.await_args_list] == [
        None,
        "cursor-2",
        None,
        "cursor-2",
    ]
    assert [
        cast(HasIdCondition, cast(list, update.kwargs["points"].must)[1]).has_id[0]
        for update in mock_client.set_payload.await_args_list
    ] == ["evidence-1", "evidence-2", "evidence-3"]
    for update in mock_client.set_payload.await_args_list:
        assert update.kwargs["wait"] is True
        selector = update.kwargs["points"]
        assert isinstance(selector, Filter)
        missing_owner = cast(IsEmptyCondition, cast(list, selector.must)[0])
        assert missing_owner.is_empty.key == "owner_id"


async def test_backfill_missing_owners_fails_closed_for_unmapped_points(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    mock_client.scroll.return_value = (
        [
            SimpleNamespace(id=f"orphan-{index}", payload={"document_id": "missing"})
            for index in range(25)
        ],
        None,
    )
    store = QdrantStore(settings=settings, client=mock_client)

    async def resolve(ids: list[str]) -> dict[str, str]:
        return {}

    with pytest.raises(RuntimeError, match="could not resolve ownership") as error:
        await store.backfill_missing_owners(resolve, batch_size=25)

    message = str(error.value)
    assert "25 missing-owner Qdrant point(s)" in message
    assert "orphan-0" in message
    assert "orphan-19" in message
    assert "orphan-20" not in message
    mock_client.set_payload.assert_not_awaited()


@pytest.mark.parametrize("owner_id", ["", 42, {"id": "owner"}, ["owner"]])
async def test_backfill_missing_owners_reports_malformed_present_values(
    settings: QdrantSettings,
    owner_id: object,
) -> None:
    mock_client = AsyncMock()
    mock_client.scroll.return_value = (
        [SimpleNamespace(id="malformed-point", payload={"owner_id": owner_id})],
        None,
    )
    store = QdrantStore(settings=settings, client=mock_client)

    with pytest.raises(RuntimeError, match="manual remediation.*malformed-point"):
        await store.backfill_missing_owners(AsyncMock(), batch_size=10)

    mock_client.set_payload.assert_not_awaited()


async def test_backfill_missing_owners_rejects_whitespace_resolved_owner(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    point = SimpleNamespace(id="unowned", payload={})
    mock_client.scroll.side_effect = [([point], None), ([point], None)]
    store = QdrantStore(settings=settings, client=mock_client)

    async def resolve(ids: list[str]) -> dict[str, str]:
        return {ids[0]: " \t "}

    with pytest.raises(RuntimeError, match="could not resolve ownership"):
        await store.backfill_missing_owners(resolve)

    mock_client.set_payload.assert_not_awaited()


async def test_backfill_missing_owners_selector_is_null_only_after_race(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    point = SimpleNamespace(id="racing-point", payload={})
    mock_client.scroll.side_effect = [
        ([point], None),  # Audit
        ([point], None),  # Null-only candidate scan
    ]
    store = QdrantStore(settings=settings, client=mock_client)

    async def resolve(ids: list[str]) -> dict[str, str]:
        # A concurrent valid owner write happens after selection/resolution.
        point.payload["owner_id"] = "concurrent-owner"
        return {ids[0]: "authoritative-owner"}

    submitted = await store.backfill_missing_owners(resolve)

    assert submitted == 1  # Submission, not confirmed conditional matches.
    selector = mock_client.set_payload.await_args.kwargs["points"]
    assert isinstance(cast(list, selector.must)[0], IsEmptyCondition)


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
    expected_sparse = QdrantStore._text_to_sparse_vector(
        "what does EvidentRAG say about citations?"
    )
    assert prefetch[1].query.indices == expected_sparse.indices
    assert prefetch[1].query.values == expected_sparse.values
    assert prefetch[1].limit == 20
