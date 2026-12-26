from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, ClassVar, Protocol, cast

import httpx
import pytest
from sqlalchemy.exc import PendingRollbackError
from sqlalchemy.orm.exc import StaleDataError

from app.application.query_pipeline.query_pipeline import CLIENT_ERROR_MESSAGE
from app.infrastructure.db.models import (
    Answer,
    Document,
    Evidence,
    Message,
    MessageEvidenceCandidate,
    Thread,
)


@pytest.fixture(autouse=True)
def _disable_event_throttling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.application.query_pipeline.query_pipeline.MIN_EVENT_INTERVAL_S", 0.0
    )


class _AssistantMessageLike(Protocol):
    id: uuid.UUID
    role: str
    reply_to_message_id: uuid.UUID | None
    thread_id: uuid.UUID
    status: str
    selected_route: str | None
    sub_queries: list
    error_message: str | None
    updated_at: datetime
    completed_at: datetime | None


class _FakeSession:
    def __init__(
        self,
        thread: Thread,
        user_message: Message,
        assistant_message: _AssistantMessageLike,
    ) -> None:
        self.thread = thread
        self.user_message = user_message
        self.assistant_message = assistant_message
        self._assistant_message_id = assistant_message.id
        self.committed_statuses: list[str] = []
        self.added_objects: list[object] = []
        self.execute_values: list[tuple[str, str, str | None]] = []
        self.fail_commit_at: int | None = None
        self.commit_attempts = 0
        self.rollback_calls = 0
        self.renew_rowcount = 1
        self.renew_calls = 0
        self._needs_rollback = False
        self.expire_identity_after_rollback = False
        self.operations: list[str] = []

    async def scalar(self, statement):
        entity = statement.column_descriptions[0].get("entity")
        if entity is Message:
            return self.assistant_message
        return None

    async def get(self, model, object_id) -> object | None:
        if model is Message and object_id == self.user_message.id:
            return self.user_message
        if model is Message and object_id == self._assistant_message_id:
            return self.assistant_message
        if model is Thread and object_id == self.thread.id:
            return self.thread
        return None

    async def execute(self, statement):
        if self._is_lease_renewal(statement):
            self.renew_calls += 1
            return _FakeExecuteResult([], rowcount=self.renew_rowcount)
        return _FakeExecuteResult(self.execute_values)

    @staticmethod
    def _is_lease_renewal(statement) -> bool:
        if not getattr(statement, "is_update", False):
            return False
        if getattr(getattr(statement, "table", None), "name", None) != "job_records":
            return False
        value_keys = {
            getattr(key, "key", key) for key in getattr(statement, "_values", {})
        }
        return "lease_until" in value_keys

    async def commit(self) -> None:
        if self._needs_rollback:
            raise PendingRollbackError("session is in failed transaction state")
        self.commit_attempts += 1
        if self.fail_commit_at == self.commit_attempts:
            self._needs_rollback = True
            raise StaleDataError(
                "UPDATE statement on table 'messages' expected to update 1 row(s); 0 were matched."
            )
        self.committed_statuses.append(self.assistant_message.status)
        self.operations.append(f"commit:{self.assistant_message.status}")

    async def rollback(self) -> None:
        self.rollback_calls += 1
        self.operations.append("rollback")
        self._needs_rollback = False
        if self.expire_identity_after_rollback and hasattr(
            self.assistant_message, "mark_identity_expired"
        ):
            cast(
                _FragileAssistantMessage, self.assistant_message
            ).mark_identity_expired()

    def add(self, obj: object) -> None:
        self.added_objects.append(obj)
        self.operations.append(f"add:{type(obj).__name__}")


class _FakeSessionContext:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    async def __aenter__(self) -> _FakeSession:
        return self._session

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _FakeSessionFactory:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def __call__(self) -> _FakeSessionContext:
        return _FakeSessionContext(self._session)


class _TokenSessionContext:
    def __init__(self, session: object) -> None:
        self._session = session

    async def __aenter__(self) -> object:
        return self._session

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _TokenSessionFactory:
    def __init__(self) -> None:
        self.sessions: list[object] = []

    def __call__(self) -> _TokenSessionContext:
        session = object()
        self.sessions.append(session)
        return _TokenSessionContext(session)


class _FakeRedis:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []
        self.cancelled_messages: set[str] = set()

    async def exists(self, key: str) -> int:
        return int(key in self.cancelled_messages)

    async def publish(self, channel: str, message: str) -> None:
        self.published.append((channel, message))


class _CancellingRedis(_FakeRedis):
    """Report cancellation once a bounded number of events has been published."""

    def __init__(self, *, cancel_after: int) -> None:
        super().__init__()
        self._cancel_after = cancel_after

    async def exists(self, key: str) -> int:
        return int(len(self.published) >= self._cancel_after)


class _DelayedCancelRedis(_FakeRedis):
    """Report cancellation on the check after the first one."""

    def __init__(self) -> None:
        super().__init__()
        self._checks = 0

    async def exists(self, key: str) -> int:
        self._checks += 1
        return int(self._checks > 1)


class _FragileAssistantMessage:
    def __init__(self, message: Message) -> None:
        self._message = message
        self._identity_expired = False

    def mark_identity_expired(self) -> None:
        self._identity_expired = True

    @property
    def id(self) -> uuid.UUID:
        if self._identity_expired:
            raise PendingRollbackError(
                "assistant identity access should not happen after rollback"
            )
        return self._message.id

    @property
    def role(self) -> str:
        return self._message.role

    @property
    def reply_to_message_id(self) -> uuid.UUID | None:
        return self._message.reply_to_message_id

    @property
    def thread_id(self) -> uuid.UUID:
        return self._message.thread_id

    @property
    def status(self) -> str:
        return self._message.status

    @status.setter
    def status(self, value: str) -> None:
        self._message.status = value

    @property
    def selected_route(self) -> str | None:
        return self._message.selected_route

    @selected_route.setter
    def selected_route(self, value: str | None) -> None:
        self._message.selected_route = value

    @property
    def sub_queries(self) -> list:
        return self._message.sub_queries

    @sub_queries.setter
    def sub_queries(self, value: list) -> None:
        self._message.sub_queries = value

    @property
    def error_message(self) -> str | None:
        return self._message.error_message

    @error_message.setter
    def error_message(self, value: str | None) -> None:
        self._message.error_message = value

    @property
    def updated_at(self):
        return self._message.updated_at

    @updated_at.setter
    def updated_at(self, value) -> None:
        self._message.updated_at = value

    @property
    def completed_at(self):
        return self._message.completed_at

    @completed_at.setter
    def completed_at(self, value) -> None:
        self._message.completed_at = value


def _make_thread_messages() -> tuple[Thread, Message, Message]:
    thread = Thread(owner_id="demo-owner", title="What is BERT", summary="")
    thread.id = uuid.uuid4()
    thread.created_at = datetime.now(UTC)
    thread.updated_at = thread.created_at

    user_message = Message(
        thread_id=thread.id,
        position=0,
        role="user",
        content_text="What is BERT?",
        status="completed",
        sub_queries=[],
    )
    user_message.id = uuid.uuid4()
    user_message.created_at = thread.created_at
    user_message.updated_at = thread.updated_at

    assistant_message = Message(
        thread_id=thread.id,
        reply_to_message_id=user_message.id,
        position=1,
        role="assistant",
        content_text="",
        status="pending",
        sub_queries=[],
    )
    assistant_message.id = uuid.uuid4()
    assistant_message.created_at = thread.created_at
    assistant_message.updated_at = thread.updated_at
    return thread, user_message, assistant_message


class _FakeConversationRouter:
    async def classify(self, query_text: str):
        class _Result:
            route = "conversation"
            sub_queries: ClassVar[list[str]] = []

        return _Result()


class _FakeStreamingLLM:
    def __init__(self, stream_response: str) -> None:
        self.stream_response = stream_response
        self.stream_calls: list[list[dict[str, str]]] = []

    async def generate_stream(self, messages):
        self.stream_calls.append(messages)
        yield self.stream_response


