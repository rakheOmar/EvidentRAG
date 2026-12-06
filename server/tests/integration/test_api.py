from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import select

from app.application.query_pipeline.erm import hash_query_embedding
from app.infrastructure.db.models import (
    Answer,
    Document,
    ErmQueryEmbedding,
    ErmScore,
    Evidence,
    Message,
    Segment,
    Source,
    Thread,
)

pytestmark = pytest.mark.integration


def _sse_done_event(
    answer_id: str, thread_id: str, message_id: str, evidence_id: str, segment_id: str
) -> str:
    data = {
        "id": answer_id,
        "message_id": message_id,
        "thread_id": thread_id,
        "full_text": "This is the completed answer.",
        "reasoning_trace": [],
        "segments": [
            {
                "id": segment_id,
                "segment_index": 0,
                "text": "This is the completed answer.",
                "evidence_ids": [evidence_id],
                "rating": None,
            }
        ],
        "evidence": [
            {
                "id": evidence_id,
                "content": "Evidence content",
                "context_header": "Passage from Evidence Doc, page 1.",
                "document_title": "Evidence Doc",
                "document_slug": f"evidence-doc-{thread_id[-8:]}",
                "page": 1,
                "erm_state": None,
                "erm_multiplier": None,
                "kind": "text",
                "asset_key": None,
                "asset_url": None,
                "bounding_box": None,
            }
        ],
        "content_parts": [
            {"type": "text", "text": "This is the completed answer."},
            {
                "type": "source",
                "sourceType": "document",
                "id": evidence_id,
                "title": "Evidence Doc",
                "mediaType": "text/plain",
                "providerMetadata": {
                    "evidentrag": {
                        "id": evidence_id,
                        "content": "Evidence content",
                        "document_title": "Evidence Doc",
                        "document_slug": f"evidence-doc-{thread_id[-8:]}",
                        "page": 1,
                        "context_header": "Passage from Evidence Doc, page 1.",
                        "kind": "text",
                        "asset_key": None,
                        "asset_url": None,
                    }
                },
                "filename": f"evidence-doc-{thread_id[-8:]}.txt",
            },
        ],
        "error": False,
    }
    return f"event: done\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _parse_sse_done_event(payload: str) -> dict[str, object]:
    prefix = "event: done\ndata: "
    assert payload.startswith(prefix)
    return json.loads(payload[len(prefix) :].strip())


def _create_answer_graph(client, *, thread_id: str, message_id: str) -> dict[str, str]:
    session_factory = client.app.state.session_factory
    slug_suffix = thread_id[-8:]

    async def _persist() -> dict[str, str]:
        async with session_factory() as session:
            source = Source(
                owner_id="demo-owner",
                source_key=f"integration:{slug_suffix}",
                title="Evidence Doc",
            )
            document = Document(
                source=source,
                title="Evidence Doc",
                slug=f"evidence-doc-{slug_suffix}",
                source_path=f"/tmp/evidence-doc-{slug_suffix}.pdf",
                content_hash="doc-hash",
                page_count=1,
            )
            evidence = Evidence(
                id=uuid.uuid4(),
                document=document,
                locator=f"evidence-doc-{slug_suffix}#page=1&chunk=0",
                content="Evidence content",
                content_hash="evidence-hash",
                context_header="Passage from Evidence Doc, page 1.",
                page=1,
                chunk_index=0,
                token_count=42,
            )
            answer = Answer(
                message_id=message_id, full_text="This is the completed answer."
            )
            segment = Segment(
                answer=answer,
                segment_index=0,
                text="This is the completed answer.",
                evidence_ids=[str(evidence.id)],
            )
            message = await session.get(Message, uuid.UUID(message_id))
            if message is not None:
                message.status = "completed"
            session.add_all([source, document, evidence, answer, segment, message])
            await session.commit()
            return {
                "answer_id": str(answer.id),
                "evidence_id": str(evidence.id),
                "segment_id": str(segment.id),
            }

    return client.portal.call(_persist)


def test_health_preserves_incoming_request_id(client) -> None:
    response = client.get("/health", headers={"x-request-id": "test-request-id"})

    assert response.status_code == 200
    assert response.headers["x-request-id"] == "test-request-id"


