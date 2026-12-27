from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import BackgroundTasks, HTTPException
from starlette.requests import Request

from app.api.routes import threads as threads_routes
from app.api.routes.threads import (
    _generate_thread_title,
    _persist_generated_thread_title,
    _replay_terminal_message_event,
)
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


class _FakeSession:
    def __init__(self, *, threads: list[Thread] | None = None) -> None:
        self.added: list[object] = []
        self.threads = list(threads or [])
        self.messages: list[Message] = []
        self.committed = False
        self.scalar_queries: list[str] = []
        self.executed: list[Any] = []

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

    async def execute(self, statement: Any) -> None:
        self.executed.append(statement)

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


class _MarkdownTitleLLMClient:
    async def generate(self, messages, model=None) -> str:
        return "## Figure 2: BERT Embeddings\n\n| Type | Purpose |"


class _FailingTitleLLMClient:
    async def generate(self, messages, model=None) -> str:
        raise RuntimeError("simulated title provider failure")


class _CancelledTitleLLMClient:
    async def generate(self, messages, model=None) -> str:
        raise asyncio.CancelledError


class _FailingExecuteSession(_FakeSession):
    async def execute(self, statement: Any) -> None:
        raise RuntimeError("simulated title persistence failure")


class _CancellingExecuteSession(_FakeSession):
    async def execute(self, statement: Any) -> None:
        raise asyncio.CancelledError


def _title_request(llm_client: object, session: _FakeSession) -> Request:
    return cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    llm_client=llm_client,
                    session_factory=_FakeSessionFactory(session),
                )
            )
        ),
    )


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
async def test_submit_thread_turn_schedules_title_generation_after_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession()
    scheduled: list[dict[str, object]] = []

    async def _fake_persist(
        request: Request,
        *,
        thread_id: uuid.UUID,
        owner_id: str,
        content: str,
        fallback_title: str,
    ) -> None:
        scheduled.append(
            {
                "committed": session.committed,
                "thread_id": thread_id,
                "owner_id": owner_id,
                "content": content,
                "fallback_title": fallback_title,
            }
        )

    monkeypatch.setattr(
        threads_routes, "_persist_generated_thread_title", _fake_persist
    )
    request = cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    outbox_dispatch=SimpleNamespace(available=True),
                    settings=SimpleNamespace(
                        messaging=SimpleNamespace(query_admission_enabled=False)
                    ),
                    session_factory=_FakeSessionFactory(session),
                )
            )
        ),
    )
    background_tasks = BackgroundTasks()

    response = await threads_routes._submit_thread_turn(
        request,
        owner_id="owner-a",
        content="## Explain BERT",
        action="thread.create",
        background_tasks=background_tasks,
    )

    assert session.committed is True
    assert response.thread.title == "Explain BERT"
    assert scheduled == []

    await background_tasks()

    assert scheduled == [
        {
            "committed": True,
            "thread_id": response.thread.id,
            "owner_id": "owner-a",
            "content": "## Explain BERT",
            "fallback_title": "Explain BERT",
        }
    ]


@pytest.mark.asyncio
async def test_persist_generated_thread_title_guards_owner_fallback_and_recency() -> (
    None
):
    thread_id = uuid.uuid4()
    session = _FakeSession()
    request = _title_request(_MarkdownTitleLLMClient(), session)

    await _persist_generated_thread_title(
        request,
        thread_id=thread_id,
        owner_id="owner-a",
        content="Explain Figure 2",
        fallback_title="Explain Figure 2",
    )

    assert session.committed is True
    assert len(session.executed) == 1
    compiled = session.executed[0].compile()
    sql = re.sub(r"\s+", "", str(compiled))
    assert "updated_at=threads.updated_at" in sql
    assert "threads.owner_id=" in sql
    assert "threads.title=" in sql
    params = set(compiled.params.values())
    assert thread_id in params
    assert "owner-a" in params
    assert "Explain Figure 2" in params
    assert "Figure 2: BERT Embeddings" in params


@pytest.mark.asyncio
async def test_persist_generated_thread_title_leaves_fallback_without_write() -> None:
    for llm_client in (None, _FailingTitleLLMClient()):
        session = _FakeSession()
        request = _title_request(llm_client, session)

        await _persist_generated_thread_title(
            request,
            thread_id=uuid.uuid4(),
            owner_id="owner-a",
            content="## Explain BERT\n\nMore detail",
            fallback_title="Explain BERT",
        )

        assert session.executed == []
        assert session.committed is False


@pytest.mark.asyncio
async def test_persist_generated_thread_title_logs_failure_without_raising(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _FailingExecuteSession()
    request = _title_request(_MarkdownTitleLLMClient(), session)

    with caplog.at_level("ERROR", logger="app.api.routes.threads"):
        await _persist_generated_thread_title(
            request,
            thread_id=uuid.uuid4(),
            owner_id="owner-a",
            content="Explain Figure 2",
            fallback_title="Explain Figure 2",
        )

    assert session.committed is False
    assert "Could not persist title for accepted Query" in caplog.text


@pytest.mark.asyncio
async def test_persist_generated_thread_title_propagates_cancellation() -> None:
    generation_session = _FakeSession()
    request = _title_request(_CancelledTitleLLMClient(), generation_session)
    with pytest.raises(asyncio.CancelledError):
        await _persist_generated_thread_title(
            request,
            thread_id=uuid.uuid4(),
            owner_id="owner-a",
            content="Explain Figure 2",
            fallback_title="Explain Figure 2",
        )
    assert generation_session.executed == []
    assert generation_session.committed is False

    persistence_session = _CancellingExecuteSession()
    request = _title_request(_MarkdownTitleLLMClient(), persistence_session)
    with pytest.raises(asyncio.CancelledError):
        await _persist_generated_thread_title(
            request,
            thread_id=uuid.uuid4(),
            owner_id="owner-a",
            content="Explain Figure 2",
            fallback_title="Explain Figure 2",
        )
    assert persistence_session.committed is False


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