class _RecordingRouter:
    def __init__(self) -> None:
        self.captured_query: str | None = None

    async def classify(self, query_text: str):
        self.captured_query = query_text

        class _Result:
            route = "conversation"
            sub_queries: ClassVar[list[str]] = []

        return _Result()


class _RewriteLLM:
    def __init__(self, rewritten: str, stream_response: str) -> None:
        self.rewritten = rewritten
        self.stream_response = stream_response
        self.generate_calls: list[object] = []
        self.stream_calls: list[object] = []

    async def generate(self, messages, model=None) -> str:
        self.generate_calls.append(messages)
        return self.rewritten

    async def generate_stream(self, messages):
        self.stream_calls.append(messages)
        yield self.stream_response


def _read_event(redis: _FakeRedis, index: int) -> dict[str, object]:
    return json.loads(redis.published[index][1])


def test_query_pipeline_prompts_require_markdown_safe_segments() -> None:
    from app.application.query_pipeline.query_pipeline import (
        AGGREGATION_SYSTEM_PROMPT,
        COMPARISON_SYSTEM_PROMPT,
        CONVERSATION_SYSTEM_PROMPT,
        MULTI_HOP_SYSTEM_PROMPT,
        SIMPLE_SYSTEM_PROMPT,
    )

    for prompt in (
        SIMPLE_SYSTEM_PROMPT,
        MULTI_HOP_SYSTEM_PROMPT,
        COMPARISON_SYSTEM_PROMPT,
        AGGREGATION_SYSTEM_PROMPT,
        CONVERSATION_SYSTEM_PROMPT,
    ):
        assert "proper capitalization and punctuation" in prompt
        assert "Never split a Markdown construct across objects" in prompt


def test_query_pipeline_preserves_markdown_block_boundaries_when_joining_segments() -> (
    None
):
    from app.application.query_pipeline.json_stream_parser import join_segment_texts

    segments = [
        "## Figure 2 Explanation",
        "| Embedding Type | Purpose | Example |\n|---|---|---|\n| Token | Captures lexical semantics | $E_{token}$ |\n",
        "**Figure 2:** The input embeddings are summed.",
        "For each token, the representation is denoted as $E_i$.",
        "$$E_i = E_{token} + E_{segment} + E_{position}$$",
        "1. Tokenize the sentence.",
        "2. Add a segment embedding.",
        "```python\nE[i] = token_emb[i] + segment_emb[i]\n```",
    ]

    assert join_segment_texts(segments) == (
        "## Figure 2 Explanation\n\n"
        "| Embedding Type | Purpose | Example |\n"
        "|---|---|---|\n"
        "| Token | Captures lexical semantics | $E_{token}$ |\n\n"
        "**Figure 2:** The input embeddings are summed. "
        "For each token, the representation is denoted as $E_i$.\n\n"
        "$$E_i = E_{token} + E_{segment} + E_{position}$$\n\n"
        "1. Tokenize the sentence.\n"
        "2. Add a segment embedding.\n\n"
        "```python\nE[i] = token_emb[i] + segment_emb[i]\n```"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["comparison", "aggregation"])
async def test_parallel_routes_isolate_database_sessions(route: str) -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.application.query_pipeline.retrieval import (
        EvidenceRetriever,
        RetrievalOutcome,
    )

    class RecordingRetriever(EvidenceRetriever):
        def __init__(self) -> None:
            super().__init__()
            self.retrieval_sessions: list[object] = []

        async def retrieve(self, session, query_text, **kwargs) -> RetrievalOutcome:
            self.retrieval_sessions.append(session)
            return {"evidence_ids": [], "candidates": [], "metadata": {}}

    class RecordingPipeline(QueryPipeline):
        def __init__(self, session_factory) -> None:
            super().__init__(session_factory=session_factory, redis=_FakeRedis())
            self._retriever = RecordingRetriever()

    session_factory = _TokenSessionFactory()
    pipeline = RecordingPipeline(session_factory)
    main_session = object()
    message = cast(Message, type("MessageStub", (), {"id": uuid.uuid4()})())
    await pipeline._run_multi_query_route(
        main_session,
        message,
        "Compare BERT and transformers",
        None,
        ["BERT", "transformers"],
        route=cast(Any, route),
        owner_id="test-owner",
    )

    retriever = cast(RecordingRetriever, pipeline._retriever)
    assert len(retriever.retrieval_sessions) == 2
    assert len({id(session) for session in retriever.retrieval_sessions}) == 2
    assert main_session not in retriever.retrieval_sessions


@pytest.mark.asyncio
async def test_retrieval_rejects_qdrant_points_not_current_in_postgres() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    allowed_id = uuid.uuid4()
    stale_id = uuid.uuid4()
    session = SimpleNamespace(
        execute=lambda _statement: None,
    )

    async def execute(_statement):
        return _FakeExecuteResult([allowed_id])

    session.execute = execute
    pipeline = QueryPipeline(session_factory=None, redis=_FakeRedis())
    points = [
        SimpleNamespace(payload={"evidence_id": str(allowed_id)}),
        SimpleNamespace(payload={"evidence_id": str(stale_id)}),
    ]

    filtered = await pipeline._retriever.filter_retrievable_points(
        session, points, owner_id="demo-owner"
    )

    assert filtered == [points[0]]


@pytest.mark.asyncio
async def test_retrieval_scopes_qdrant_and_postgres_candidates_to_owner() -> None:
    from app.application.query_pipeline.retrieval import EvidenceRetriever

    owner_id = "owner-123"
    owned_evidence, foreign_evidence = _make_rerank_evidence(2)

    class Embedding:
        async def embed_texts_async(self, _texts):
            return [[0.1, 0.2]]

    class Qdrant:
        query_owner = None

        async def hybrid_search(self, *, owner_id, **_kwargs):
            self.query_owner = owner_id
            return [
                SimpleNamespace(payload={"evidence_id": str(owned_evidence.id)}),
                SimpleNamespace(payload={"evidence_id": str(foreign_evidence.id)}),
            ]

    qdrant = Qdrant()
    session = _RerankSession(
        [owned_evidence, foreign_evidence],
        evidence_owners={
            owned_evidence.id: owner_id,
            foreign_evidence.id: "other-owner",
        },
    )
    retriever = EvidenceRetriever(embedding_client=Embedding(), qdrant_store=qdrant)

    outcome = await retriever.retrieve(
        session, "query", owner_id=owner_id, rerank=False
    )

    assert qdrant.query_owner == owner_id
    assert outcome["evidence_ids"] == [owned_evidence.id]


@pytest.mark.asyncio
async def test_query_pipeline_run_marks_running_then_completed_and_publishes_events() -> (
    None
):
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    redis = _FakeRedis()

    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
    )

    await pipeline.run(assistant_message.id)

    assert session.committed_statuses == ["running", "running", "completed"]
    assert assistant_message.status == "completed"
    assert assistant_message.completed_at is not None

    channel = f"message:{assistant_message.id}:events"
    assert [published_channel for published_channel, _ in redis.published] == [
        channel,
        channel,
        channel,
    ]

    first = _read_event(redis, 0)
    assert first["event"] == "route_selected"
    assert first["data"] == {"route": "simple", "sub_queries": []}

    second = _read_event(redis, 1)
    assert second["event"] == "content_parts"

    third = _read_event(redis, 2)
    assert third["event"] == "done"
    assert third["data"] == {
        "thread_id": str(thread.id),
        "message_id": str(assistant_message.id),
        "content_parts": [],
        "error": False,
    }


@pytest.mark.asyncio
async def test_completed_message_replay_does_not_run_query_again() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    thread, user_message, assistant_message = _make_thread_messages()
    assistant_message.status = "completed"
    assistant_message.completed_at = datetime.now(UTC)
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    redis = _FakeRedis()
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
    )

    await pipeline.run(assistant_message.id)

    assert assistant_message.status == "completed"
    assert session.committed_statuses == []
    assert redis.published == []


