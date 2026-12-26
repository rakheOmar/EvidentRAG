from __future__ import annotations

import inspect
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

from qdrant_client import AsyncQdrantClient
from qdrant_client.http.models import (
    Distance,
    FieldCondition,
    Filter,
    Fusion,
    FusionQuery,
    MatchAny,
    MatchValue,
    Modifier,
    PayloadSchemaType,
    PointStruct,
    Prefetch,
    SparseVector,
    SparseVectorParams,
    VectorParams,
)

from app.core.config import QdrantSettings
from app.core.telemetry import record_degradation, traced_operation

DENSE_VECTOR_NAME = "dense"
SPARSE_VECTOR_NAME = "sparse"

PAYLOAD_EVIDENCE_ID = "evidence_id"
PAYLOAD_DOCUMENT_ID = "document_id"
PAYLOAD_DOCUMENT_TITLE = "document_title"
PAYLOAD_DOCUMENT_SLUG = "document_slug"
PAYLOAD_SOURCE_ID = "source_id"
PAYLOAD_OWNER_ID = "owner_id"
PAYLOAD_ELIGIBLE = "eligible"
PAYLOAD_PAGE = "page"
PAYLOAD_LOCATOR = "locator"
PAYLOAD_CHUNK_INDEX = "chunk_index"
PAYLOAD_CONTEXT_HEADER = "context_header"
PAYLOAD_KIND = "kind"
PAYLOAD_NEAREST_TEXT_LOCATOR = "nearest_text_locator"
PAYLOAD_BOUNDING_BOX = "bounding_box"

_FNV_OFFSET_BASIS_32 = 0x811C9DC5
_FNV_PRIME_32 = 0x01000193


def _fnv1a_32(text: str) -> int:
    h = _FNV_OFFSET_BASIS_32
    for byte in text.encode("utf-8"):
        h = ((h ^ byte) * _FNV_PRIME_32) & 0xFFFFFFFF
    return h


@dataclass(frozen=True, slots=True)
class EvidenceVectorRecord:
    """Typed record for building and upserting an evidence point in Qdrant."""

    evidence_id: str
    document_id: str
    source_id: str
    owner_id: str
    eligible: bool
    dense_vector: Sequence[float]
    sparse_text: str
    page: int | None = None
    locator: str | None = None
    context_header: str | None = None
    kind: str | None = None
    nearest_text_locator: str | None = None
    bounding_box: dict[str, float] | None = None
    document_title: str | None = None
    document_slug: str | None = None
    chunk_index: int | None = None


