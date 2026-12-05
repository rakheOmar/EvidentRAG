from __future__ import annotations

import uuid
from typing import TypedDict, cast

import httpx
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.application.query_pipeline.erm import ErmAdjustment, load_erm_adjustments
from app.core.telemetry import record_degradation
from app.infrastructure.db.models import Document, Evidence, Source

DENSE_LIMIT = 20
SPARSE_LIMIT = 20
FUSED_LIMIT = 20

RETRIABLE_RERANK_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})

SearchResults = dict[str, list] | list


class RankedEvidenceResult(TypedDict):
    evidence_id: uuid.UUID
    index: int
    metadata: dict[str, object] | None
    score: float


class RerankOutcome(TypedDict):
    """Explicit result of a rerank pass.

    ``candidates`` is empty when the caller stages candidates itself.
    """

    evidence_ids: list[uuid.UUID]
    candidates: list[dict[str, object]]
    metadata: dict[uuid.UUID, dict[str, object]]


class RetrievalOutcome(TypedDict):
    evidence_ids: list[uuid.UUID]
    candidates: list[dict[str, object]]
    metadata: dict[uuid.UUID, dict[str, object]]


class FusedRerankOutcome(TypedDict):
    evidence_ids: list[uuid.UUID]
    ranked: list[RankedEvidenceResult]
    metadata: dict[uuid.UUID, dict[str, object]]


def candidate_rows(by_id, evidence_ids: list[uuid.UUID]) -> list[dict[str, object]]:
    return [
        {
            "evidence_id": str(evidence_id),
            "document_title": by_id[evidence_id].document.title,
            "page": by_id[evidence_id].page,
            "snippet": by_id[evidence_id].content[:160],
        }
        for evidence_id in evidence_ids
    ]


def point_evidence_ids(points) -> list[uuid.UUID]:
    referenced: list[uuid.UUID] = []
    for point in points:
        raw_eid = (point.payload or {}).get("evidence_id")
        if raw_eid is not None:
            referenced.append(uuid.UUID(str(raw_eid)))
    return referenced


async def load_evidence(
    session, evidence_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Evidence]:
    rows = await session.scalars(
        select(Evidence)
        .where(Evidence.id.in_(evidence_ids))
        .options(selectinload(Evidence.document))
    )
    return {row.id: row for row in rows}


def handle_rerank_error(exc: Exception, candidate_count: int) -> bool:
    if isinstance(exc, httpx.TimeoutException):
        record_degradation(
            "rerank",
            reason="timeout",
            error_type=type(exc).__name__,
            candidate_count=candidate_count,
        )
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        if exc.response.status_code not in RETRIABLE_RERANK_STATUS_CODES:
            return False
        record_degradation(
            "rerank",
            reason="upstream_status",
            status_code=exc.response.status_code,
            candidate_count=candidate_count,
        )
        return True
    return False


def erm_metadata(adjustment: ErmAdjustment | None) -> dict[str, object] | None:
    if adjustment is None or adjustment.state is None:
        return None
    return {
        "erm_multiplier": adjustment.multiplier,
        "erm_state": adjustment.state,
    }


async def apply_erm_to_ranked_results(
    session,
    *,
    query_embedding: list[float],
    evidence_ids: list[uuid.UUID],
    results,
) -> list[RankedEvidenceResult]:
    adjustments = await load_erm_adjustments(
        session,
        query_embedding=query_embedding,
        evidence_ids=evidence_ids,
    )

    ranked: list[RankedEvidenceResult] = []
    for result in results:
        evidence_id = evidence_ids[result.index]
        adjustment = adjustments.get(evidence_id)
        multiplier = adjustment.multiplier if adjustment is not None else 1.0
        base_score = result.relevance_score
        ranked.append(
            {
                "evidence_id": evidence_id,
                "index": result.index,
                "metadata": erm_metadata(adjustment),
                "score": base_score * multiplier,
            }
        )

    ranked.sort(key=lambda item: cast(float, item["score"]), reverse=True)
    return ranked