@pytest.mark.asyncio
async def test_query_pipeline_answers_conversation_route_from_thread_memory() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    thread = Thread(
        owner_id="demo-owner",
        title="What is BERT",
        summary="Earlier the user asked about BERT.",
    )
    thread.id = uuid.uuid4()
    thread.created_at = datetime.now(UTC)
    thread.updated_at = thread.created_at

    prior_user = Message(
        thread_id=thread.id,
        position=0,
        role="user",
        content_text="What is BERT?",
        status="completed",
        sub_queries=[],
    )
    prior_user.id = uuid.uuid4()
    prior_user.created_at = thread.created_at
    prior_user.updated_at = thread.updated_at

    user_message = Message(
        thread_id=thread.id,
        position=2,
        role="user",
        content_text="What was my last question?",
        status="completed",
        sub_queries=[],
    )
    user_message.id = uuid.uuid4()
    user_message.created_at = thread.created_at
    user_message.updated_at = thread.updated_at

    assistant_message = Message(
        thread_id=thread.id,
        reply_to_message_id=user_message.id,
        position=3,
        role="assistant",
        content_text="",
        status="pending",
        sub_queries=[],
    )
    assistant_message.id = uuid.uuid4()
    assistant_message.created_at = thread.created_at
    assistant_message.updated_at = thread.updated_at

    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    session.execute_values = [(prior_user.role, prior_user.content_text, None)]
    redis = _FakeRedis()
    llm = _FakeStreamingLLM(
        '[{"text":"Your last question was \\"What is BERT?\\".","evidence_ids":[]}]'
    )

    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
        llm_client=llm,
        arag_router=_FakeConversationRouter(),
    )

    await pipeline.run(assistant_message.id)

    route_event = _read_event(redis, 0)
    assert route_event["data"] == {"route": "conversation", "sub_queries": []}

    done_event = _read_event(redis, -1)
    done_data = cast(dict[str, object], done_event["data"])
    assert done_event["event"] == "done"
    assert done_data["error"] is False
    assert done_data["full_text"] == 'Your last question was "What is BERT?".'
    assert llm.stream_calls[0][0]["content"].startswith(
        "Answer the user's question using ONLY the provided conversation history"
    )


@pytest.mark.asyncio
async def test_query_pipeline_rolls_back_before_marking_failed() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread,
        user_message,
        _FragileAssistantMessage(assistant_message),  # type: ignore[arg-type]
    )
    session.fail_commit_at = 2
    session.expire_identity_after_rollback = True
    redis = _FakeRedis()

    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
    )

    with pytest.raises(StaleDataError):
        await pipeline.run(assistant_message.id)

    assert session.rollback_calls == 1
    assert session.committed_statuses == ["running", "failed"]
    assert assistant_message.status == "failed"

    done_event = _read_event(redis, -1)
    done_data = cast(dict[str, object], done_event["data"])
    assert done_event["event"] == "done"
    assert done_data["error"] is True
    assert done_data["error_message"] == CLIENT_ERROR_MESSAGE


class _FakeExecuteResult:
    def __init__(self, values, rowcount: int = 1):
        self._values = values
        self.rowcount = rowcount

    def scalars(self):
        return self

    def __iter__(self):
        return iter(self._values)


@pytest.mark.asyncio
async def test_query_pipeline_routes_on_raw_query_despite_rewrite() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    raw_query = "What limitation did unidirectional language models have?"
    rewritten_query = (
        "unidirectional models only see one direction so they miss context"
    )

    thread = Thread(
        owner_id="demo-owner",
        title="BERT",
        summary="User has been asking about BERT pre-training.",
    )
    thread.id = uuid.uuid4()
    thread.created_at = datetime.now(UTC)
    thread.updated_at = thread.created_at

    user_message = Message(
        thread_id=thread.id,
        position=1,
        role="user",
        content_text=raw_query,
        status="completed",
        sub_queries=[],
    )
    user_message.id = uuid.uuid4()
    user_message.created_at = thread.created_at
    user_message.updated_at = thread.updated_at

    assistant_message = Message(
        thread_id=thread.id,
        reply_to_message_id=user_message.id,
        position=2,
        role="assistant",
        content_text="",
        status="pending",
        sub_queries=[],
    )
    assistant_message.id = uuid.uuid4()
    assistant_message.created_at = thread.created_at
    assistant_message.updated_at = thread.updated_at

    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    redis = _FakeRedis()
    router = _RecordingRouter()
    llm = _RewriteLLM(
        rewritten=rewritten_query,
        stream_response='[{"text":"answer.","evidence_ids":[]}]',
    )

    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
        llm_client=llm,
        arag_router=router,
    )

    await pipeline.run(assistant_message.id)

    assert llm.generate_calls, "rewrite step should have run"
    assert router.captured_query == raw_query
    assert router.captured_query != rewritten_query

    route_event = _read_event(redis, 0)
    assert route_event["data"] == {"route": "conversation", "sub_queries": []}


class _FakeEmbeddingClient:
    def __init__(self, vector: list[float] | None = None) -> None:
        self.vector = vector or [1.0, 0.0]
        self.calls: list[list[str]] = []

    async def embed_texts_async(self, texts):
        self.calls.append(list(texts))
        return [list(self.vector) for _ in texts]


class _FakeQdrantStore:
    def __init__(self, points) -> None:
        self.points = points
        self.calls: list[dict[str, object]] = []

    async def hybrid_search(
        self,
        *,
        query_text,
        owner_id,
        dense_vector,
        dense_limit,
        sparse_limit,
        fused_limit,
    ):
        self.calls.append(
            {"query_text": query_text, "dense_vector": list(dense_vector)}
        )
        return list(self.points)


class _FakeRerankClient:
    def __init__(self, results, *, error: Exception | None = None) -> None:
        self.results = results
        self.error = error
        self.calls: list[dict[str, object]] = []

    async def rerank(self, *, query, documents, top_n):
        self.calls.append(
            {"query": query, "documents": list(documents), "top_n": top_n}
        )
        if self.error is not None:
            raise self.error
        return [
            SimpleNamespace(index=item["index"], relevance_score=item["score"])
            for item in self.results
        ]


def _extract_owner_and_ids(statement) -> tuple[str | None, set[uuid.UUID]]:
    params = statement.compile().params
    owner_id = next(
        (str(value) for key, value in params.items() if key.startswith("owner_id")),
        None,
    )
    ids: set[uuid.UUID] = set()
    for value in params.values():
        if isinstance(value, uuid.UUID):
            ids.add(value)
        elif isinstance(value, (list, tuple, set)):
            ids.update(item for item in value if isinstance(item, uuid.UUID))
    return owner_id, ids


class _RerankSession:
    def __init__(
        self,
        evidence,
        *,
        allowed_ids=None,
        evidence_owners: dict[uuid.UUID, str] | None = None,
    ) -> None:
        self.rows = list(evidence)
        self.by_id = {row.id: row for row in evidence}
        self.allowed_ids = set(self.by_id) if allowed_ids is None else set(allowed_ids)
        self.evidence_owners = evidence_owners
        self.added: list[object] = []
        self.get_calls: list[uuid.UUID] = []

    def _matches_owner(self, evidence_id: uuid.UUID, owner_id: str | None) -> bool:
        if self.evidence_owners is None:
            return True
        if owner_id is None:
            return False
        return self.evidence_owners.get(evidence_id) == owner_id

    async def scalars(self, statement):
        entity = statement.column_descriptions[0].get("entity")
        if entity is Evidence:
            owner_id, requested_ids = _extract_owner_and_ids(statement)
            return [
                row
                for row in self.rows
                if (not requested_ids or row.id in requested_ids)
                and self._matches_owner(row.id, owner_id)
            ]
        return []

    async def execute(self, statement):
        owner_id, requested_ids = _extract_owner_and_ids(statement)
        selected = getattr(statement, "selected_columns", ())
        is_evidence_id_query = statement.column_descriptions[0].get(
            "entity"
        ) is Evidence or (len(selected) == 1 and next(iter(selected)).name == "id")
        if is_evidence_id_query:
            return _FakeExecuteResult(
                [
                    eid
                    for eid in self.allowed_ids
                    if (not requested_ids or eid in requested_ids)
                    and self._matches_owner(eid, owner_id)
                ]
            )
        return _FakeExecuteResult([])

    async def get(self, model, object_id):
        if model is Evidence:
            self.get_calls.append(object_id)
            return self.by_id.get(object_id)
        return None

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


