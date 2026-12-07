from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.routes.threads import (
    _generate_thread_title,
    _replay_terminal_message_event,
    append_message,
    create_thread,
)
from app.api.schemas.threads import MessageCreate, ThreadCreate
from app.application.query_pipeline.presentation import (
    build_done_sse_payload,
    build_live_evidence_dict,
)
from app.infrastructure.db.models import (
    Answer,
    Document,
    Evidence,
    Message,
    Segment,
    Thread,
)
from tests.support.settings import build_runtime_settings


class _FakeSession:
    def __init__(self, *, threads: list[Thread] | None = None) -> None:
        self.added: list[object] = []
        self.threads = list(threads or [])
        self.messages: list[Message] = []
        self.committed = False
        self.scalar_queries: list[str] = []

    def add(self, obj: object) -> None:
        if isinstance(obj, Thread) and obj.id is None:
            obj.id = uuid.uuid4()
            obj.created_at = datetime.now(UTC)
            obj.updated_at = obj.created_at
            self.threads.append(obj)
        if isinstance(obj, Message) and obj.id is None:
            obj.id = uuid.uuid4()
            obj.created_at = datetime.now(UTC)
            obj.updated_at = obj.created_at
            self.messages.append(obj)
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if isinstance(obj, (Thread, Message)) and obj.id is None:
                obj.id = uuid.uuid4()

    async def commit(self) -> None:
        self.committed = True

    async def refresh(self, obj: object) -> None:
        return None

    async def get(self, model, object_id):
        for obj in self.added:
            if isinstance(obj, model) and getattr(obj, "id", None) == object_id:
                return obj
        return None

    async def scalar(self, statement):
        compiled = statement.compile()
        text = str(compiled)
        params = set(compiled.params.values())
        self.scalar_queries.append(text)
        if "coalesce" in text:
            return 0
        if "FROM threads" in text and "JOIN" not in text:
            for thread in self.threads:
                if thread.id in params and thread.owner_id in params:
                    return thread
            return None
        if "FROM messages" in text and "JOIN threads" in text:
            for msg in self.messages:
                thread = next((t for t in self.threads if t.id == msg.thread_id), None)
                if (
                    thread is not None
                    and msg.id in params
                    and thread.id in params
                    and thread.owner_id in params
                ):
                    return msg
            return None
        return None


class _CountingSessionFactory:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session
        self.open_count = 0

    def __call__(self) -> _FakeSessionContext:
        self.open_count += 1
        return _FakeSessionContext(self._session)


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


class _FakeJobQueue:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    async def enqueue_job(
        self,
        function_name: str,
        message_id: str,
        trace_context: dict[str, str],
    ) -> None:
        self.calls.append((function_name, message_id, trace_context))


class _FakeLLMClient:
    async def generate(self, messages, model=None) -> str:
        return "Thread title"


class _MarkdownTitleLLMClient:
    async def generate(self, messages, model=None) -> str:
        return "## Figure 2: BERT Embeddings\n\n| Type | Purpose |"


@pytest.mark.asyncio
async def test_generate_thread_title_strips_markdown_from_model_output() -> None:
    request = cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(llm_client=_MarkdownTitleLLMClient())
            )
        ),
    )

    title = await _generate_thread_title(request, "Explain Figure 2")

    assert title == "Figure 2: BERT Embeddings"


@pytest.mark.asyncio
async def test_generate_thread_title_strips_markdown_from_fallback() -> None:
    request = cast(
        Request,
        SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(llm_client=None))),
    )

    title = await _generate_thread_title(request, "## Explain BERT\n\nMore detail")

    assert title == "Explain BERT"


@pytest.mark.asyncio
async def test_create_thread_enqueues_message_pipeline_job_when_queue_is_configured() -> (
    None
):
    session = _FakeSession()
    session_factory = _CountingSessionFactory(session)
    job_queue = _FakeJobQueue()
    request = cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    session_factory=session_factory,
                    job_queue=job_queue,
                    llm_client=_FakeLLMClient(),
                    settings=build_runtime_settings(),
                )
            )
        ),
    )

    response = await create_thread(
        ThreadCreate(content="Queue this thread"), request, owner_id="demo-owner"
    )

    assert session.committed is True
    assert session_factory.open_count == 1
    assert response.thread.title == "Thread title"
    assert response.user_message.role == "user"
    assert response.assistant_message.role == "assistant"
    assert job_queue.calls == [
        ("run_message_pipeline", str(response.assistant_message.id), {})
    ]