def test_create_thread_returns_pending_turn(client) -> None:
    response = client.post(
        "/api/v1/threads",
        json={"content": "What does EvidentRAG say about citations?"},
    )

    assert response.status_code == 201

    body = response.json()
    assert body["thread"]["id"]
    assert (
        body["user_message"]["content_text"]
        == "What does EvidentRAG say about citations?"
    )
    assert body["assistant_message"]["status"] == "pending"


def test_append_message_enqueues_pipeline_job(client) -> None:
    class FakeJobQueue:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, str]]] = []

        async def enqueue_job(
            self,
            function_name: str,
            message_id: str,
            trace_context: dict[str, str],
        ) -> None:
            self.calls.append((function_name, message_id, trace_context))

    job_queue = FakeJobQueue()
    client.app.state.job_queue = job_queue

    create_response = client.post(
        "/api/v1/threads",
        json={"content": "First message"},
    )
    thread_id = create_response.json()["thread"]["id"]

    response = client.post(
        f"/api/v1/threads/{thread_id}/messages",
        json={"content": "Second message"},
    )

    assert response.status_code == 201
    message_id = response.json()["assistant_message"]["id"]
    function_name, queued_message_id, trace_context = job_queue.calls[-1]
    assert function_name == "run_message_pipeline"
    assert queued_message_id == message_id
    assert trace_context["x-request-id"] == response.headers["x-request-id"]


def test_list_threads_returns_created_threads(client) -> None:
    first_response = client.post("/api/v1/threads", json={"content": "First thread"})
    second_response = client.post("/api/v1/threads", json={"content": "Second thread"})

    response = client.get("/api/v1/threads")

    assert response.status_code == 200

    body = response.json()
    returned_ids = {item["id"] for item in body}
    assert first_response.json()["thread"]["id"] in returned_ids
    assert second_response.json()["thread"]["id"] in returned_ids