def _make_rerank_evidence(count: int = 3) -> list[Evidence]:
    document = Document(title="Test Document")
    document.id = uuid.uuid4()
    return [
        Evidence(
            id=uuid.uuid4(),
            document_id=document.id,
            document=document,
            content=f"evidence {i}",
            page=i + 1,
            extra={},
        )
        for i in range(count)
    ]


def _make_rerank_points(evidence) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(payload={"evidence_id": str(row.id)}, score=float(i))
        for i, row in enumerate(evidence)
    ]


def _staged_candidates(
    session: _RerankSession, stage: str
) -> list[MessageEvidenceCandidate]:
    return [
        cast(MessageEvidenceCandidate, obj)
        for obj in session.added
        if getattr(obj, "stage", None) == stage
    ]


async def _boost_second_evidence(monkeypatch, evidence) -> None:
    import app.application.query_pipeline.retrieval as retrieval_module
    from app.application.query_pipeline.erm import ErmAdjustment

    boosted_id = evidence[2].id

    async def fake_load(session, *, query_embedding, evidence_ids, owner_id):
        assert query_embedding == [1.0, 0.0]
        assert owner_id == "test-owner"
        return {boosted_id: ErmAdjustment(multiplier=1.5, state="boost")}

    monkeypatch.setattr(retrieval_module, "load_erm_adjustments", fake_load)


@pytest.mark.asyncio
async def test_simple_route_rerank_metadata_and_staged_candidates(monkeypatch) -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    evidence = _make_rerank_evidence()
    await _boost_second_evidence(monkeypatch, evidence)
    session = _RerankSession(evidence)
    rerank = _FakeRerankClient(
        [
            {"index": 0, "score": 0.9},
            {"index": 1, "score": 0.8},
            {"index": 2, "score": 0.7},
        ]
    )
    llm = _FakeStreamingLLM('[{"text":"answer.","evidence_ids":[]}]')
    redis = _FakeRedis()
    pipeline = QueryPipeline(
        session_factory=None,
        redis=redis,
        embedding_client=_FakeEmbeddingClient(),
        qdrant_store=_FakeQdrantStore(_make_rerank_points(evidence)),
        rerank_client=rerank,
        llm_client=llm,
    )
    message = cast(Message, SimpleNamespace(id=uuid.uuid4()))

    payload = await pipeline._run_simple_route(
        session, message, "query text", owner_id="test-owner"
    )

    assert payload is not None
    evidence_payloads = cast(list[dict[str, object]], payload["evidence"])
    assert [str(item["id"]) for item in evidence_payloads] == [
        str(evidence[2].id),
        str(evidence[0].id),
        str(evidence[1].id),
    ]
    assert evidence_payloads[0]["erm_multiplier"] == 1.5
    assert evidence_payloads[0]["erm_state"] == "boost"
    assert evidence_payloads[1]["erm_state"] is None
    assert evidence_payloads[1]["erm_multiplier"] is None

    assert rerank.calls == [
        {
            "query": "query text",
            "documents": [row.content for row in evidence],
            "top_n": 5,
        }
    ]
    assert len(_staged_candidates(session, "fused")) == 3
    reranked = _staged_candidates(session, "reranked")
    selected = _staged_candidates(session, "selected")
    assert [str(row.evidence_id) for row in reranked] == [
        str(evidence[2].id),
        str(evidence[0].id),
        str(evidence[1].id),
    ]
    assert [row.score for row in reranked] == pytest.approx([1.05, 0.9, 0.8])
    assert reranked[0].extra == {"erm_multiplier": 1.5, "erm_state": "boost"}
    assert reranked[1].extra == {}
    assert [str(row.evidence_id) for row in selected] == [
        str(evidence[2].id),
        str(evidence[0].id),
        str(evidence[1].id),
    ]

    steps = [
        str(event["data"])
        for _, event_text in redis.published
        for event in [json.loads(event_text)]
        if event["event"] == "content_parts"
    ]
    assert any("Reranking top-20 candidates via Cohere..." in step for step in steps)
    rerank_index = next(
        i
        for i, step in enumerate(steps)
        if "Reranking top-20 candidates via Cohere..." in step
    )
    generate_index = next(
        i for i, step in enumerate(steps) if "Generating Answer..." in step
    )
    assert rerank_index < generate_index


@pytest.mark.asyncio
async def test_simple_route_rerank_fallback_keeps_original_order_without_metadata(
    monkeypatch,
) -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    evidence = _make_rerank_evidence()
    session = _RerankSession(evidence)
    rerank = _FakeRerankClient([], error=httpx.TimeoutException("slow reranker"))
    llm = _FakeStreamingLLM('[{"text":"answer.","evidence_ids":[]}]')
    redis = _FakeRedis()
    pipeline = QueryPipeline(
        session_factory=None,
        redis=redis,
        embedding_client=_FakeEmbeddingClient(),
        qdrant_store=_FakeQdrantStore(_make_rerank_points(evidence)),
        rerank_client=rerank,
        llm_client=llm,
    )
    message = cast(Message, SimpleNamespace(id=uuid.uuid4()))

    payload = await pipeline._run_simple_route(
        session, message, "query text", owner_id="test-owner"
    )

    assert payload is not None
    evidence_payloads = cast(list[dict[str, object]], payload["evidence"])
    assert [str(item["id"]) for item in evidence_payloads] == [
        str(row.id) for row in evidence
    ]
    assert all(
        item["erm_state"] is None and item["erm_multiplier"] is None
        for item in evidence_payloads
    )
    assert _staged_candidates(session, "reranked") == []
    assert _staged_candidates(session, "selected") == []
    assert any(
        "Reranking top-20 candidates via Cohere..." in str(json.loads(text)["data"])
        for _, text in redis.published
    )


@pytest.mark.asyncio
async def test_retrieve_evidence_returns_explicit_metadata_after_erm(
    monkeypatch,
) -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    evidence = _make_rerank_evidence()
    await _boost_second_evidence(monkeypatch, evidence)
    rerank = _FakeRerankClient(
        [
            {"index": 0, "score": 0.9},
            {"index": 1, "score": 0.8},
            {"index": 2, "score": 0.7},
        ]
    )
    pipeline = QueryPipeline(
        session_factory=None,
        redis=_FakeRedis(),
        embedding_client=_FakeEmbeddingClient(),
        qdrant_store=_FakeQdrantStore(_make_rerank_points(evidence)),
        rerank_client=rerank,
    )
    session = _RerankSession(evidence)

    outcome = await pipeline._retriever.retrieve(
        session,
        "retrieval query",
        owner_id="test-owner",
        rerank_query="rerank query",
        top_n=2,
    )
    ids = outcome["evidence_ids"]
    candidates = outcome["candidates"]
    metadata = outcome["metadata"]

    assert ids == [evidence[2].id, evidence[0].id]
    assert rerank.calls[0]["query"] == "rerank query"
    assert rerank.calls[0]["top_n"] == 2
    assert [candidate["evidence_id"] for candidate in candidates] == [
        str(evidence[2].id),
        str(evidence[0].id),
    ]
    assert metadata == {evidence[2].id: {"erm_multiplier": 1.5, "erm_state": "boost"}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expect_raise"),
    [
        (httpx.TimeoutException("slow reranker"), False),
        (
            httpx.HTTPStatusError(
                "unauthorized",
                request=httpx.Request("POST", "https://example.test/rerank"),
                response=httpx.Response(401),
            ),
            True,
        ),
    ],
)
async def test_retrieve_evidence_rerank_error_paths(error, expect_raise) -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    evidence = _make_rerank_evidence()
    rerank = _FakeRerankClient([], error=error)
    pipeline = QueryPipeline(
        session_factory=None,
        redis=_FakeRedis(),
        embedding_client=_FakeEmbeddingClient(),
        qdrant_store=_FakeQdrantStore(_make_rerank_points(evidence)),
        rerank_client=rerank,
    )
    session = _RerankSession(evidence)

    if expect_raise:
        with pytest.raises(httpx.HTTPStatusError):
            await pipeline._retriever.retrieve(
                session, "query", owner_id="test-owner", top_n=2
            )
        return

    outcome = await pipeline._retriever.retrieve(
        session, "query", owner_id="test-owner", top_n=2
    )
    ids = outcome["evidence_ids"]
    candidates = outcome["candidates"]
    metadata = outcome["metadata"]
    assert ids == [evidence[0].id, evidence[1].id]
    assert [candidate["evidence_id"] for candidate in candidates] == [
        str(evidence[0].id),
        str(evidence[1].id),
    ]
    assert metadata == {}