@pytest.mark.asyncio
async def test_append_message_enqueues_job_without_extra_refetch_roundtrip() -> None:
    thread = Thread(
        id=uuid.uuid4(),
        owner_id="demo-owner",
        title="Existing thread",
        summary="",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    session = _FakeSession(threads=[thread])
    session_factory = _CountingSessionFactory(session)
    job_queue = _FakeJobQueue()
    request = cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    session_factory=session_factory,
                    job_queue=job_queue,
                    settings=build_runtime_settings(),
                )
            )
        ),
    )

    response = await append_message(
        thread.id,
        MessageCreate(content="Follow-up"),
        request,
        owner_id="demo-owner",
    )

    assert session.committed is True
    assert session_factory.open_count == 1
    assert response.thread.id == thread.id
    assert response.user_message.content_text == "Follow-up"
    assert response.assistant_message.status == "pending"
    assert job_queue.calls == [
        ("run_message_pipeline", str(response.assistant_message.id), {})
    ]


@pytest.mark.asyncio
async def test_submit_thread_turn_rejects_missing_job_queue_before_commit() -> None:
    thread = Thread(
        id=uuid.uuid4(),
        owner_id="demo-owner",
        title="Existing thread",
        summary="",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    session = _FakeSession(threads=[thread])
    session_factory = _CountingSessionFactory(session)
    request = cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    session_factory=session_factory,
                    job_queue=None,
                    llm_client=_FakeLLMClient(),
                    settings=build_runtime_settings(),
                )
            )
        ),
    )

    with pytest.raises(HTTPException) as create_exc:
        await create_thread(
            ThreadCreate(content="Should fail"), request, owner_id="demo-owner"
        )
    assert create_exc.value.status_code == 503

    with pytest.raises(HTTPException) as append_exc:
        await append_message(
            thread.id,
            MessageCreate(content="Should also fail"),
            request,
            owner_id="demo-owner",
        )
    assert append_exc.value.status_code == 503
    assert session.committed is False
    assert session.added == []
    assert session_factory.open_count == 0


@pytest.mark.asyncio
async def test_replay_terminal_message_event_enforces_owner_and_uses_shared_done_payload() -> (
    None
):
    thread = Thread(
        id=uuid.uuid4(),
        owner_id="owner-a",
        title="Owned",
        summary="",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    failed_message = Message(
        id=uuid.uuid4(),
        thread_id=thread.id,
        position=1,
        role="assistant",
        content_text="",
        status="failed",
        error_message="Pipeline failed",
        sub_queries=[],
    )
    session = _FakeSession(threads=[thread])
    session.messages.append(failed_message)
    request = cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(session_factory=_FakeSessionFactory(session))
            )
        ),
    )

    with pytest.raises(HTTPException) as exc:
        await _replay_terminal_message_event(
            request, thread.id, failed_message.id, owner_id="owner-b"
        )
    assert exc.value.status_code == 404

    replayed = await _replay_terminal_message_event(
        request, thread.id, failed_message.id, owner_id="owner-a"
    )
    assert replayed is not None
    assert '"error":true' in replayed
    assert '"error_message":"Pipeline failed"' in replayed


@pytest.mark.asyncio
async def test_replay_cancelled_message_emits_one_terminal_cancelled_done_event() -> (
    None
):
    thread = Thread(
        id=uuid.uuid4(),
        owner_id="owner-a",
        title="Owned",
        summary="",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    cancelled_message = Message(
        id=uuid.uuid4(),
        thread_id=thread.id,
        position=1,
        role="assistant",
        content_text="",
        status="cancelled",
        completed_at=datetime.now(UTC),
        sub_queries=[],
    )
    session = _FakeSession(threads=[thread])
    session.messages.append(cancelled_message)
    request = cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(session_factory=_FakeSessionFactory(session))
            )
        ),
    )

    replayed = await _replay_terminal_message_event(
        request, thread.id, cancelled_message.id, owner_id="owner-a"
    )

    assert replayed is not None
    assert replayed.count("event: done") == 1
    assert '"cancelled":true' in replayed
    assert '"error":false' in replayed