def test_get_thread_returns_full_message_history(client) -> None:
    create_response = client.post("/api/v1/threads", json={"content": "What is BERT?"})
    thread_id = create_response.json()["thread"]["id"]

    response = client.get(f"/api/v1/threads/{thread_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == thread_id
    assert [message["role"] for message in body["messages"]] == ["user", "assistant"]


def test_get_message_events_replays_done_for_completed_message(client) -> None:
    create_response = client.post(
        "/api/v1/threads",
        json={"content": "What does EvidentRAG say about citations?"},
    )
    thread_id = create_response.json()["thread"]["id"]
    message_id = create_response.json()["assistant_message"]["id"]
    graph = _create_answer_graph(client, thread_id=thread_id, message_id=message_id)

    with client.stream(
        "GET",
        f"/api/v1/threads/{thread_id}/messages/{message_id}/events",
    ) as response:
        body = b"".join(response.iter_bytes())

    assert response.status_code == 200
    actual_payload = _parse_sse_done_event(body.decode("utf-8"))
    expected_payload = _parse_sse_done_event(
        _sse_done_event(
            graph["answer_id"],
            thread_id,
            message_id,
            graph["evidence_id"],
            graph["segment_id"],
        )
    )
    assert actual_payload["id"] == expected_payload["id"]
    assert actual_payload["thread_id"] == expected_payload["thread_id"]
    assert actual_payload["message_id"] == expected_payload["message_id"]
    assert actual_payload["full_text"] == expected_payload["full_text"]
    assert actual_payload["segments"] == expected_payload["segments"]
    assert actual_payload["evidence"] == expected_payload["evidence"]
    assert actual_payload["content_parts"] == expected_payload["content_parts"]
    assert actual_payload["error"] is False


def test_thread_citation_hydration_excludes_foreign_owned_source(client) -> None:
    create_response = client.post(
        "/api/v1/threads", json={"content": "What does this document say?"}
    )
    thread_id = create_response.json()["thread"]["id"]
    message_id = create_response.json()["assistant_message"]["id"]
    _create_answer_graph(client, thread_id=thread_id, message_id=message_id)

    session_factory = client.app.state.session_factory

    async def _change_owner() -> None:
        async with session_factory() as session:
            source = await session.scalar(
                select(Source).where(
                    Source.source_key == f"integration:{thread_id[-8:]}"
                )
            )
            assert source is not None
            source.owner_id = "another-owner"
            await session.commit()

    client.portal.call(_change_owner)

    history = client.get(f"/api/v1/threads/{thread_id}")
    assert history.status_code == 200
    answer = next(
        message["answer"]
        for message in history.json()["messages"]
        if message["role"] == "assistant"
    )
    assert answer["evidence"] == []

    with client.stream(
        "GET",
        f"/api/v1/threads/{thread_id}/messages/{message_id}/events",
    ) as replay:
        replay_body = b"".join(replay.iter_bytes()).decode("utf-8")
    replay_answer = _parse_sse_done_event(replay_body)
    assert replay_answer["evidence"] == []
    replay_segments = replay_answer["segments"]
    assert isinstance(replay_segments, list) and replay_segments
    replay_segment = replay_segments[0]
    assert isinstance(replay_segment, dict)
    assert replay_segment["evidence_ids"] == []


def test_thread_api_filters_foreign_citations_and_reasoning_candidates(
    service_client,
) -> None:
    client = service_client
    created = client.post("/api/v1/threads", json={"content": "Question"})
    thread_id = created.json()["thread"]["id"]
    message_id = created.json()["assistant_message"]["id"]
    graph = _create_answer_graph(client, thread_id=thread_id, message_id=message_id)
    foreign_id = uuid.uuid4()
    fused_id = uuid.uuid4()

    async def _add_trace_candidates() -> None:
        async with client.app.state.session_factory() as session:
            answer = await session.scalar(
                select(Answer).where(Answer.message_id == uuid.UUID(message_id))
            )
            segment = await session.scalar(
                select(Segment).where(Segment.answer_id == answer.id)
            )
            source = Source(
                owner_id="another-owner",
                source_key=f"foreign:{thread_id[-8:]}",
                title="Foreign secret",
            )
            document = Document(
                source=source,
                title="Foreign secret",
                slug=f"foreign-{thread_id[-8:]}",
                source_path=f"/foreign/secret-{thread_id[-8:]}.pdf",
                content_hash="foreign-doc-hash",
                page_count=1,
            )
            evidence = Evidence(
                id=foreign_id,
                document=document,
                locator=f"foreign-secret-{thread_id[-8:]}",
                content="Foreign secret evidence",
                content_hash="foreign-evidence-hash",
                context_header="Foreign secret context",
                page=1,
                chunk_index=0,
                token_count=4,
            )
            fused_source = Source(
                owner_id="demo-owner",
                source_key=f"fused:{thread_id[-8:]}",
                title="Fused candidate",
            )
            fused_document = Document(
                source=fused_source,
                title="Fused candidate",
                slug=f"fused-{thread_id[-8:]}",
                source_path=f"/owned/fused-{thread_id[-8:]}.pdf",
                content_hash="fused-doc-hash",
                page_count=1,
            )
            fused_evidence = Evidence(
                id=fused_id,
                document=fused_document,
                locator=f"fused-candidate-{thread_id[-8:]}",
                content="Owned fused evidence",
                content_hash="fused-evidence-hash",
                context_header="Owned fused context",
                page=2,
                chunk_index=0,
                token_count=4,
            )
            segment.evidence_ids = [graph["evidence_id"], str(foreign_id)]
            answer.reasoning_trace = [
                {"type": "step", "text": "Safe reasoning step"},
                {
                    "type": "retrieval",
                    "label": "Candidates",
                    "candidates": [
                        {
                            "evidence_id": graph["evidence_id"],
                            "content": "Owned evidence",
                        },
                        {
                            "evidence_id": str(fused_id),
                            "content": "Owned fused evidence",
                        },
                        {
                            "evidence_id": str(foreign_id),
                            "content": "Foreign secret evidence",
                        },
                    ],
                },
            ]
            session.add_all(
                [
                    source,
                    document,
                    evidence,
                    fused_source,
                    fused_document,
                    fused_evidence,
                ]
            )
            await session.commit()

    client.portal.call(_add_trace_candidates)

    history = client.get(f"/api/v1/threads/{thread_id}")
    assert history.status_code == 200
    answer = next(
        message["answer"]
        for message in history.json()["messages"]
        if message["role"] == "assistant"
    )
    assert [item["id"] for item in answer["evidence"]] == [graph["evidence_id"]]
    assert answer["segments"][0]["evidence_ids"] == [graph["evidence_id"]]
    assert answer["reasoning_trace"] == [
        {"type": "step", "text": "Safe reasoning step"},
        {
            "type": "retrieval",
            "label": "Candidates",
            "candidates": [
                {"evidence_id": graph["evidence_id"], "content": "Owned evidence"},
                {
                    "evidence_id": str(fused_id),
                    "content": "Owned fused evidence",
                },
            ],
        },
    ]

    with client.stream(
        "GET", f"/api/v1/threads/{thread_id}/messages/{message_id}/events"
    ) as replay:
        replay_body = b"".join(replay.iter_bytes()).decode("utf-8")
    replay_answer = _parse_sse_done_event(replay_body)
    replay_segments = replay_answer["segments"]
    assert isinstance(replay_segments, list) and replay_segments
    replay_segment = replay_segments[0]
    assert isinstance(replay_segment, dict)
    assert replay_segment["evidence_ids"] == [graph["evidence_id"]]
    assert replay_answer["reasoning_trace"] == answer["reasoning_trace"]
    assert "Foreign secret" not in json.dumps(replay_answer)
    assert str(foreign_id) not in json.dumps(replay_answer)
    assert str(fused_id) not in json.dumps(replay_answer["evidence"])


def test_thread_owner_uses_overridable_trusted_dependency(client) -> None:
    from app.api.dependencies import get_owner_id

    client.app.dependency_overrides[get_owner_id] = lambda: "trusted-test-owner"
    try:
        response = client.post(
            "/api/v1/threads",
            json={
                "content": "Owned by dependency",
                "owner_id": "untrusted-request-owner",
            },
        )

        assert response.status_code == 201
        thread_id = response.json()["thread"]["id"]
        assert client.get(f"/api/v1/threads/{thread_id}").status_code == 200
        assert {row["id"] for row in client.get("/api/v1/threads").json()} == {
            thread_id
        }
    finally:
        client.app.dependency_overrides.pop(get_owner_id, None)

    async def _assert_owner() -> None:
        async with client.app.state.session_factory() as session:
            thread = await session.get(Thread, uuid.UUID(thread_id))
            assert thread is not None
            assert thread.owner_id == "trusted-test-owner"

    client.portal.call(_assert_owner)


def test_sentence_trace_rating_hides_foreign_thread_trace(client) -> None:
    class FakeEmbeddingClient:
        async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0]]

    client.app.state.embedding_client = FakeEmbeddingClient()
    create_response = client.post(
        "/api/v1/threads", json={"content": "What does this document say?"}
    )
    thread_id = create_response.json()["thread"]["id"]
    message_id = create_response.json()["assistant_message"]["id"]
    graph = _create_answer_graph(client, thread_id=thread_id, message_id=message_id)

    session_factory = client.app.state.session_factory

    async def _change_owner() -> None:
        async with session_factory() as session:
            thread = await session.get(Thread, uuid.UUID(thread_id))
            assert thread is not None
            thread.owner_id = "another-owner"
            await session.commit()

    client.portal.call(_change_owner)

    response = client.put(
        f"/api/v1/sentence-traces/{graph['segment_id']}/rating",
        json={"rating": "up"},
    )
    assert response.status_code == 404


