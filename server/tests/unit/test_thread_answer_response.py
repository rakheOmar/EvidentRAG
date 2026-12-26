from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import Select

from app.api.routes.threads import (
    _build_answer_response,
    _build_answer_responses,
    _build_message_response,
)
from app.api.schemas.threads import AnswerResponse, EvidenceResponse
from app.application.query_pipeline.content_parts import answer_content_parts
from app.application.query_pipeline.presentation import (
    build_done_sse_payload,
    build_evidence_response,
    build_live_evidence_dict,
    evidence_response_to_content_dict,
    format_evidence_asset_url,
)
from app.infrastructure.db.models import (
    Answer,
    Document,
    Evidence,
    Message,
    Segment,
)


def _extract_owner_and_ids(statement: Select[Any]) -> tuple[str | None, set[uuid.UUID]]:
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


class _AnswerGraphSession:
    def __init__(
        self,
        answer: Answer,
        evidence_by_id: dict[uuid.UUID, Evidence],
        *,
        owned_evidence_ids: set[uuid.UUID] | None = None,
        owner_id: str = "demo-owner",
        reverse_evidence: bool = False,
    ) -> None:
        self._answer = answer
        self.requested_ids: list[set[uuid.UUID]] = []
        self._evidence_by_id = evidence_by_id
        self._owner_id = owner_id
        self._reverse_evidence = reverse_evidence
        self._owned_evidence_ids = (
            set(evidence_by_id)
            if owned_evidence_ids is None
            else set(owned_evidence_ids)
        )

    async def scalar(self, statement: Select[Any]) -> object | None:
        entity = statement.column_descriptions[0].get("entity")
        if entity is Answer:
            return self._answer
        if entity is Evidence:
            requested_owner, ids = _extract_owner_and_ids(statement)
            if requested_owner is None or requested_owner != self._owner_id:
                return None
            for eid in ids:
                if eid in self._owned_evidence_ids and eid in self._evidence_by_id:
                    return self._evidence_by_id[eid]
        return None

    async def scalars(self, statement: Select[Any]) -> object:
        requested_owner, ids = _extract_owner_and_ids(statement)
        self.requested_ids.append(ids)
        if requested_owner is None or requested_owner != self._owner_id:
            return []
        matching_owned = ids & self._owned_evidence_ids
        if (
            len(statement.selected_columns) == 1
            and next(iter(statement.selected_columns)).name == "id"
        ):
            return list(matching_owned)
        rows = [
            evidence
            for evidence in self._evidence_by_id.values()
            if evidence.id in matching_owned
        ]
        if self._reverse_evidence:
            rows.reverse()
        return rows


class _NullAnswerSession:
    def __init__(self) -> None:
        self.scalar_calls = 0

    async def scalar(self, statement: object) -> None:
        self.scalar_calls += 1


def _make_graph() -> tuple[
    Message, Answer, dict[uuid.UUID, Evidence], uuid.UUID, uuid.UUID, uuid.UUID
]:
    doc = Document(
        id=uuid.uuid4(),
        title="BERT Paper",
        slug="bert-paper",
        source_path="/corpus/bert.pdf",
        source_type="pdf",
        source_id=uuid.uuid4(),
        content_hash="h1",
        page_count=12,
    )
    ev_one = uuid.uuid4()
    ev_two = uuid.uuid4()
    missing = uuid.uuid4()
    evidence = {
        ev_one: Evidence(
            id=ev_one,
            document_id=doc.id,
            document=doc,
            locator="loc-1",
            content="BERT uses bidirectional transformers.",
            content_hash="c1",
            context_header="Section 1",
            page=1,
            chunk_index=0,
            token_count=10,
            extra={"asset_key": "assets/doc/1.png", "kind": "image"},
        ),
        ev_two: Evidence(
            id=ev_two,
            document_id=doc.id,
            document=doc,
            locator="loc-2",
            content="GLUE benchmarks measure language understanding.",
            content_hash="c2",
            context_header="Section 2",
            page=2,
            chunk_index=1,
            token_count=10,
            extra={},
        ),
    }
    answer = Answer(
        id=uuid.uuid4(),
        message_id=uuid.uuid4(),
        full_text="BERT improves language understanding.",
        reasoning_trace=[{"content": "step 1"}],
        extra={
            "evidence_metadata": {
                str(ev_one): {"erm_state": "boost", "erm_multiplier": 2.0}
            },
            "retrieved_evidence_ids": [str(ev_one), str(ev_two)],
        },
        segments=[
            Segment(
                id=uuid.uuid4(),
                answer_id=uuid.uuid4(),
                segment_index=0,
                text="BERT is bidirectional.",
                evidence_ids=[str(ev_one), str(ev_two), str(missing)],
                rating="up",
            ),
            Segment(
                id=uuid.uuid4(),
                answer_id=uuid.uuid4(),
                segment_index=1,
                text="It scores well on GLUE.",
                evidence_ids=[str(ev_two)],
                rating=None,
            ),
        ],
    )
    message = Message(id=answer.message_id, role="assistant")
    return message, answer, evidence, ev_one, ev_two, missing