@pytest.mark.asyncio
async def test_replay_completed_message_matches_live_done_evidence_and_content_parts() -> (
    None
):
    uuid_re = re.compile(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32}",
        re.IGNORECASE,
    )
    thread = Thread(
        id=uuid.uuid4(),
        owner_id="owner-a",
        title="Owned",
        summary="",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    doc = Document(
        id=uuid.uuid4(),
        title="Attention Paper",
        slug="attention-paper",
        source_path="/corpus/attention.pdf",
        source_type="pdf",
        source_id=uuid.uuid4(),
        content_hash="h1",
        page_count=10,
    )
    ev = Evidence(
        id=uuid.uuid4(),
        document_id=doc.id,
        document=doc,
        locator="loc-1",
        content="Scaled dot-product attention.",
        content_hash="c1",
        context_header="Section 3.2",
        page=4,
        chunk_index=0,
        token_count=12,
        extra={
            "kind": "visual",
            "asset_key": "assets/doc/p4.png",
            "bounding_box": {"x": 0.1, "y": 0.1, "width": 0.8, "height": 0.3},
        },
    )
    completed_message = Message(
        id=uuid.uuid4(),
        thread_id=thread.id,
        position=1,
        role="assistant",
        content_text="Attention uses queries and keys.",
        status="completed",
        sub_queries=[],
    )
    erm_meta = {"erm_state": "boost", "erm_multiplier": 1.3}
    answer = Answer(
        id=uuid.uuid4(),
        message_id=completed_message.id,
        full_text="Attention uses queries and keys.",
        reasoning_trace=[],
        extra={
            "context_usage": {"total_tokens": 42},
            "retrieved_evidence_ids": [str(ev.id)],
            "evidence_metadata": {str(ev.id): erm_meta},
        },
        segments=[
            Segment(
                id=uuid.uuid4(),
                answer_id=uuid.uuid4(),
                segment_index=0,
                text="Attention uses queries and keys.",
                evidence_ids=[str(ev.id)],
                rating=None,
            )
        ],
    )

    class _ReplaySession:
        async def scalar(self, statement):
            compiled = statement.compile()
            text = str(compiled)
            params = set(compiled.params.values())
            if "FROM answers" in text:
                return answer
            if "FROM messages" in text and "JOIN threads" in text:
                if (
                    completed_message.id in params
                    and thread.id in params
                    and thread.owner_id in params
                ):
                    return completed_message
                return None
            return None

        async def scalars(self, statement):
            compiled = statement.compile(compile_kwargs={"literal_binds": True})
            text = str(compiled)
            ids = {uuid.UUID(match.group(0)) for match in uuid_re.finditer(text)}
            if (
                len(statement.selected_columns) == 1
                and next(iter(statement.selected_columns)).name == "id"
            ):
                return [ev.id] if ev.id in ids else []
            return [ev] if ev.id in ids else []

    session = _ReplaySession()
    request = cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    session_factory=_FakeSessionFactory(cast(_FakeSession, session))
                )
            )
        ),
    )

    replayed = await _replay_terminal_message_event(
        request, thread.id, completed_message.id, owner_id="owner-a"
    )
    assert replayed is not None
    assert replayed.startswith("event: done\ndata: ")
    replay_payload = json.loads(replayed.split("data: ", 1)[1].strip())

    live_payload = build_done_sse_payload(
        thread_id=thread.id,
        message_id=completed_message.id,
        answer={
            "id": str(answer.id),
            "full_text": answer.full_text,
            "reasoning_trace": [],
            "segments": [
                {
                    "id": str(answer.segments[0].id),
                    "segment_index": 0,
                    "text": answer.segments[0].text,
                    "evidence_ids": [str(ev.id)],
                    "rating": None,
                }
            ],
            "evidence": [build_live_evidence_dict(ev, metadata=erm_meta)],
            "context_usage": {"total_tokens": 42},
        },
    )

    assert replay_payload["evidence"] == live_payload["evidence"]
    assert replay_payload["content_parts"] == live_payload["content_parts"]