class EvidenceRetriever:
    """Retrieval and reranking policy shared by the query routes.

    Owns the retrieval clients, candidate eligibility rules, rerank failure
    handling, and ERM scoring. Callers keep session staging, reasoning traces,
    and output assembly in ``QueryPipeline``.
    """

    def __init__(
        self,
        *,
        embedding_client=None,
        qdrant_store=None,
        rerank_client=None,
    ) -> None:
        self._embedding_client = embedding_client
        self._qdrant_store = qdrant_store
        self._rerank_client = rerank_client

    @property
    def can_retrieve(self) -> bool:
        return self._embedding_client is not None and self._qdrant_store is not None

    @property
    def rerank_client(self):
        return self._rerank_client

    async def search(
        self, query_text: str, *, owner_id: str
    ) -> tuple[SearchResults, list[float]]:
        if self._embedding_client is None or self._qdrant_store is None:
            return [], []
        dense_vector = (await self._embedding_client.embed_texts_async([query_text]))[0]
        search_results = await self._qdrant_store.hybrid_search(
            query_text=query_text,
            owner_id=owner_id,
            dense_vector=dense_vector,
            dense_limit=DENSE_LIMIT,
            sparse_limit=SPARSE_LIMIT,
            fused_limit=FUSED_LIMIT,
        )
        return search_results, dense_vector

    async def filter_retrievable_points(self, session, points, *, owner_id: str):
        point_ids: list[uuid.UUID] = []
        evidence_ids_by_point: dict[int, uuid.UUID] = {}
        for point in points:
            try:
                evidence_id = uuid.UUID(str(point.payload["evidence_id"]))
            except (KeyError, TypeError, ValueError):
                continue
            point_ids.append(evidence_id)
            evidence_ids_by_point[id(point)] = evidence_id
        if not point_ids:
            return []

        result = await session.execute(
            select(Evidence.id)
            .join(Document, Document.id == Evidence.document_id)
            .join(Source, Source.id == Document.source_id)
            .where(
                Evidence.id.in_(point_ids),
                Document.is_current.is_(True),
                Document.status.in_(("ready", "ready_with_warnings")),
                Source.deleted_at.is_(None),
                Source.owner_id == owner_id,
            )
        )
        allowed_ids = set(result.scalars())
        return [
            point
            for point in points
            if evidence_ids_by_point.get(id(point)) in allowed_ids
        ]

    async def retrieve(
        self,
        session,
        query_text: str,
        *,
        owner_id: str,
        rerank_query: str | None = None,
        top_n: int = 5,
        rerank: bool = True,
    ) -> RetrievalOutcome:
        empty: RetrievalOutcome = {"evidence_ids": [], "candidates": [], "metadata": {}}
        if not self.can_retrieve:
            return empty

        search_results, dense_vector = await self.search(query_text, owner_id=owner_id)
        fused_points = (
            search_results.get("fused", [])
            if isinstance(search_results, dict)
            else search_results
        )
        fused_points = await self.filter_retrievable_points(
            session, fused_points, owner_id=owner_id
        )
        if not fused_points:
            return empty

        rerank_q = rerank_query or query_text
        referenced = point_evidence_ids(fused_points)
        by_id = await load_evidence(session, referenced) if referenced else {}
        evidence_ids = [
            evidence_id for evidence_id in referenced if evidence_id in by_id
        ]

        if self._rerank_client is not None and rerank:
            outcome = await self._rerank_candidates(
                session,
                query_text=rerank_q,
                evidence_ids=evidence_ids,
                by_id=by_id,
                top_n=top_n,
                query_embedding=dense_vector,
            )
            return {
                "evidence_ids": outcome["evidence_ids"],
                "candidates": outcome["candidates"],
                "metadata": outcome["metadata"],
            }

        return {
            "evidence_ids": evidence_ids[:top_n],
            "candidates": candidate_rows(by_id, evidence_ids[:top_n]),
            "metadata": {},
        }

    async def rerank_evidence_ids(
        self,
        session,
        query_text: str,
        evidence_ids: list[uuid.UUID],
        top_n: int,
    ) -> RerankOutcome:
        if self._rerank_client is None:
            return {
                "evidence_ids": evidence_ids[:top_n],
                "candidates": [],
                "metadata": {},
            }

        by_id = await load_evidence(session, evidence_ids)
        ordered_ids = [
            evidence_id for evidence_id in evidence_ids if evidence_id in by_id
        ]
        return await self._rerank_candidates(
            session,
            query_text=query_text,
            evidence_ids=ordered_ids,
            by_id=by_id,
            top_n=top_n,
            embedding_query=query_text,
        )

    async def rerank_fused(
        self,
        session,
        *,
        query_text: str,
        query_embedding: list[float],
        fused_points,
    ) -> FusedRerankOutcome:
        if self._rerank_client is None:
            return {"evidence_ids": [], "ranked": [], "metadata": {}}

        evidence_ids: list[uuid.UUID] = []

        referenced = point_evidence_ids(fused_points)
        by_id = await load_evidence(session, referenced) if referenced else {}

        for evidence_id in referenced:
            evidence = by_id.get(evidence_id)
            if evidence is None:
                record_degradation("missing_evidence", evidence_id=str(evidence_id))
                continue
            evidence_ids.append(evidence_id)

        ranked = await self._rank_evidence(
            session,
            query_text=query_text,
            evidence_ids=evidence_ids,
            by_id=by_id,
            top_n=5,
            query_embedding=query_embedding,
        )
        if ranked is None:
            return {
                "evidence_ids": evidence_ids[:5],
                "ranked": [],
                "metadata": {},
            }

        return {
            "evidence_ids": [item["evidence_id"] for item in ranked],
            "ranked": ranked,
            "metadata": {
                item["evidence_id"]: item["metadata"]
                for item in ranked
                if item["metadata"]
            },
        }

    async def _rerank_candidates(
        self,
        session,
        *,
        query_text: str,
        evidence_ids: list[uuid.UUID],
        by_id: dict[uuid.UUID, Evidence],
        top_n: int,
        query_embedding: list[float] | None = None,
        embedding_query: str | None = None,
    ) -> RerankOutcome:
        """Rerank a prepared batch and return explicit outcome metadata.

        Retriable failures keep the original ordering and carry no ERM
        metadata. Callers remain responsible for staging or tracing candidates.
        """
        if self._rerank_client is None:
            return {
                "evidence_ids": evidence_ids[:top_n],
                "candidates": [],
                "metadata": {},
            }

        ranked = await self._rank_evidence(
            session,
            query_text=query_text,
            evidence_ids=evidence_ids,
            by_id=by_id,
            top_n=top_n,
            query_embedding=query_embedding,
            embedding_query=embedding_query,
        )
        if ranked is None:
            selected_ids = evidence_ids[:top_n]
            return {
                "evidence_ids": selected_ids,
                "candidates": candidate_rows(by_id, selected_ids),
                "metadata": {},
            }

        selected_ids = [item["evidence_id"] for item in ranked[:top_n]]
        return {
            "evidence_ids": selected_ids,
            "candidates": candidate_rows(by_id, selected_ids),
            "metadata": {
                item["evidence_id"]: item["metadata"]
                for item in ranked[:top_n]
                if item["metadata"]
            },
        }

    async def _rank_evidence(
        self,
        session,
        *,
        query_text: str,
        evidence_ids: list[uuid.UUID],
        by_id: dict[uuid.UUID, Evidence],
        top_n: int,
        query_embedding: list[float] | None = None,
        embedding_query: str | None = None,
    ) -> list[RankedEvidenceResult] | None:
        assert self._rerank_client is not None
        documents = [by_id[evidence_id].content for evidence_id in evidence_ids]
        try:
            results = await self._rerank_client.rerank(
                query=query_text,
                documents=documents,
                top_n=top_n,
            )
        except (httpx.TimeoutException, httpx.HTTPStatusError) as exc:
            if not handle_rerank_error(exc, len(documents)):
                raise
            return None

        embedding = query_embedding
        if embedding is None and embedding_query is not None:
            embedding = (
                (await self._embedding_client.embed_texts_async([embedding_query]))[0]
                if self._embedding_client is not None
                else []
            )
        return await apply_erm_to_ranked_results(
            session,
            query_embedding=embedding or [],
            evidence_ids=evidence_ids,
            results=results,
        )
