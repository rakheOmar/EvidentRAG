from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable

from qdrant_client import AsyncQdrantClient
from qdrant_client.http.models import (
    Distance,
    FieldCondition,
    Filter,
    Fusion,
    FusionQuery,
    HasIdCondition,
    IsEmptyCondition,
    MatchValue,
    Modifier,
    PayloadField,
    PayloadSchemaType,
    Prefetch,
    SparseVector,
    SparseVectorParams,
    VectorParams,
)

from app.core.config import QdrantSettings
from app.core.telemetry import record_degradation, traced_operation

_FNV_OFFSET_BASIS_32 = 0x811C9DC5
_FNV_PRIME_32 = 0x01000193


def _fnv1a_32(text: str) -> int:
    h = _FNV_OFFSET_BASIS_32
    for byte in text.encode("utf-8"):
        h = ((h ^ byte) * _FNV_PRIME_32) & 0xFFFFFFFF
    return h


class QdrantStore:
    def __init__(
        self,
        settings: QdrantSettings,
        client: AsyncQdrantClient | None = None,
    ) -> None:
        self._collection = settings.evidence_collection
        self._vector_dimensions = settings.vector_dimensions
        self._client = client or AsyncQdrantClient(url=settings.url)

    def _vectors_config(self) -> dict[str, VectorParams]:
        return {
            "dense": VectorParams(
                size=self._vector_dimensions,
                distance=Distance.COSINE,
            )
        }

    @staticmethod
    def _sparse_vectors_config() -> dict[str, SparseVectorParams]:
        return {"sparse": SparseVectorParams(modifier=Modifier.IDF)}

    @staticmethod
    def _text_to_sparse_vector(text: str) -> SparseVector:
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
            dense = vectors.get("dense") if isinstance(vectors, dict) else vectors
            actual_dimensions = getattr(dense, "size", None)
            if actual_dimensions != self._vector_dimensions:
                raise RuntimeError(
                    f"Qdrant collection {self._collection!r} uses "
                    f"{actual_dimensions} dense dimensions, but configuration requires "
                    f"{self._vector_dimensions}. Reindex the collection before startup."
                )
        for field_name, schema in (
            ("eligible", PayloadSchemaType.BOOL),
            ("document_id", PayloadSchemaType.KEYWORD),
            ("source_id", PayloadSchemaType.KEYWORD),
            ("owner_id", PayloadSchemaType.KEYWORD),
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

    async def upsert_points(self, points: list) -> None:
        await self._client.upsert(
            self._collection,
            points=points,
            wait=True,
        )

    async def backfill_missing_owners(
        self,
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

        offset = None
        malformed: list[str] = []
        malformed_count = 0
        while True:
            points, next_offset = await self._client.scroll(
                self._collection,
                limit=batch_size,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for point in points:
                payload = point.payload or {}
                owner_id = payload.get("owner_id")
                if (
                    "owner_id" in payload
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

        missing_owner = IsEmptyCondition(is_empty=PayloadField(key="owner_id"))
        offset = None
        submitted = 0
        while True:
            points, next_offset = await self._client.scroll(
                self._collection,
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
                await self._client.set_payload(
                    self._collection,
                    payload={"owner_id": owner_id},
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

    async def set_document_eligibility(self, document_id: str, eligible: bool) -> None:
        await self._client.set_payload(
            self._collection,
            payload={"eligible": eligible},
            points=Filter(
                must=[
                    FieldCondition(
                        key="document_id", match=MatchValue(value=document_id)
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
                        key="document_id", match=MatchValue(value=document_id)
                    )
                ]
            ),
            wait=True,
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
                key="owner_id", match=MatchValue(value=owner_id)
            )
            response = await self._client.query_points(
                self._collection,
                prefetch=[
                    Prefetch(
                        query=dense_vector,
                        using="dense",
                        limit=dense_limit,
                        filter=Filter(must=[owner_filter]),
                    ),
                    Prefetch(
                        query=self._text_to_sparse_vector(query_text),
                        using="sparse",
                        limit=sparse_limit,
                        filter=Filter(must=[owner_filter]),
                    ),
                ],
                query=FusionQuery(fusion=Fusion.RRF),
                limit=fused_limit,
                with_payload=True,
                query_filter=Filter(
                    must=[
                        FieldCondition(key="eligible", match=MatchValue(value=True)),
                        owner_filter,
                    ]
                ),
            )
            operation["result_count"] = len(response.points)
            return response.points
