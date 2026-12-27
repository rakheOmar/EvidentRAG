from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import Select

from app.application.query_pipeline import answer_generation as answer_module
from app.application.query_pipeline.answer_generation import AnswerGenerator
from app.application.query_pipeline.content_parts import answer_content_parts
from app.application.query_pipeline.errors import AnswerGenerationError
from app.application.query_pipeline.presentation import (
    build_done_sse_payload,
    build_evidence_response,
    evidence_response_to_content_dict,
)
from app.infrastructure.db.models import Answer, Document, Evidence, Segment
from app.infrastructure.llm.context_manager import ContextManager


class _RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[tuple[object, str, dict[str, object]]] = []

    async def __call__(
        self,
        message_id,
        event: str,
        data,
    ) -> None:
        self.events.append((message_id, event, dict(data)))


class _AnswerSession:
    """Minimal session: batch reads via scalars() and persistence via add()."""

    def __init__(
        self,
        evidence: list[Evidence] | None = None,
        *,
        reverse_scalars: bool = False,
    ) -> None:
        self.by_id = {row.id: row for row in (evidence or [])}
        self._reverse_scalars = reverse_scalars
        self.added: list[object] = []
        self.get_calls: list[uuid.UUID] = []
        self.scalars_statements: list[Select[Any]] = []

    async def get(self, model, object_id):
        if model is Evidence:
            self.get_calls.append(object_id)
            return self.by_id.get(object_id)
        return None

    async def scalars(self, statement: Select[Any]):
        self.scalars_statements.append(statement)
        rows = list(self.by_id.values())
        if self._reverse_scalars:
            rows.reverse()
        return rows

    def add(self, obj: object) -> None:
        self.added.append(obj)


class _StreamingLLM:
    def __init__(self, *responses: str) -> None:
        self.responses = list(responses)
        self.calls: list[list[dict[str, str]]] = []

    async def generate_stream(self, messages):
        self.calls.append(messages)
        for chunk in self.responses.pop(0).split("|"):
            yield chunk


def _evidence(
    *,
    extra: dict | None = None,
    document_title: str = "Test Paper",
    document_slug: str = "test-paper",
    context_header: str = "Section 1",
    page: int = 1,
    content: str = "document content",
) -> Evidence:
    doc_id = uuid.uuid4()
    document = Document(
        id=doc_id,
        title=document_title,
        slug=document_slug,
    )
    return Evidence(
        id=uuid.uuid4(),
        document_id=doc_id,
        document=document,
        content=content,
        context_header=context_header,
        page=page,
        extra=extra or {},
    )


def _added(session: _AnswerSession, model: type) -> list[object]:
    return [obj for obj in session.added if isinstance(obj, model)]


def _content_events(publisher: _RecordingPublisher) -> list[dict[str, object]]:
    return [data for _, event, data in publisher.events if event == "content_parts"]


def _parts(data: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], data["parts"])


@pytest.mark.asyncio
async def test_streams_events_and_persists_answer_and_segments() -> None:
    evidence = _evidence(extra={"kind": "visual", "asset_key": "img/page1.png"})
    eid = str(evidence.id)
    session = _AnswerSession([evidence])
    publisher = _RecordingPublisher()
    llm = _StreamingLLM(
        f'[{{"text":"First claim.","evidence_ids":["[ID: {eid}]"]}},'
        f'{{"text":"Second.","evidence_ids":[]}}]'
    )
    message = SimpleNamespace(id=uuid.uuid4())
    trace: list[dict[str, object]] = []
    generator = AnswerGenerator(
        llm_client=llm,
        context_manager=ContextManager("test-model"),
        publish=publisher,
        default_system_prompt="DEFAULT",
    )

    payload = await generator.generate_and_persist(
        session,
        message,
        "A question?",
        [evidence.id],
        "SYS PROMPT",
        context_prefix="Prior context",
        reasoning_trace=trace,
    )

    assert payload is not None
    assert llm.calls[0][0]["content"] == "SYS PROMPT"
    assert "Prior context" in llm.calls[0][1]["content"]
    assert f"[ID: {eid}] document content" in llm.calls[0][1]["content"]

    events = _content_events(publisher)
    assert events
    first_parts = _parts(events[0])
    assert first_parts[0] == {"type": "reasoning", "text": "Generating Answer..."}
    assert first_parts[1]["type"] == "text"
    assert trace == [{"type": "step", "text": "Generating Answer..."}]

    answers = cast(list[Answer], _added(session, Answer))
    segments = cast(list[Segment], _added(session, Segment))
    assert len(answers) == 1
    assert len(segments) == 2
    assert answers[0].full_text == "First claim. Second."
    assert answers[0].message_id == message.id
    assert [segment.evidence_ids for segment in segments] == [[eid], []]
    assert answers[0].extra["retrieved_evidence_ids"] == [eid]
    assert answers[0].extra["context_usage"] == payload["context_usage"]
    assert answers[0].extra["evidence_metadata"] == {}

    evidence_rows = cast(list[dict[str, object]], payload["evidence"])
    assert evidence_rows[0]["kind"] == "visual"
    assert evidence_rows[0]["asset_url"] == (
        f"/api/v1/documents/{evidence.document_id}/assets/page1.png"
    )
    assert payload["full_text"] == "First claim. Second."
    assert payload["message_id"] == str(message.id)
    assert payload["segments"] == [
        {
            "id": str(segments[0].id),
            "segment_index": 0,
            "text": "First claim.",
            "evidence_ids": [eid],
            "rating": None,
        },
        {
            "id": str(segments[1].id),
            "segment_index": 1,
            "text": "Second.",
            "evidence_ids": [],
            "rating": None,
        },
    ]