@pytest.mark.asyncio
async def test_batch_answers_bound_queries_and_reject_foreign_rows_across_batches() -> (
    None
):
    _, answer, evidence, one, two, missing = _make_graph()
    retrieved = [one, *(uuid.uuid4() for _ in range(498)), two, missing]
    candidates = [uuid.uuid4() for _ in range(501)]
    answer.extra = {"retrieved_evidence_ids": [str(eid) for eid in retrieved]}
    answer.reasoning_trace = [
        {
            "type": "retrieval",
            "candidates": [
                {"evidence_id": str(eid)} for eid in [two, *candidates, one]
            ],
        }
    ]
    session = _AnswerGraphSession(
        answer, evidence, owned_evidence_ids={one, candidates[-1]}
    )
    responses = await _build_answer_responses(session, [answer], owner_id="demo-owner")

    assert [len(ids) for ids in session.requested_ids] == [500, 1, 500, 1]
    result = responses[answer.message_id]
    assert [item.id for item in result.evidence] == [one]
    assert [segment.evidence_ids for segment in result.segments] == [[one], []]
    assert result.reasoning_trace == [
        {
            "type": "retrieval",
            "candidates": [
                {"evidence_id": str(candidates[-1])},
                {"evidence_id": str(one)},
            ],
        }
    ]


@pytest.mark.asyncio
async def test_batch_answers_share_owned_rows_but_keep_individual_metadata() -> None:
    _, first, evidence, one, two, missing = _make_graph()
    candidate = uuid.uuid4()
    second = Answer(
        id=uuid.uuid4(),
        message_id=uuid.uuid4(),
        full_text="Second answer.",
        extra={
            "retrieved_evidence_ids": [str(one)],
            "evidence_metadata": {str(one): {"erm_multiplier": 0.5}},
        },
        reasoning_trace=[
            {
                "type": "retrieval",
                "candidates": [
                    {"evidence_id": str(eid)} for eid in (two, candidate, missing)
                ],
            }
        ],
        segments=[],
    )
    session = _AnswerGraphSession(
        first, evidence, owned_evidence_ids={one, two, candidate}
    )
    responses = await _build_answer_responses(
        session, [first, second], owner_id="demo-owner"
    )
    assert session.requested_ids == [{one, two, missing}, {candidate}]
    assert responses[first.message_id].evidence[0].erm_multiplier == 2.0
    result = responses[second.message_id]
    assert [item.id for item in result.evidence] == [one]
    assert result.evidence[0].erm_multiplier == 0.5
    assert result.reasoning_trace == [
        {
            "type": "retrieval",
            "candidates": [{"evidence_id": str(eid)} for eid in (two, candidate)],
        }
    ]


@pytest.mark.asyncio
async def test_build_answer_response_returns_none_without_answer() -> None:
    message = Message(id=uuid.uuid4(), role="assistant")

    result = await _build_answer_response(
        _NullAnswerSession(), message, owner_id="demo-owner"
    )

    assert result is None


@pytest.mark.asyncio
async def test_build_answer_response_assembles_segments_evidence_and_erm_metadata() -> (
    None
):
    message, answer, evidence, ev_one, ev_two, missing = _make_graph()
    session = _AnswerGraphSession(answer, evidence)

    result = await _build_answer_response(session, message, owner_id="demo-owner")

    assert result is not None
    assert result.full_text == answer.full_text
    assert result.reasoning_trace == [{"content": "step 1"}]
    assert len(result.segments) == 2

    assert result.segments[0].evidence_ids == [ev_one, ev_two]
    assert len(result.evidence) == 2
    evidence_ids_in_response = {str(ev.id) for ev in result.evidence}
    assert str(ev_one) in evidence_ids_in_response
    assert str(ev_two) in evidence_ids_in_response
    assert str(missing) not in evidence_ids_in_response

    ev_one_response = next(ev for ev in result.evidence if str(ev.id) == str(ev_one))
    assert ev_one_response.erm_state == "boost"
    assert ev_one_response.erm_multiplier == 2.0
    assert ev_one_response.asset_url == (
        f"/api/v1/documents/{evidence[ev_one].document_id}/assets/1.png"
    )
    assert isinstance(result.content_parts, list)