def test_put_sentence_trace_feedback_sets_rating_and_updates_erm(client) -> None:
    class FakeEmbeddingClient:
        async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
            assert texts == ["What does EvidentRAG say about citations?"]
            return [[1.0, 0.0]]

    client.app.state.embedding_client = FakeEmbeddingClient()
    create_response = client.post(
        "/api/v1/threads",
        json={"content": "What does EvidentRAG say about citations?"},
    )
    thread_id = create_response.json()["thread"]["id"]
    message_id = create_response.json()["assistant_message"]["id"]
    graph = _create_answer_graph(client, thread_id=thread_id, message_id=message_id)

    response = client.put(
        f"/api/v1/sentence-traces/{graph['segment_id']}/rating",
        json={"rating": "up"},
    )

    assert response.status_code == 200
    assert response.json() == {"trace_id": graph["segment_id"], "rating": "up"}

    session_factory = client.app.state.session_factory

    async def _assert_persisted() -> None:
        async with session_factory() as session:
            segment = await session.get(Segment, uuid.UUID(graph["segment_id"]))
            assert segment is not None
            assert segment.rating == "up"

            query_embedding = await session.get(
                ErmQueryEmbedding,
                hash_query_embedding([1.0, 0.0]),
            )
            assert query_embedding is not None

            score = await session.get(
                ErmScore,
                {
                    "query_embedding_hash": query_embedding.query_embedding_hash,
                    "evidence_id": uuid.UUID(graph["evidence_id"]),
                },
            )
            assert score is not None
            assert score.boost_score == 1.0
            assert score.penalty_score == 0.0

    client.portal.call(_assert_persisted)