@pytest.mark.asyncio
async def test_retries_unparseable_output_before_persisting() -> None:
    session = _AnswerSession()
    publisher = _RecordingPublisher()
    llm = _StreamingLLM("[]", '[{"text":"Recovered.","evidence_ids":[]}]')
    message = SimpleNamespace(id=uuid.uuid4())
    generator = AnswerGenerator(
        llm_client=llm, publish=publisher, default_system_prompt="DEFAULT"
    )

    payload = await generator.generate_and_persist(
        session, message, "q", [], "SYS PROMPT"
    )

    assert payload is not None
    assert payload["full_text"] == "Recovered."
    assert len(llm.calls) == 2
    assert "Previous output could not be parsed" in llm.calls[1][0]["content"]
    assert any(
        _parts(data)[0]
        == {
            "type": "reasoning",
            "text": "Formatting the answer...",
        }
        for data in _content_events(publisher)
    )
    assert len(_added(session, Answer)) == 1


@pytest.mark.asyncio
async def test_coalesces_fast_chunks_but_publishes_final_snapshot(monkeypatch) -> None:
    ticks = iter([0.0, 0.01, 0.02, 0.03])
    monkeypatch.setattr(answer_module, "perf_counter", lambda: next(ticks))
    publisher = _RecordingPublisher()
    generator = AnswerGenerator(
        llm_client=_StreamingLLM('[{"text":"A|n|swer","evidence_ids":[]}]'),
        publish=publisher,
    )

    await generator.generate_and_persist(
        _AnswerSession(), SimpleNamespace(id=uuid.uuid4()), "q", []
    )

    events = _content_events(publisher)
    assert len(events) == 2
    assert _parts(events[-1])[-1]["text"] == "Answer"


@pytest.mark.asyncio
async def test_context_coalesces_fast_chunks_but_publishes_final_snapshot(
    monkeypatch,
) -> None:
    ticks = iter([0.0, 0.01, 0.02, 0.03])
    monkeypatch.setattr(answer_module, "perf_counter", lambda: next(ticks))
    publisher = _RecordingPublisher()
    generator = AnswerGenerator(
        llm_client=_StreamingLLM('[{"text":"A|n|swer","evidence_ids":[]}]'),
        publish=publisher,
    )

    payload = await generator.generate_and_persist_context(
        _AnswerSession(),
        SimpleNamespace(id=uuid.uuid4()),
        "q",
        "context",
        "CONTEXT PROMPT",
    )

    assert payload is not None
    assert payload["full_text"] == "Answer"
    events = _content_events(publisher)
    assert len(events) == 2
    assert _parts(events[0]) == [
        {"type": "reasoning", "text": "Generating Answer from thread memory..."},
        {"type": "text", "text": "A"},
    ]
    assert _parts(events[-1]) == [
        {"type": "reasoning", "text": "Generating Answer from thread memory..."},
        {"type": "text", "text": "Answer"},
    ]