@pytest.mark.asyncio
async def test_build_answer_response_preserves_owned_trace_candidates_and_filters_foreign() -> (
    None
):
    message, answer, evidence, ev_one, ev_two, _missing = _make_graph()
    owned_unselected = uuid.uuid4()
    foreign_candidate = uuid.uuid4()
    owned_keys = {*evidence.keys(), owned_unselected}
    evidence[foreign_candidate] = Evidence(
        id=foreign_candidate,
        document_id=evidence[ev_one].document_id,
        document=evidence[ev_one].document,
        locator="loc-foreign",
        content="Foreign secret.",
        content_hash="c-foreign",
        context_header="Foreign",
        page=1,
        chunk_index=9,
        token_count=4,
        extra={},
    )
    answer.segments[0].evidence_ids.append(str(foreign_candidate))
    answer.reasoning_trace = [
        {"type": "step", "text": "Step 1"},
        {
            "type": "retrieval",
            "label": "Candidates",
            "candidates": [
                {"evidence_id": str(ev_one), "snippet": "cited"},
                {"evidence_id": str(owned_unselected), "snippet": "owned candidate"},
                {"evidence_id": str(foreign_candidate), "snippet": "foreign secret"},
                {"evidence_id": "not-a-uuid", "snippet": "bad id"},
            ],
        },
    ]
    session = _AnswerGraphSession(
        answer,
        evidence,
        owned_evidence_ids=owned_keys,
    )

    result = await _build_answer_response(session, message, owner_id="demo-owner")

    assert result is not None
    assert result.segments[0].evidence_ids == [ev_one, ev_two]
    assert result.reasoning_trace == [
        {"type": "step", "text": "Step 1"},
        {
            "type": "retrieval",
            "label": "Candidates",
            "candidates": [
                {"evidence_id": str(ev_one), "snippet": "cited"},
                {"evidence_id": str(owned_unselected), "snippet": "owned candidate"},
            ],
        },
    ]
    assert {ev.id for ev in result.evidence} == {ev_one, ev_two}


@pytest.mark.asyncio
async def test_build_message_response_loads_answer_when_omitted_and_skips_when_explicit_none() -> (
    None
):
    message, answer, evidence, _ev_one, _ev_two, _missing = _make_graph()
    now = datetime.now(UTC)
    message.thread_id = uuid.uuid4()
    message.position = 1
    message.status = "completed"
    message.created_at = now
    message.updated_at = now
    message.content_text = ""
    session = _AnswerGraphSession(answer, evidence)

    loaded = await _build_message_response(session, message, owner_id="demo-owner")
    assert loaded.content_text == answer.full_text
    assert loaded.answer is not None
    assert loaded.answer.id == answer.id

    null_session = _NullAnswerSession()
    explicit_none = await _build_message_response(
        null_session, message, owner_id="demo-owner", answer=None
    )
    assert explicit_none.content_text == ""
    assert explicit_none.answer is None
    assert null_session.scalar_calls == 0


