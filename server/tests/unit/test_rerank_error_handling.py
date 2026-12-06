from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.application.query_pipeline import retrieval
from app.application.query_pipeline.retrieval import handle_rerank_error


def _status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.cohere.com/v2/rerank")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError("error", request=request, response=response)


def test_handle_rerank_error_degrades_on_timeout() -> None:
    exc = httpx.TimeoutException("timed out")
    assert handle_rerank_error(exc, 7) is True


def test_handle_rerank_error_degrades_on_retryable_status() -> None:
    assert handle_rerank_error(_status_error(503), 7) is True
    assert handle_rerank_error(_status_error(429), 7) is True


def test_handle_rerank_error_reraises_on_non_retryable_status() -> None:
    assert handle_rerank_error(_status_error(400), 7) is False
    assert handle_rerank_error(_status_error(401), 7) is False


def test_handle_rerank_error_ignores_unknown_exceptions() -> None:
    assert handle_rerank_error(ValueError("nope"), 7) is False


async def test_retrieval_preserves_candidates_and_missing_fused_reporting(
    monkeypatch,
) -> None:
    first, missing, second = (uuid.uuid4() for _ in range(3))
    rows = [
        SimpleNamespace(
            id=first, content="a" * 170, page=1, document=SimpleNamespace(title="First")
        ),
        SimpleNamespace(
            id=second,
            content="second",
            page=2,
            document=SimpleNamespace(title="Second"),
        ),
    ]
    session = SimpleNamespace(scalars=AsyncMock(return_value=rows))
    points = [
        SimpleNamespace(payload={"evidence_id": str(eid)})
        for eid in (second, missing, first, second)
    ]
    retriever = retrieval.EvidenceRetriever(
        embedding_client=object(), qdrant_store=object()
    )
    retriever.search = AsyncMock(return_value=(points, [1.0]))
    retriever.filter_retrievable_points = AsyncMock(return_value=points)

    outcome = await retriever.retrieve(
        session, "query", owner_id="test-owner", rerank=False, top_n=3
    )
    assert outcome["evidence_ids"] == [second, first, second]
    assert [row["document_title"] for row in outcome["candidates"]] == [
        "Second",
        "First",
        "Second",
    ]
    assert outcome["candidates"][1]["snippet"] == "a" * 160

    degradation = []
    monkeypatch.setattr(
        retrieval,
        "record_degradation",
        lambda *args, **kwargs: degradation.append((args, kwargs)),
    )
    reranker = SimpleNamespace(
        rerank=AsyncMock(side_effect=httpx.TimeoutException("timeout"))
    )
    retriever._rerank_client = reranker
    fused = await retriever.rerank_fused(
        session,
        query_text="query",
        query_embedding=[1.0],
        fused_points=points,
        owner_id="test-owner",
    )
    assert fused == {
        "evidence_ids": [second, first, second],
        "ranked": [],
        "metadata": {},
    }
    assert (("missing_evidence",), {"evidence_id": str(missing)}) in degradation
    assert reranker.rerank.await_args.kwargs["documents"] == [
        "second",
        "a" * 170,
        "second",
    ]


async def test_shared_rerank_policy_order_metadata_and_fallback(monkeypatch) -> None:
    first, second = uuid.uuid4(), uuid.uuid4()
    rows = [
        SimpleNamespace(
            id=first, content="first", page=1, document=SimpleNamespace(title="First")
        ),
        SimpleNamespace(
            id=second,
            content="second",
            page=2,
            document=SimpleNamespace(title="Second"),
        ),
    ]
    session = SimpleNamespace(scalars=AsyncMock(return_value=rows))
    reranker = SimpleNamespace(
        rerank=AsyncMock(
            return_value=[
                SimpleNamespace(index=0, relevance_score=0.9),
                SimpleNamespace(index=1, relevance_score=0.8),
            ]
        )
    )
    load_erm_mock = AsyncMock(
        return_value={
            first: SimpleNamespace(multiplier=0.5, state="penalized"),
        }
    )
    monkeypatch.setattr(
        retrieval,
        "load_erm_adjustments",
        load_erm_mock,
    )
    retriever = retrieval.EvidenceRetriever(rerank_client=reranker)
    points = [
        SimpleNamespace(payload={"evidence_id": str(eid)}) for eid in (first, second)
    ]
    fused = await retriever.rerank_fused(
        session,
        query_text="q",
        query_embedding=[1.0],
        fused_points=points,
        owner_id="test-owner",
    )
    assert fused["evidence_ids"] == [second, first]
    assert fused["metadata"][first] == {"erm_multiplier": 0.5, "erm_state": "penalized"}
    assert load_erm_mock.await_args is not None
    assert load_erm_mock.await_args.kwargs["owner_id"] == "test-owner"
    candidates = await retriever.rerank_evidence_ids(
        session, "q", [first, second], 1, owner_id="test-owner"
    )
    assert candidates["evidence_ids"] == [second]
    assert candidates["candidates"][0]["document_title"] == "Second"

    reranker.rerank.side_effect = httpx.TimeoutException("timeout")
    fallback = await retriever.rerank_evidence_ids(
        session, "q", [first, second], 1, owner_id="test-owner"
    )
    assert fallback["evidence_ids"] == [first]
    assert fallback["candidates"][0]["document_title"] == "First"
    assert fallback["metadata"] == {}
    reranker.rerank.side_effect = _status_error(400)
    with pytest.raises(httpx.HTTPStatusError):
        await retriever.rerank_fused(
            session,
            query_text="q",
            query_embedding=[],
            fused_points=points,
            owner_id="test-owner",
        )