def test_sentence_trace_rating_updates_only_owned_existing_evidence(client) -> None:
    class FakeEmbeddingClient:
        async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
            assert texts == ["Rate this answer"]
            return [[1.0, 0.0]]

    client.app.state.embedding_client = FakeEmbeddingClient()
    created = client.post("/api/v1/threads", json={"content": "Rate this answer"})
    thread_id = created.json()["thread"]["id"]
    message_id = created.json()["assistant_message"]["id"]
    graph = _create_answer_graph(client, thread_id=thread_id, message_id=message_id)
    foreign_id = uuid.uuid4()
    missing_id = uuid.uuid4()
    query_hash = hash_query_embedding([1.0, 0.0])

    async def _seed_mixed_evidence_ids() -> None:
        async with client.app.state.session_factory() as session:
            segment = await session.get(Segment, uuid.UUID(graph["segment_id"]))
            assert segment is not None
            segment.evidence_ids = [
                graph["evidence_id"],
                str(foreign_id),
            ]
            source = Source(
                owner_id="another-owner",
                source_key=f"foreign-rating:{thread_id[-8:]}",
                title="Foreign rating evidence",
            )
            document = Document(
                source=source,
                title="Foreign rating evidence",
                slug=f"foreign-rating-{thread_id[-8:]}",
                source_path=f"/foreign/rating-{thread_id[-8:]}.pdf",
                content_hash=f"foreign-rating-doc-{thread_id[-8:]}",
                page_count=1,
            )
            foreign_evidence = Evidence(
                id=foreign_id,
                document=document,
                locator="foreign-rating-evidence",
                content="Foreign rating evidence",
                content_hash=f"foreign-rating-evidence-{thread_id[-8:]}",
                context_header="Foreign rating context",
                page=1,
                chunk_index=0,
                token_count=4,
            )
            embedding = ErmQueryEmbedding(
                query_embedding_hash=query_hash,
                embedding=[1.0, 0.0],
            )
            foreign_score = ErmScore(
                query_embedding_hash=query_hash,
                evidence_id=foreign_id,
                boost_score=0.4,
                penalty_score=0.2,
            )
            session.add_all(
                [source, document, foreign_evidence, embedding, foreign_score]
            )
            await session.commit()

    client.portal.call(_seed_mixed_evidence_ids)

    response = client.put(
        f"/api/v1/sentence-traces/{graph['segment_id']}/rating",
        json={"rating": "up"},
    )
    assert response.status_code == 200
    assert response.json() == {"trace_id": graph["segment_id"], "rating": "up"}

    async def _assert_scores() -> None:
        async with client.app.state.session_factory() as session:
            owned_score = await session.get(
                ErmScore,
                {
                    "query_embedding_hash": query_hash,
                    "evidence_id": uuid.UUID(graph["evidence_id"]),
                },
            )
            assert owned_score is not None
            assert owned_score.boost_score == 1.0
            assert owned_score.penalty_score == 0.0

            foreign_score = await session.get(
                ErmScore,
                {"query_embedding_hash": query_hash, "evidence_id": foreign_id},
            )
            assert foreign_score is not None
            assert foreign_score.boost_score == 0.4
            assert foreign_score.penalty_score == 0.2

    client.portal.call(_assert_scores)

    async def _add_missing_evidence_id() -> None:
        async with client.app.state.session_factory() as session:
            segment = await session.get(Segment, uuid.UUID(graph["segment_id"]))
            assert segment is not None
            segment.evidence_ids.append(str(missing_id))
            await session.commit()

    client.portal.call(_add_missing_evidence_id)

    missing_response = client.put(
        f"/api/v1/sentence-traces/{graph['segment_id']}/rating",
        json={"rating": "down"},
    )
    assert missing_response.status_code == 200

    async def _assert_missing_evidence_is_ignored() -> None:
        async with client.app.state.session_factory() as session:
            owned_score = await session.get(
                ErmScore,
                {
                    "query_embedding_hash": query_hash,
                    "evidence_id": uuid.UUID(graph["evidence_id"]),
                },
            )
            assert owned_score is not None
            assert owned_score.boost_score == 0.0
            assert owned_score.penalty_score == 1.0
            assert (
                await session.get(
                    ErmScore,
                    {"query_embedding_hash": query_hash, "evidence_id": missing_id},
                )
                is None
            )
            foreign_score = await session.get(
                ErmScore,
                {"query_embedding_hash": query_hash, "evidence_id": foreign_id},
            )
            assert foreign_score is not None
            assert foreign_score.boost_score == 0.4
            assert foreign_score.penalty_score == 0.2

    client.portal.call(_assert_missing_evidence_is_ignored)