@pytest.mark.asyncio
async def test_rerank_evidence_ids_returns_explicit_metadata(monkeypatch) -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    evidence = _make_rerank_evidence()
    await _boost_second_evidence(monkeypatch, evidence)
    rerank = _FakeRerankClient(
        [
            {"index": 0, "score": 0.9},
            {"index": 1, "score": 0.8},
            {"index": 2, "score": 0.7},
        ]
    )
    embedding = _FakeEmbeddingClient()
    pipeline = QueryPipeline(
        session_factory=None,
        redis=_FakeRedis(),
        embedding_client=embedding,
        rerank_client=rerank,
    )
    session = _RerankSession(evidence)

    outcome = await pipeline._retriever.rerank_evidence_ids(
        session,
        "query text",
        [row.id for row in evidence],
        top_n=2,
        owner_id="test-owner",
    )
    ids = outcome["evidence_ids"]
    candidates = outcome["candidates"]
    metadata = outcome["metadata"]

    assert ids == [evidence[2].id, evidence[0].id]
    assert rerank.calls[0]["query"] == "query text"
    assert rerank.calls[0]["top_n"] == 2
    assert embedding.calls == [["query text"]]
    assert [candidate["evidence_id"] for candidate in candidates] == [
        str(evidence[2].id),
        str(evidence[0].id),
    ]
    assert metadata == {evidence[2].id: {"erm_multiplier": 1.5, "erm_state": "boost"}}


@pytest.mark.asyncio
async def test_rerank_evidence_ids_fallback_keeps_candidates_without_metadata() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    evidence = _make_rerank_evidence()
    rerank = _FakeRerankClient([], error=httpx.TimeoutException("slow reranker"))
    pipeline = QueryPipeline(
        session_factory=None,
        redis=_FakeRedis(),
        embedding_client=_FakeEmbeddingClient(),
        rerank_client=rerank,
    )
    session = _RerankSession(evidence)

    outcome = await pipeline._retriever.rerank_evidence_ids(
        session,
        "query text",
        [row.id for row in evidence],
        top_n=2,
        owner_id="test-owner",
    )
    ids = outcome["evidence_ids"]
    candidates = outcome["candidates"]
    metadata = outcome["metadata"]

    assert ids == [evidence[0].id, evidence[1].id]
    assert [candidate["evidence_id"] for candidate in candidates] == [
        str(evidence[0].id),
        str(evidence[1].id),
    ]
    assert metadata == {}


@pytest.mark.asyncio
async def test_retrieval_paths_without_rerank_client() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    evidence = _make_rerank_evidence()
    pipeline = QueryPipeline(
        session_factory=None,
        redis=_FakeRedis(),
        embedding_client=_FakeEmbeddingClient(),
        qdrant_store=_FakeQdrantStore(_make_rerank_points(evidence)),
    )
    session = _RerankSession(evidence)

    outcome = await pipeline._retriever.retrieve(
        session, "query", owner_id="test-owner", top_n=2
    )
    assert outcome["evidence_ids"] == [evidence[0].id, evidence[1].id]
    assert len(outcome["candidates"]) == 2
    assert outcome["metadata"] == {}

    reranked = await pipeline._retriever.rerank_evidence_ids(
        session,
        "query",
        [row.id for row in evidence],
        top_n=2,
        owner_id="test-owner",
    )
    assert reranked["evidence_ids"] == [evidence[0].id, evidence[1].id]
    assert reranked["candidates"] == []
    assert reranked["metadata"] == {}


@pytest.mark.asyncio
async def test_simple_route_never_reuses_stale_erm_metadata(monkeypatch) -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    evidence = _make_rerank_evidence()
    await _boost_second_evidence(monkeypatch, evidence)
    first_session = _RerankSession(evidence)
    pipeline = QueryPipeline(
        session_factory=None,
        redis=_FakeRedis(),
        embedding_client=_FakeEmbeddingClient(),
        qdrant_store=_FakeQdrantStore(_make_rerank_points(evidence)),
        rerank_client=_FakeRerankClient(
            [
                {"index": 0, "score": 0.9},
                {"index": 1, "score": 0.8},
                {"index": 2, "score": 0.7},
            ]
        ),
        llm_client=_FakeStreamingLLM('[{"text":"answer.","evidence_ids":[]}]'),
    )
    message = cast(Message, SimpleNamespace(id=uuid.uuid4()))

    first_payload = await pipeline._run_simple_route(
        first_session, message, "query text", owner_id="test-owner"
    )
    assert first_payload is not None
    first_evidence = cast(list[dict[str, object]], first_payload["evidence"])
    assert first_evidence[0].get("erm_state") == "boost"

    pipeline._retriever._rerank_client = None
    second_session = _RerankSession(evidence)
    second_payload = await pipeline._run_simple_route(
        second_session, message, "query text", owner_id="test-owner"
    )

    assert second_payload is not None
    second_evidence = cast(list[dict[str, object]], second_payload["evidence"])
    assert all(
        item["erm_state"] is None and item["erm_multiplier"] is None
        for item in second_evidence
    )
    assert _staged_candidates(second_session, "reranked") == []


@pytest.mark.asyncio
async def test_retriever_search_uses_fixed_hybrid_search_limits() -> None:
    from app.application.query_pipeline.retrieval import EvidenceRetriever

    class _LimitsRecordingQdrant:
        def __init__(self) -> None:
            self.limits: tuple[int, int, int] | None = None

        async def hybrid_search(
            self,
            *,
            query_text,
            owner_id,
            dense_vector,
            dense_limit,
            sparse_limit,
            fused_limit,
        ):
            self.limits = (dense_limit, sparse_limit, fused_limit)
            return []

    store = _LimitsRecordingQdrant()
    retriever = EvidenceRetriever(
        embedding_client=_FakeEmbeddingClient(),
        qdrant_store=store,
    )

    results, vector = await retriever.search("query", owner_id="test-owner")

    assert results == []
    assert vector == [1.0, 0.0]
    assert store.limits == (20, 20, 20)


@pytest.mark.asyncio
async def test_retriever_without_clients_returns_empty_outcome() -> None:
    from app.application.query_pipeline.retrieval import EvidenceRetriever

    outcome = await EvidenceRetriever().retrieve(
        object(), "query", owner_id="test-owner"
    )

    assert outcome == {"evidence_ids": [], "candidates": [], "metadata": {}}


@pytest.mark.asyncio
async def test_retriever_rerank_fused_returns_ranked_results_without_staging(
    monkeypatch,
) -> None:
    from app.application.query_pipeline.retrieval import EvidenceRetriever

    evidence = _make_rerank_evidence()
    await _boost_second_evidence(monkeypatch, evidence)
    session = _RerankSession(evidence)
    retriever = EvidenceRetriever(
        rerank_client=_FakeRerankClient(
            [
                {"index": 0, "score": 0.9},
                {"index": 1, "score": 0.8},
                {"index": 2, "score": 0.7},
            ]
        ),
    )

    outcome = await retriever.rerank_fused(
        session,
        query_text="query text",
        query_embedding=[1.0, 0.0],
        fused_points=_make_rerank_points(evidence),
        owner_id="test-owner",
    )

    assert [str(item) for item in outcome["evidence_ids"]] == [
        str(evidence[2].id),
        str(evidence[0].id),
        str(evidence[1].id),
    ]
    assert [row["score"] for row in outcome["ranked"]] == pytest.approx(
        [1.05, 0.9, 0.8]
    )
    assert outcome["metadata"] == {
        evidence[2].id: {"erm_multiplier": 1.5, "erm_state": "boost"}
    }
    assert session.added == []