@pytest.mark.asyncio
async def test_raises_generation_error_when_retry_also_fails() -> None:
    session = _AnswerSession()
    publisher = _RecordingPublisher()
    llm = _StreamingLLM("[]", "[]")
    generator = AnswerGenerator(
        llm_client=llm, publish=publisher, default_system_prompt="DEFAULT"
    )

    with pytest.raises(AnswerGenerationError):
        await generator.generate_and_persist(
            session, SimpleNamespace(id=uuid.uuid4()), "q", [], "SYS PROMPT"
        )

    assert session.added == []


@pytest.mark.asyncio
async def test_missing_evidence_is_skipped_without_aborting_answer() -> None:
    present = _evidence()
    session = _AnswerSession([present])
    publisher = _RecordingPublisher()
    llm = _StreamingLLM('[{"text":"Partial.","evidence_ids":[]}]')
    degradations: list[dict[str, object]] = []

    def record(name, **fields):
        degradations.append({"name": name, **fields})

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(answer_module, "record_degradation", record)
    try:
        generator = AnswerGenerator(
            llm_client=llm, publish=publisher, default_system_prompt="DEFAULT"
        )
        missing_id = uuid.uuid4()
        payload = await generator.generate_and_persist(
            session,
            SimpleNamespace(id=uuid.uuid4()),
            "q",
            [missing_id, present.id],
            "SYS PROMPT",
        )
    finally:
        monkeypatch.undo()

    assert payload is not None
    assert session.get_calls == []
    assert len(session.scalars_statements) == 1
    assert [ev["id"] for ev in cast(list[dict], payload["evidence"])] == [
        str(present.id)
    ]
    assert degradations == [
        {"name": "missing_evidence", "evidence_id": str(missing_id)}
    ]


@pytest.mark.asyncio
async def test_context_answer_streams_and_persists_without_evidence() -> None:
    session = _AnswerSession()
    publisher = _RecordingPublisher()
    llm = _StreamingLLM('[{"text":"From memory.","evidence_ids":["bogus"]}]')
    trace: list[dict[str, object]] = []
    generator = AnswerGenerator(llm_client=llm, publish=publisher)

    payload = await generator.generate_and_persist_context(
        session,
        SimpleNamespace(id=uuid.uuid4()),
        "What did I ask?",
        "Thread summary",
        "CONTEXT PROMPT",
        reasoning_trace=trace,
    )

    assert payload is not None
    assert payload["full_text"] == "From memory."
    assert llm.calls[0][1]["content"] == "Question: What did I ask?\n\nThread summary"
    assert llm.calls[0][0]["content"] == "CONTEXT PROMPT"
    assert _parts(_content_events(publisher)[0])[0] == {
        "type": "reasoning",
        "text": "Generating Answer from thread memory...",
    }
    assert trace == [
        {"type": "step", "text": "Generating Answer from thread memory..."}
    ]
    assert payload["evidence"] == []
    assert len(_added(session, Answer)) == 1
    assert cast(Segment, _added(session, Segment)[0]).evidence_ids == []


@pytest.mark.asyncio
async def test_context_answer_returns_none_when_unparseable() -> None:
    session = _AnswerSession()
    publisher = _RecordingPublisher()
    llm = _StreamingLLM("[]")
    generator = AnswerGenerator(llm_client=llm, publish=publisher)

    payload = await generator.generate_and_persist_context(
        session,
        SimpleNamespace(id=uuid.uuid4()),
        "q",
        "context",
        "CONTEXT PROMPT",
    )

    assert payload is None
    assert session.added == []
    assert len(llm.calls) == 1


@pytest.mark.asyncio
async def test_without_llm_client_returns_none_without_publishing() -> None:
    session = _AnswerSession()
    publisher = _RecordingPublisher()
    generator = AnswerGenerator(llm_client=None, publish=publisher)
    message = SimpleNamespace(id=uuid.uuid4())

    assert (
        await generator.generate_and_persist(session, message, "q", [], "SYS PROMPT")
        is None
    )
    assert (
        await generator.generate_and_persist_context(
            session, message, "q", "context", "CONTEXT PROMPT"
        )
        is None
    )
    assert publisher.events == []
    assert session.added == []


def test_persist_segments_resolves_citation_prefixes_and_ignores_unknown_ids() -> None:
    evidence = _evidence()
    eid = str(evidence.id)
    generator = AnswerGenerator(publish=_RecordingPublisher())

    payload = generator.persist_segments(
        _AnswerSession(),
        SimpleNamespace(id=uuid.uuid4()),
        [
            {
                "text": "Cited.",
                "evidence_ids": [
                    f"ID: {eid}",
                    f"id={eid}",
                    str(uuid.uuid4()),
                    "id: not-a-uuid",
                ],
            }
        ],
        [{"id": eid}],
    )

    segments = cast(list[dict[str, object]], payload["segments"])
    assert segments[0]["evidence_ids"] == [eid, eid]
    assert segments[0]["text"] == "Cited."