def test_put_sentence_trace_feedback_overwrites_previous_rating(client) -> None:
    class FakeEmbeddingClient:
        async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0]]

    client.app.state.embedding_client = FakeEmbeddingClient()
    create_response = client.post(
        "/api/v1/threads",
        json={"content": "What does EvidentRAG say about citations?"},
    )
    thread_id = create_response.json()["thread"]["id"]
    message_id = create_response.json()["assistant_message"]["id"]
    graph = _create_answer_graph(client, thread_id=thread_id, message_id=message_id)

    client.put(
        f"/api/v1/sentence-traces/{graph['segment_id']}/rating",
        json={"rating": "up"},
    )
    response = client.put(
        f"/api/v1/sentence-traces/{graph['segment_id']}/rating",
        json={"rating": "down"},
    )

    assert response.status_code == 200

    session_factory = client.app.state.session_factory

    async def _assert_persisted() -> None:
        async with session_factory() as session:
            score = await session.get(
                ErmScore,
                {
                    "query_embedding_hash": hash_query_embedding([1.0, 0.0]),
                    "evidence_id": uuid.UUID(graph["evidence_id"]),
                },
            )
            assert score is not None
            assert score.boost_score == 0.0
            assert score.penalty_score == 1.0

    client.portal.call(_assert_persisted)


def test_put_sentence_trace_feedback_returns_not_found_for_missing_trace(
    client,
) -> None:
    response = client.put(
        "/api/v1/sentence-traces/00000000-0000-0000-0000-000000000000/rating",
        json={"rating": "up"},
    )

    assert response.status_code == 404


def test_put_sentence_trace_feedback_returns_422_for_invalid_rating(client) -> None:
    response = client.put(
        "/api/v1/sentence-traces/00000000-0000-0000-0000-000000000000/rating",
        json={"rating": "sideways"},
    )

    assert response.status_code == 422


def test_get_thread_returns_not_found_for_missing_thread(client) -> None:
    response = client.get("/api/v1/threads/00000000-0000-0000-0000-000000000000")

    assert response.status_code == 404


def test_thread_api_is_scoped_to_demo_owner_and_ignores_owner_input(client) -> None:
    class FakeJobQueue:
        async def enqueue_job(self, *args) -> None:
            return None

    client.app.state.job_queue = FakeJobQueue()
    created = client.post(
        "/api/v1/threads",
        json={"content": "My thread", "owner_id": "attacker"},
    )
    assert created.status_code == 201
    own_thread_id = created.json()["thread"]["id"]

    foreign_id = uuid.uuid4()

    async def _create_foreign_thread() -> None:
        async with client.app.state.session_factory() as session:
            session.add(
                Thread(
                    id=foreign_id,
                    owner_id="another-owner",
                    title="Foreign",
                    summary="",
                )
            )
            await session.commit()

    client.portal.call(_create_foreign_thread)

    listed = client.get("/api/v1/threads")
    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()} == {own_thread_id}
    assert client.get(f"/api/v1/threads/{foreign_id}").status_code == 404
    assert (
        client.post(
            f"/api/v1/threads/{foreign_id}/messages",
            json={"content": "Append"},
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/threads/{foreign_id}/messages/{uuid.uuid4()}/events"
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/threads/{own_thread_id}/messages/{uuid.uuid4()}/events"
        ).status_code
        == 404
    )