class _FailingStreamLLM:
    """Streams a partial answer, then drops the connection before finishing."""

    def __init__(self, chunk: str, error: Exception) -> None:
        self.chunk = chunk
        self.error = error
        self.stream_calls: list[object] = []

    async def generate(self, messages, model=None) -> str:
        return "standalone query"

    async def generate_stream(self, messages):
        self.stream_calls.append(messages)
        yield self.chunk
        raise self.error


class _SlowStreamingLLM:
    """Streams chunks slowly enough for the lease heartbeat to run."""

    def __init__(self, chunks: list[str], delay: float = 0.03) -> None:
        self.chunks = chunks
        self.delay = delay

    async def generate(self, messages, model=None) -> str:
        return "standalone query"

    async def generate_stream(self, messages):
        for chunk in self.chunks:
            await asyncio.sleep(self.delay)
            yield chunk


@pytest.mark.asyncio
async def test_stream_failure_marks_failed_and_publishes_error_done() -> None:
    """A dropped answer stream must reach the client as a failed turn, not a
    completed one that happens to contain partial text."""
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    redis = _FakeRedis()
    stream_error = httpx.ReadError("upstream stream dropped")
    llm = _FailingStreamLLM('[{"text":"Partial', stream_error)
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
        llm_client=llm,
        arag_router=_FakeConversationRouter(),
    )

    with pytest.raises(httpx.ReadError) as raised:
        await pipeline.run(assistant_message.id)

    assert raised.value is stream_error
    assert assistant_message.status == "failed"
    assert assistant_message.error_message == CLIENT_ERROR_MESSAGE
    assert "completed" not in session.committed_statuses
    assert session.committed_statuses[-1] == "failed"
    assert not any(isinstance(obj, Answer) for obj in session.added_objects)

    done_events = [
        _read_event(redis, index)
        for index in range(len(redis.published))
        if _read_event(redis, index)["event"] == "done"
    ]
    assert len(done_events) == 1
    done_data = cast(dict[str, object], done_events[0]["data"])
    assert done_data["error"] is True
    assert done_data["error_message"] == CLIENT_ERROR_MESSAGE
    assert done_data["content_parts"] == []
    assert done_data["message_id"] == str(assistant_message.id)

    assert any(
        event["event"] == "content_parts" and "Partial" in str(event["data"])
        for event in (
            _read_event(redis, index) for index in range(len(redis.published))
        )
    )


@pytest.mark.asyncio
async def test_non_final_durable_attempt_keeps_message_running_and_resets_content() -> (
    None
):
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    redis = _FakeRedis()
    llm = _FailingStreamLLM('[{"text":"Partial', httpx.ReadError("dropped"))
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
        llm_client=llm,
        arag_router=_FakeConversationRouter(),
    )
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC),
        max_attempts=3,
        lease_seconds=60,
    )

    with pytest.raises(httpx.ReadError):
        await pipeline.run(assistant_message.id, lease=lease)

    assert assistant_message.status != "failed"
    assert "failed" not in session.committed_statuses
    events = [_read_event(redis, index) for index in range(len(redis.published))]
    assert not [event for event in events if event["event"] == "done"]
    content_events = [
        cast(dict[str, object], event["data"])["parts"]
        for event in events
        if event["event"] == "content_parts"
    ]
    assert content_events[-2:] == [
        [{"type": "reasoning", "text": "Previous attempt failed. Retrying (2 of 3)."}],
        [],
    ]


@pytest.mark.asyncio
async def test_final_durable_attempt_marks_failed_and_publishes_error_done() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    redis = _FakeRedis()
    llm = _FailingStreamLLM('[{"text":"Partial', httpx.ReadError("dropped"))
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
        llm_client=llm,
        arag_router=_FakeConversationRouter(),
    )
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=3,
        lease_until=datetime.now(UTC),
        max_attempts=3,
        lease_seconds=60,
    )

    with pytest.raises(httpx.ReadError):
        await pipeline.run(assistant_message.id, lease=lease)

    assert assistant_message.status == "failed"
    assert assistant_message.error_message == CLIENT_ERROR_MESSAGE
    events = [_read_event(redis, index) for index in range(len(redis.published))]
    done_events = [event for event in events if event["event"] == "done"]
    assert len(done_events) == 1
    done_data = cast(dict[str, object], done_events[0]["data"])
    assert done_data["error"] is True
    assert done_data["error_message"] == CLIENT_ERROR_MESSAGE


@pytest.mark.asyncio
async def test_superseded_attempt_cannot_publish_terminal_failure() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease, StaleJobAttemptError

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    session.renew_rowcount = 0
    redis = _FakeRedis()
    llm = _FailingStreamLLM('[{"text":"Partial', httpx.ReadError("dropped"))
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
        llm_client=llm,
        arag_router=_FakeConversationRouter(),
    )
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=3,
        lease_until=datetime.now(UTC),
        max_attempts=3,
        lease_seconds=60,
    )

    with pytest.raises(StaleJobAttemptError):
        await pipeline.run(assistant_message.id, lease=lease)

    assert assistant_message.status != "failed"
    events = [_read_event(redis, index) for index in range(len(redis.published))]
    assert not [event for event in events if event["event"] == "done"]


@pytest.mark.asyncio
async def test_non_retryable_error_is_terminal_on_a_non_final_attempt() -> None:
    from app.application.query_pipeline.errors import NonRetryablePipelineError
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    redis = _FakeRedis()
    llm = _FailingStreamLLM(
        '[{"text":"Partial', NonRetryablePipelineError("bad model output")
    )
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
        llm_client=llm,
        arag_router=_FakeConversationRouter(),
    )
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC),
        max_attempts=3,
        lease_seconds=60,
    )

    with pytest.raises(NonRetryablePipelineError):
        await pipeline.run(assistant_message.id, lease=lease)

    assert assistant_message.status == "failed"
    events = [_read_event(redis, index) for index in range(len(redis.published))]
    done_events = [event for event in events if event["event"] == "done"]
    assert len(done_events) == 1
    done_data = cast(dict[str, object], done_events[0]["data"])
    assert done_data["error"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["reply_to", "user_message"])
async def test_early_validation_failure_marks_message_failed_and_publishes_error_done(
    missing: str,
) -> None:
    """Validation before the answering phase must still reach a terminal state."""
    from app.application.query_pipeline.errors import NonRetryablePipelineError
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    thread, user_message, assistant_message = _make_thread_messages()
    if missing == "reply_to":
        assistant_message.reply_to_message_id = None
    else:
        assistant_message.reply_to_message_id = uuid.uuid4()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    redis = _FakeRedis()
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
    )

    with pytest.raises(NonRetryablePipelineError):
        await pipeline.run(assistant_message.id)

    assert assistant_message.status == "failed"
    assert assistant_message.error_message == CLIENT_ERROR_MESSAGE
    events = [_read_event(redis, index) for index in range(len(redis.published))]
    done_events = [event for event in events if event["event"] == "done"]
    assert len(done_events) == 1
    done_data = cast(dict[str, object], done_events[0]["data"])
    assert done_data["error"] is True
    assert done_data["message_id"] == str(assistant_message.id)


@pytest.mark.asyncio
async def test_long_running_attempt_renews_its_lease(monkeypatch) -> None:
    from app.application.query_pipeline import query_pipeline as query_pipeline_module
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease

    monkeypatch.setattr(query_pipeline_module, "HEARTBEAT_MIN_INTERVAL_S", 0.01)
    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    llm = _SlowStreamingLLM(['[{"text":"Hello "},', '{"text":"world."}]'], delay=0.04)
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=_FakeRedis(),
        llm_client=llm,
        arag_router=_FakeConversationRouter(),
    )
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC) + timedelta(seconds=0.12),
        max_attempts=3,
        lease_seconds=60,
    )

    await pipeline.run(assistant_message.id, lease=lease)

    assert assistant_message.status == "completed"
    assert session.renew_calls >= 1