class QdrantStore:
    def __init__(
        self,
        settings: QdrantSettings,
        client: AsyncQdrantClient | None = None,
    ) -> None:
        self._collection = settings.evidence_collection
        self._vector_dimensions = settings.vector_dimensions
        self._client = client or AsyncQdrantClient(url=settings.url)

    @property
    def client(self) -> AsyncQdrantClient:
        return self._client

    @property
    def collection(self) -> str:
        return self._collection

    def _vectors_config(self) -> dict[str, VectorParams]:
        return {
            DENSE_VECTOR_NAME: VectorParams(
                size=self._vector_dimensions,
                distance=Distance.COSINE,
            )
        }

    @staticmethod
    def _sparse_vectors_config() -> dict[str, SparseVectorParams]:
        return {SPARSE_VECTOR_NAME: SparseVectorParams(modifier=Modifier.IDF)}

    @staticmethod
    def build_sparse_vector(text: str) -> SparseVector:
        tokens = re.findall(r"[a-z]+", text.lower())
        tokens = [t for t in tokens if len(t) > 1]
        freq: dict[int, float] = {}
        for token in tokens:
            idx = _fnv1a_32(token)
            freq[idx] = freq.get(idx, 0.0) + 1.0
        return SparseVector(
            indices=list(freq.keys()),
            values=list(freq.values()),
        )

    @classmethod
    def build_evidence_point(cls, record: EvidenceVectorRecord) -> PointStruct:
        payload: dict[str, object] = {
            PAYLOAD_EVIDENCE_ID: record.evidence_id,
            PAYLOAD_DOCUMENT_ID: record.document_id,
            PAYLOAD_SOURCE_ID: record.source_id,
            PAYLOAD_OWNER_ID: record.owner_id,
            PAYLOAD_ELIGIBLE: record.eligible,
        }
        optional_fields: tuple[tuple[str, object | None], ...] = (
            (PAYLOAD_DOCUMENT_TITLE, record.document_title),
            (PAYLOAD_DOCUMENT_SLUG, record.document_slug),
            (PAYLOAD_LOCATOR, record.locator),
            (PAYLOAD_PAGE, record.page),
            (PAYLOAD_CHUNK_INDEX, record.chunk_index),
            (PAYLOAD_CONTEXT_HEADER, record.context_header),
            (PAYLOAD_KIND, record.kind),
            (PAYLOAD_NEAREST_TEXT_LOCATOR, record.nearest_text_locator),
            (PAYLOAD_BOUNDING_BOX, record.bounding_box),
        )
        for key, value in optional_fields:
            if value is not None:
                payload[key] = value
        return PointStruct(
            id=record.evidence_id,
            vector={
                DENSE_VECTOR_NAME: list(record.dense_vector),
                SPARSE_VECTOR_NAME: cls.build_sparse_vector(record.sparse_text),
            },
            payload=payload,
        )

    async def ensure_collection(self) -> None:
        exists = await self._client.collection_exists(self._collection)
        if not exists:
            await self._client.create_collection(
                self._collection,
                vectors_config=self._vectors_config(),
                sparse_vectors_config=self._sparse_vectors_config(),
            )
        else:
            collection = await self._client.get_collection(self._collection)
            vectors = collection.config.params.vectors
            dense = (
                vectors.get(DENSE_VECTOR_NAME) if isinstance(vectors, dict) else vectors
            )
            actual_dimensions = getattr(dense, "size", None)
            if actual_dimensions != self._vector_dimensions:
                raise RuntimeError(
                    f"Qdrant collection {self._collection!r} uses "
                    f"{actual_dimensions} dense dimensions, but configuration requires "
                    f"{self._vector_dimensions}. Reindex the collection before startup."
                )
        for field_name, schema in (
            (PAYLOAD_ELIGIBLE, PayloadSchemaType.BOOL),
            (PAYLOAD_DOCUMENT_ID, PayloadSchemaType.KEYWORD),
            (PAYLOAD_SOURCE_ID, PayloadSchemaType.KEYWORD),
            (PAYLOAD_OWNER_ID, PayloadSchemaType.KEYWORD),
        ):
            try:
                await self._client.create_payload_index(
                    self._collection, field_name=field_name, field_schema=schema
                )
            except Exception:  # noqa: BLE001 - payload index creation is best effort
                record_degradation(
                    "qdrant_payload_index",
                    field=field_name,
                )

    async def reset_collection(self) -> None:
        exists = await self._client.collection_exists(self._collection)
        if exists:
            await self._client.delete_collection(self._collection)
        await self._client.create_collection(
            self._collection,
            vectors_config=self._vectors_config(),
            sparse_vectors_config=self._sparse_vectors_config(),
        )

    async def upsert_points(self, points: Sequence[PointStruct]) -> None:
        await self._client.upsert(
            self._collection,
            points=list(points),
            wait=True,
        )

    async def upsert_evidence(self, records: Sequence[EvidenceVectorRecord]) -> None:
        if not records:
            return
        await self.upsert_points(
            [self.build_evidence_point(record) for record in records]
        )

    async def set_document_eligibility(self, document_id: str, eligible: bool) -> None:
        await self._client.set_payload(
            self._collection,
            payload={PAYLOAD_ELIGIBLE: eligible},
            points=Filter(
                must=[
                    FieldCondition(
                        key=PAYLOAD_DOCUMENT_ID, match=MatchValue(value=document_id)
                    )
                ]
            ),
            wait=True,
        )

    async def set_documents_eligibility(
        self, document_ids: list[str], eligible: bool
    ) -> None:
        if not document_ids:
            return
        await self._client.set_payload(
            self._collection,
            payload={PAYLOAD_ELIGIBLE: eligible},
            points=Filter(
                must=[
                    FieldCondition(
                        key=PAYLOAD_DOCUMENT_ID, match=MatchAny(any=document_ids)
                    )
                ]
            ),
            wait=True,
        )

    async def delete_document_points(self, document_id: str) -> None:
        await self._client.delete(
            self._collection,
            points_selector=Filter(
                must=[
                    FieldCondition(
                        key=PAYLOAD_DOCUMENT_ID, match=MatchValue(value=document_id)
                    )
                ]
            ),
            wait=True,
        )

    async def delete_evidence_points(self, evidence_ids: Sequence[str]) -> None:
        """Delete only the supplied evidence points, never a later attempt's points."""
        if not evidence_ids:
            return
        await self._client.delete(
            self._collection,
            points_selector=list(evidence_ids),
            wait=True,
        )

    async def has_document_points(
        self,
        document_id: str,
        expected_point_ids: list[str],
        *,
        batch_size: int = 256,
    ) -> bool:
        """Verify exact point IDs and their required dense vectors."""
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        if len(set(expected_point_ids)) != len(expected_point_ids):
            return False
        doc_filter = Filter(
            must=[
                FieldCondition(
                    key=PAYLOAD_DOCUMENT_ID, match=MatchValue(value=document_id)
                )
            ]
        )
        count_result = await self._client.count(
            self._collection,
            count_filter=doc_filter,
            exact=True,
        )
        if count_result.count != len(expected_point_ids):
            return False
        if not expected_point_ids:
            return True
        for offset in range(0, len(expected_point_ids), batch_size):
            batch = expected_point_ids[offset : offset + batch_size]
            points = await self._client.retrieve(
                self._collection,
                ids=batch,
                with_payload=True,
                with_vectors=[DENSE_VECTOR_NAME],
            )
            found_ids = {
                str(point.id)
                for point in points
                if (point.payload or {}).get(PAYLOAD_DOCUMENT_ID) == document_id
                and isinstance(point.vector, dict)
                and self._is_valid_dense_vector(point.vector.get(DENSE_VECTOR_NAME))
            }
            if len(found_ids) != len(set(batch)):
                return False
        return True

    def _is_valid_dense_vector(self, vector: object) -> bool:
        """Check returned dense-vector shape, not whether Qdrant can search it."""
        return (
            isinstance(vector, list)
            and len(vector) == self._vector_dimensions
            and all(
                type(value) in (int, float) and math.isfinite(value) for value in vector
            )
        )

    async def close(self) -> None:
        close = getattr(self._client, "close", None)
        if close is None:
            return
        result = close()
        if inspect.isawaitable(result):
            await result

    async def health_check(self) -> None:
        await self._client.get_collection(self._collection)

    async def hybrid_search(
        self,
        *,
        owner_id: str,
        query_text: str,
        dense_vector: list[float],
        dense_limit: int = 20,
        sparse_limit: int = 20,
        fused_limit: int = 20,
    ) -> list:
        operation_context = {
            "collection": self._collection,
            "dense_limit": dense_limit,
            "sparse_limit": sparse_limit,
            "fused_limit": fused_limit,
        }

        with traced_operation("qdrant.hybrid_search", **operation_context) as operation:
            owner_filter = FieldCondition(
                key=PAYLOAD_OWNER_ID, match=MatchValue(value=owner_id)
            )
            response = await self._client.query_points(
                self._collection,
                prefetch=[
                    Prefetch(
                        query=dense_vector,
                        using=DENSE_VECTOR_NAME,
                        limit=dense_limit,
                        filter=Filter(must=[owner_filter]),
                    ),
                    Prefetch(
                        query=self.build_sparse_vector(query_text),
                        using=SPARSE_VECTOR_NAME,
                        limit=sparse_limit,
                        filter=Filter(must=[owner_filter]),
                    ),
                ],
                query=FusionQuery(fusion=Fusion.RRF),
                limit=fused_limit,
                with_payload=True,
                query_filter=Filter(
                    must=[
                        FieldCondition(
                            key=PAYLOAD_ELIGIBLE, match=MatchValue(value=True)
                        ),
                        owner_filter,
                    ]
                ),
            )
            operation["result_count"] = len(response.points)
            return response.points