def test_persist_segments_strips_leaked_inline_evidence_uuids() -> None:
    first = _evidence()
    second = _evidence()
    eid1 = str(first.id)
    eid2 = str(second.id)
    unknown = str(uuid.uuid4())
    generator = AnswerGenerator(publish=_RecordingPublisher())

    payload = generator.persist_segments(
        _AnswerSession(),
        SimpleNamespace(id=uuid.uuid4()),
        [
            {
                "text": (
                    f"Masked attention ($i$ can depend on $< i$) stays; [{eid1}, {eid2}].\n"
                    f"Unknown [{unknown}] stays."
                ),
                "evidence_ids": [eid1, eid2],
            }
        ],
        [{"id": eid1}, {"id": eid2}],
    )

    segments = cast(list[dict[str, object]], payload["segments"])
    assert segments[0]["text"] == (
        f"Masked attention ($i$ can depend on $< i$) stays;.\n"
        f"Unknown [{unknown}] stays."
    )
    assert segments[0]["evidence_ids"] == [eid1, eid2]


@pytest.mark.asyncio
async def test_live_generation_batch_loads_with_document_and_matches_replay_fields() -> (
    None
):
    first = _evidence(
        document_title="First Paper",
        document_slug="first-paper",
        context_header="Section 2.1",
        page=3,
        content="Visual chart data.",
        extra={
            "kind": "visual",
            "asset_key": "assets/doc/page3.png",
            "bounding_box": {"x": 0.1, "y": 0.2, "width": 0.5, "height": 0.4},
        },
    )
    second = _evidence(
        document_title="Second Paper",
        document_slug="second-paper",
        context_header="Section 4",
        page=7,
        content="Text passage.",
        extra={},
    )
    session = _AnswerSession([first, second], reverse_scalars=True)
    publisher = _RecordingPublisher()
    llm = _StreamingLLM(
        f'[{{"text":"Answer text.","evidence_ids":["{first.id}","{second.id}"]}}]'
    )
    message = SimpleNamespace(id=uuid.uuid4())
    thread_id = uuid.uuid4()
    erm_meta = {
        first.id: {"erm_state": "boost", "erm_multiplier": 1.45},
    }
    generator = AnswerGenerator(llm_client=llm, publish=publisher)

    payload = await generator.generate_and_persist(
        session,
        message,
        "Question?",
        [first.id, second.id],
        "SYS",
        evidence_metadata=erm_meta,
    )

    assert payload is not None
    assert session.get_calls == []
    assert len(session.scalars_statements) == 1
    stmt = session.scalars_statements[0]
    assert any(
        getattr(part, "key", None) == "document"
        for opt in stmt._with_options
        for part in getattr(opt, "path", ())
    )

    live_done = build_done_sse_payload(
        thread_id=thread_id, message_id=message.id, answer=payload
    )

    expected_evidence_models = [
        build_evidence_response(first, metadata=erm_meta[first.id]),
        build_evidence_response(second, metadata={}),
    ]
    expected_evidence_dicts = [
        evidence_response_to_content_dict(ev) for ev in expected_evidence_models
    ]

    assert live_done["evidence"] == [
        ev.model_dump(mode="json") for ev in expected_evidence_models
    ]
    assert live_done["content_parts"] == answer_content_parts(
        "Answer text.", expected_evidence_dicts
    )
    live_evidence = cast(list[dict[str, object]], live_done["evidence"])
    assert [ev["id"] for ev in live_evidence] == [
        str(first.id),
        str(second.id),
    ]
    source_parts = [
        part
        for part in cast(list[dict[str, object]], live_done["content_parts"])
        if part.get("type") == "source"
    ]
    assert source_parts[0]["title"] == "First Paper"
    assert source_parts[0]["filename"] == "first-paper.txt"
    assert (
        cast(dict[str, object], source_parts[0]["providerMetadata"])["evidentrag"]
        == live_evidence[0]
    )
    assert (
        cast(dict[str, object], source_parts[1]["providerMetadata"])["evidentrag"]
        == live_evidence[1]
    )