@pytest.mark.asyncio
async def test_lease_less_run_ignores_a_previous_attempts_lease_loss() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=_FakeRedis(),
        llm_client=_FakeStreamingLLM('[{"text":"Hello world."}]'),
        arag_router=_FakeConversationRouter(),
    )
    pipeline._lease_lost.set()

    await pipeline.run(assistant_message.id)

    assert assistant_message.status == "completed"


@pytest.mark.asyncio
async def test_lease_renewal_uses_the_leases_own_duration(monkeypatch) -> None:
    from app.application.query_pipeline import query_pipeline as query_pipeline_module
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease

    monkeypatch.setattr(query_pipeline_module, "HEARTBEAT_MIN_INTERVAL_S", 0.01)
    renewals: list[int] = []

    async def fake_renew(_session, *, lease, lease_seconds):
        renewals.append(lease_seconds)
        return True

    monkeypatch.setattr(query_pipeline_module, "renew_job_lease", fake_renew)
    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    llm = _SlowStreamingLLM(['[{"text":"Hello "},', '{"text":"world."}]'], delay=0.04)
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=_FakeRedis(),
        llm_client=llm,
        arag_router=_FakeConversationRouter(),
    )
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC) + timedelta(seconds=0.12),
        max_attempts=3,
        lease_seconds=45,
    )

    await pipeline.run(assistant_message.id, lease=lease)

    assert renewals
    assert set(renewals) == {45}


@pytest.mark.asyncio
async def test_lease_heartbeat_starts_before_conversation_context_rewrite(
    monkeypatch,
) -> None:
    from app.application.query_pipeline import query_pipeline as query_pipeline_module
    from app.application.query_pipeline.conversation_context import ConversationContext
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease

    monkeypatch.setattr(query_pipeline_module, "HEARTBEAT_MIN_INTERVAL_S", 0.01)
    renewal_count = 0

    async def fake_renew(_session, *, lease, lease_seconds):
        nonlocal renewal_count
        renewal_count += 1
        return True

    monkeypatch.setattr(query_pipeline_module, "renew_job_lease", fake_renew)
    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=_FakeRedis(),
        llm_client=_FakeStreamingLLM('[{"text":"Hello world."}]'),
        arag_router=_FakeConversationRouter(),
    )
    rewrite_started = asyncio.Event()
    rewrite_release = asyncio.Event()

    async def blocked_context(
        session: Any, thread: Thread, user_message: Message
    ) -> ConversationContext:
        rewrite_started.set()
        await rewrite_release.wait()
        return {
            "effective_query_text": user_message.content_text,
            "context_prefix": None,
            "conversation_history": None,
        }

    pipeline._conversation.build_context = blocked_context
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC) + timedelta(seconds=0.03),
        max_attempts=3,
        lease_seconds=60,
    )

    run_task = asyncio.create_task(pipeline.run(assistant_message.id, lease=lease))
    try:
        await rewrite_started.wait()
        await asyncio.sleep(0.03)
        assert renewal_count >= 2  # initial ownership check plus background heartbeat
    finally:
        rewrite_release.set()
    await run_task


@pytest.mark.asyncio
async def test_superseded_attempt_stops_before_writing(monkeypatch) -> None:
    from app.application.query_pipeline import query_pipeline as query_pipeline_module
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease, StaleJobAttemptError

    monkeypatch.setattr(query_pipeline_module, "HEARTBEAT_MIN_INTERVAL_S", 0.01)
    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    session.renew_rowcount = 0
    llm = _SlowStreamingLLM(['[{"text":"Hello "},', '{"text":"world."}]'], delay=0.04)
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=_FakeRedis(),
        llm_client=llm,
        arag_router=_FakeConversationRouter(),
    )
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC) + timedelta(seconds=0.12),
        max_attempts=3,
        lease_seconds=60,
    )

    with pytest.raises(StaleJobAttemptError):
        await pipeline.run(assistant_message.id, lease=lease)

    assert assistant_message.status != "completed"
    assert "commit:completed" not in session.operations
    assert not any(isinstance(obj, Answer) for obj in session.added_objects)


@pytest.mark.asyncio
async def test_cancelled_attempt_cannot_commit_a_completed_answer() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease, StaleJobAttemptError

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    session.renew_rowcount = 0
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=_FakeRedis(),
        llm_client=_FakeStreamingLLM('[{"text":"Hello world."}]'),
        arag_router=_FakeConversationRouter(),
    )
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC) + timedelta(seconds=60),
        max_attempts=3,
        lease_seconds=60,
    )

    with pytest.raises(StaleJobAttemptError):
        await pipeline.run(assistant_message.id, lease=lease)

    assert assistant_message.status != "completed"
    assert "commit:completed" not in session.operations


@pytest.mark.asyncio
async def test_cancelled_attempt_does_not_commit_running_state() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease, StaleJobAttemptError

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    session.renew_rowcount = 0
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=_FakeRedis(),
        llm_client=_FakeStreamingLLM('[{"text":"Hello world."}]'),
        arag_router=_FakeConversationRouter(),
    )
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC) + timedelta(seconds=60),
        max_attempts=3,
        lease_seconds=60,
    )

    with pytest.raises(StaleJobAttemptError):
        await pipeline.run(assistant_message.id, lease=lease)

    assert "commit:running" not in session.operations


@pytest.mark.asyncio
async def test_cancelled_message_stops_publishing_after_marker_appears() -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease, StaleJobAttemptError

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    redis = _CancellingRedis(cancel_after=1)
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
        llm_client=_FakeStreamingLLM('[{"text":"Hello world."}]'),
        arag_router=_FakeConversationRouter(),
    )
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC) + timedelta(seconds=60),
        max_attempts=3,
        lease_seconds=60,
    )

    with pytest.raises(StaleJobAttemptError):
        await pipeline.run(assistant_message.id, lease=lease)

    events = [json.loads(message)["event"] for _, message in redis.published]
    assert events == ["route_selected"]


@pytest.mark.asyncio
async def test_cancellation_during_publish_throttle_prevents_the_event() -> None:
    from time import perf_counter

    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.infrastructure.db.job_lifecycle import JobLease, StaleJobAttemptError

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    redis = _DelayedCancelRedis()
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
        llm_client=_FakeStreamingLLM('[{"text":"Hello world."}]'),
        arag_router=_FakeConversationRouter(),
    )
    pipeline._last_publish_at = perf_counter()
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC) + timedelta(seconds=60),
        max_attempts=3,
        lease_seconds=60,
    )

    with pytest.raises(StaleJobAttemptError):
        await pipeline.run(assistant_message.id, lease=lease)

    assert redis.published == []


@pytest.mark.asyncio
async def test_malformed_evidence_ids_rolls_back_pending_answer_before_failure() -> (
    None
):
    """Malformed evidence_ids raise after the Answer is added to the session.

    The transaction boundary must roll back *before* the failed status is
    committed, so no successful commit carries the half-built answer.

    Limitation: the fake session only records calls. It cannot prove that a
    real database discarded the pending Answer row; that requires a
    service-backed Postgres test with a disposable database.
    """
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    thread, user_message, assistant_message = _make_thread_messages()
    session = _FakeSession(
        thread, user_message, cast(_AssistantMessageLike, assistant_message)
    )
    redis = _FakeRedis()
    llm = _FakeStreamingLLM('[{"text":"Bad citation.","evidence_ids":"not-a-list"}]')
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
        llm_client=llm,
        arag_router=_FakeConversationRouter(),
    )

    with pytest.raises(ValueError, match="evidence_ids must be a list"):
        await pipeline.run(assistant_message.id)

    pending_answer = [
        index
        for index, operation in enumerate(session.operations)
        if operation == "add:Answer"
    ]
    assert len(pending_answer) == 1
    rollback_index = session.operations.index("rollback")
    failed_commit_index = session.operations.index("commit:failed")
    assert pending_answer[0] < rollback_index < failed_commit_index
    assert "commit:completed" not in session.operations
    assert session.rollback_calls == 1
    assert session.committed_statuses == ["running", "running", "failed"]

    assert assistant_message.status == "failed"
    assert assistant_message.error_message == CLIENT_ERROR_MESSAGE
    done_event = _read_event(redis, -1)
    done_data = cast(dict[str, object], done_event["data"])
    assert done_event["event"] == "done"
    assert done_data["error"] is True
    assert done_data["content_parts"] == []