def test_presentation_helpers_build_asset_url_and_done_payloads() -> None:
    doc_id = uuid.uuid4()
    thread_id = uuid.uuid4()
    message_id = uuid.uuid4()
    answer_id = uuid.uuid4()

    assert format_evidence_asset_url(doc_id, None) is None
    assert (
        format_evidence_asset_url(doc_id, "assets/doc/page-0.png")
        == f"/api/v1/documents/{doc_id}/assets/page-0.png"
    )

    err_payload = build_done_sse_payload(
        thread_id=thread_id,
        message_id=message_id,
        error=True,
        error_message="Boom",
    )
    assert err_payload == {
        "thread_id": str(thread_id),
        "message_id": str(message_id),
        "content_parts": [],
        "error": True,
        "error_message": "Boom",
    }

    empty_payload = build_done_sse_payload(thread_id=thread_id, message_id=message_id)
    assert empty_payload == {
        "thread_id": str(thread_id),
        "message_id": str(message_id),
        "content_parts": [],
        "error": False,
    }

    answer_response = AnswerResponse(
        id=answer_id,
        message_id=message_id,
        full_text="Answer text",
        reasoning_trace=[],
        segments=[],
        evidence=[
            EvidenceResponse(
                id=uuid.uuid4(),
                content="text",
                context_header="ctx",
                document_title="Doc",
                document_slug="doc",
                page=1,
            )
        ],
        content_parts=[{"type": "text", "text": "Answer text"}],
        context_usage=None,
    )
    replay_payload = build_done_sse_payload(
        thread_id=thread_id, message_id=message_id, answer=answer_response
    )
    assert replay_payload["thread_id"] == str(thread_id)
    assert replay_payload["message_id"] == str(message_id)
    assert replay_payload["full_text"] == "Answer text"
    assert replay_payload["error"] is False

    live_payload = build_done_sse_payload(
        thread_id=thread_id,
        message_id=message_id,
        answer={
            "id": str(answer_id),
            "full_text": "Live text",
            "reasoning_trace": [],
            "segments": [],
            "evidence": [],
            "context_usage": {},
        },
    )
    assert live_payload["content_parts"] == [{"type": "text", "text": "Live text"}]
    assert live_payload["error"] is False


@pytest.mark.asyncio
async def test_build_answer_response_preserves_deterministic_evidence_order() -> None:
    message, answer, evidence, ev_one, ev_two, _missing = _make_graph()
    ev_three = uuid.uuid4()
    doc = evidence[ev_one].document
    evidence[ev_three] = Evidence(
        id=ev_three,
        document_id=doc.id,
        document=doc,
        locator="loc-3",
        content="Third cited passage.",
        content_hash="c3",
        context_header="Section 3",
        page=3,
        chunk_index=2,
        token_count=10,
        extra={},
    )
    answer.extra = {
        "evidence_metadata": {
            str(ev_one): {"erm_state": "boost", "erm_multiplier": 2.0}
        },
        "retrieved_evidence_ids": [str(ev_two), str(ev_one)],
    }
    answer.segments[1].evidence_ids = [str(ev_three), str(ev_two)]
    session = _AnswerGraphSession(answer, evidence, reverse_evidence=True)

    result = await _build_answer_response(session, message, owner_id="demo-owner")

    assert result is not None
    assert [ev.id for ev in result.evidence] == [ev_two, ev_one, ev_three]
    source_ids = [
        part["id"]
        for part in (result.content_parts or [])
        if part.get("type") == "source"
    ]
    assert source_ids == [str(ev_two), str(ev_one), str(ev_three)]


def test_live_and_replay_done_payloads_have_identical_evidence_and_content_parts() -> (
    None
):
    message, answer, evidence, ev_one, ev_two, _missing = _make_graph()
    evidence[ev_one].extra = {
        "asset_key": "assets/doc/1.png",
        "kind": "visual",
        "bounding_box": {"x": 0.2, "y": 0.3, "width": 0.4, "height": 0.5},
    }
    meta = {ev_one: {"erm_state": "boost", "erm_multiplier": 2.0}}

    live_evidence = [
        build_live_evidence_dict(evidence[ev_one], metadata=meta[ev_one]),
        build_live_evidence_dict(evidence[ev_two]),
    ]
    thread_id = uuid.uuid4()
    live_done = build_done_sse_payload(
        thread_id=thread_id,
        message_id=message.id,
        answer={
            "id": str(answer.id),
            "full_text": answer.full_text,
            "reasoning_trace": [],
            "segments": [],
            "evidence": live_evidence,
            "context_usage": {},
        },
    )

    replay_evidence = [
        build_evidence_response(evidence[ev_one], metadata=meta[ev_one]),
        build_evidence_response(evidence[ev_two]),
    ]
    replay_answer = AnswerResponse(
        id=answer.id,
        message_id=message.id,
        full_text=answer.full_text,
        reasoning_trace=[],
        segments=[],
        evidence=replay_evidence,
        content_parts=answer_content_parts(
            answer.full_text,
            [evidence_response_to_content_dict(ev) for ev in replay_evidence],
        ),
        context_usage={},
    )
    replay_done = build_done_sse_payload(
        thread_id=thread_id,
        message_id=message.id,
        answer=replay_answer,
    )

    assert live_done["evidence"] == replay_done["evidence"]
    assert live_done["content_parts"] == replay_done["content_parts"]