class _MissingEvidenceSession(_FakeSession):
    """A Qdrant hit stays eligible, but its evidence row is gone at generation."""

    def __init__(
        self,
        thread,
        user_message,
        assistant_message,
        *,
        evidence: list[Evidence],
        eligible_ids: list[uuid.UUID],
    ) -> None:
        super().__init__(thread, user_message, assistant_message)
        self.evidence_by_id = {row.id: row for row in evidence}
        self.eligible_ids = set(eligible_ids)

    async def get(self, model, object_id):
        if model is Evidence:
            return self.evidence_by_id.get(object_id)
        return await super().get(model, object_id)

    async def scalars(self, statement):
        if statement.column_descriptions[0].get("entity") is Evidence:
            return list(self.evidence_by_id.values())
        raise AssertionError(f"unexpected scalars query: {statement}")

    async def execute(self, statement):
        selected = getattr(statement, "selected_columns", ())
        if len(selected) == 1 and next(iter(selected)).name == "id":
            return _FakeExecuteResult(list(self.eligible_ids))
        return await super().execute(statement)


@pytest.mark.asyncio
async def test_stale_evidence_hit_is_skipped_without_failing_the_answer(
    monkeypatch,
) -> None:
    """Feasible missing-evidence behavior: an eligible Qdrant point whose row
    disappeared is degraded, not cited, and does not abort a valid answer."""
    from app.application.query_pipeline import retrieval as retrieval_module
    from app.application.query_pipeline.query_pipeline import QueryPipeline

    degradations: list[dict[str, object]] = []
    monkeypatch.setattr(
        retrieval_module,
        "record_degradation",
        lambda name, **fields: degradations.append({"name": name, **fields}),
    )

    thread, user_message, assistant_message = _make_thread_messages()
    present = _make_rerank_evidence(1)[0]
    missing_id = uuid.uuid4()
    session = _MissingEvidenceSession(
        thread,
        user_message,
        cast(_AssistantMessageLike, assistant_message),
        evidence=[present],
        eligible_ids=[present.id, missing_id],
    )
    points = _make_rerank_points([present]) + [
        SimpleNamespace(payload={"evidence_id": str(missing_id)}, score=0.5)
    ]
    llm = _RewriteLLM(
        rewritten="rewritten query",
        stream_response=(
            f'[{{"text":"Answer.","evidence_ids":["{present.id}","{missing_id}"]}}]'
        ),
    )
    redis = _FakeRedis()
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(session),
        redis=redis,
        embedding_client=_FakeEmbeddingClient(),
        qdrant_store=_FakeQdrantStore(points),
        llm_client=llm,
    )

    await pipeline.run(assistant_message.id)

    assert assistant_message.status == "completed"
    done_event = _read_event(redis, -1)
    done_data = cast(dict[str, object], done_event["data"])
    assert done_event["event"] == "done"
    assert done_data["error"] is False

    evidence_ids = [
        ev["id"] for ev in cast(list[dict[str, object]], done_data["evidence"])
    ]
    assert evidence_ids == [str(present.id)]
    assert missing_id not in evidence_ids
    segment = cast(list[dict[str, object]], done_data["segments"])[0]
    assert segment["evidence_ids"] == [str(present.id)]
    assert degradations == [
        {"name": "missing_evidence", "evidence_id": str(missing_id)}
    ]


@pytest.mark.asyncio
async def test_retrieval_and_rerank_exclude_foreign_owned_evidence() -> None:
    from app.application.query_pipeline.retrieval import (
        EvidenceRetriever,
        load_evidence,
    )

    evidence = _make_rerank_evidence(2)
    owned_row, foreign_row = evidence[0], evidence[1]
    session = _RerankSession(
        [owned_row, foreign_row],
        evidence_owners={owned_row.id: "owner-a", foreign_row.id: "owner-b"},
    )
    retriever = EvidenceRetriever()

    loaded = await load_evidence(
        session, [owned_row.id, foreign_row.id], owner_id="owner-a"
    )
    assert list(loaded.keys()) == [owned_row.id]

    no_rerank_outcome = await retriever.rerank_evidence_ids(
        session,
        "q",
        [owned_row.id, foreign_row.id],
        top_n=5,
        owner_id="owner-a",
    )
    assert no_rerank_outcome["evidence_ids"] == [owned_row.id]

    rerank = _FakeRerankClient([{"index": 0, "score": 0.9}])
    retriever_with_rerank = EvidenceRetriever(rerank_client=rerank)
    rerank_outcome = await retriever_with_rerank.rerank_evidence_ids(
        session,
        "q",
        [owned_row.id, foreign_row.id],
        top_n=5,
        owner_id="owner-a",
    )
    assert rerank_outcome["evidence_ids"] == [owned_row.id]
    assert rerank.calls[0]["documents"] == [owned_row.content]

    fused_outcome = await retriever_with_rerank.rerank_fused(
        session,
        query_text="q",
        query_embedding=[],
        fused_points=_make_rerank_points([owned_row, foreign_row]),
        owner_id="owner-a",
    )
    assert fused_outcome["evidence_ids"] == [owned_row.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "expected_metric_key"),
    [
        ("comparison", "comparison_entities"),
        ("aggregation", "aggregation_reformulations"),
    ],
)
async def test_multi_query_route_deduplicates_reranks_and_delegates(
    route: str, expected_metric_key: str
) -> None:
    from app.application.query_pipeline.query_pipeline import QueryPipeline
    from app.application.query_pipeline.retrieval import (
        EvidenceRetriever,
        RerankOutcome,
        RetrievalOutcome,
    )

    ev1, ev2, ev3 = _make_rerank_evidence(3)

    class _FanOutRetriever(EvidenceRetriever):
        def __init__(self) -> None:
            super().__init__(rerank_client=object())
            self.rerank_calls: list[dict[str, object]] = []

        async def retrieve(self, session, query_text, **kwargs) -> RetrievalOutcome:
            if query_text == "sq1":
                ids = [ev1.id, ev2.id]
            else:
                ids = [ev2.id, ev3.id]
            return {"evidence_ids": ids, "candidates": [], "metadata": {}}

        async def rerank_evidence_ids(
            self, session, query_text, evidence_ids, top_n, *, owner_id
        ) -> RerankOutcome:
            self.rerank_calls.append(
                {
                    "query_text": query_text,
                    "evidence_ids": list(evidence_ids),
                    "top_n": top_n,
                    "owner_id": owner_id,
                }
            )
            return {
                "evidence_ids": [ev3.id, ev1.id],
                "candidates": [],
                "metadata": {},
            }

    session = _RerankSession([ev1, ev2, ev3])
    llm = _FakeStreamingLLM('[{"text":"Synthesized.","evidence_ids":[]}]')
    pipeline = QueryPipeline(
        session_factory=_FakeSessionFactory(cast(Any, session)),
        redis=_FakeRedis(),
        llm_client=llm,
    )
    retriever = _FanOutRetriever()
    pipeline._retriever = retriever
    wide_event: dict[str, object] = {}
    trace: list[dict[str, object]] = []
    message = cast(Message, SimpleNamespace(id=uuid.uuid4()))

    payload = await pipeline._run_multi_query_route(
        session,
        message,
        "main question",
        None,
        ["sq1", "sq2"],
        route=cast(Any, route),
        owner_id="owner-z",
        wide_event=wide_event,
        reasoning_trace=trace,
    )

    assert payload is not None
    assert payload["full_text"] == "Synthesized."
    assert retriever.rerank_calls == [
        {
            "query_text": "main question",
            "evidence_ids": [ev1.id, ev2.id, ev3.id],
            "top_n": 10,
            "owner_id": "owner-z",
        }
    ]
    assert wide_event[expected_metric_key] == 2
    assert wide_event["retrieved_evidence_count"] == 2
