from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from typing import Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis
from sqlalchemy import String, func, or_, select, update
from sqlalchemy import cast as sql_cast
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import selectinload

from app.api.dependencies import (
    RedisDep,
    SessionFactoryDep,
    get_llm_client,
    get_owner_id,
    get_session_factory,
    get_settings,
)
from app.api.schemas.threads import (
    AnswerResponse,
    MessageCreate,
    MessageResponse,
    SegmentResponse,
    ThreadCreate,
    ThreadDetailResponse,
    ThreadSummaryResponse,
    ThreadTurnResponse,
)
from app.api.sse.sse import redis_pubsub_stream, sse_event
from app.application.query_pipeline.content_parts import answer_content_parts
from app.application.query_pipeline.presentation import (
    build_done_sse_event,
    build_done_sse_payload,
    build_evidence_response,
    evidence_response_to_content_dict,
)
from app.core.logging import enrich_wide_event
from app.core.telemetry import inject_job_context, record_degradation
from app.infrastructure.db.job_lifecycle import (
    cancel_job,
    create_job,
    find_outstanding_job,
)
from app.infrastructure.db.job_payloads import query_job_payload
from app.infrastructure.db.models import (
    Answer,
    Evidence,
    JobRecord,
    Message,
    Segment,
    Thread,
)
from app.infrastructure.db.scopes import owned_evidence_ids, owned_evidence_stmt
from app.infrastructure.messaging.message_events import (
    mark_message_cancelled,
    message_events_channel,
)

router = APIRouter(prefix="/api/v1/threads", tags=["threads"])
logger = logging.getLogger(__name__)


async def _owned_thread(session, thread_id: UUID, owner_id: str) -> Thread:
    thread = await session.scalar(
        select(Thread).where(Thread.id == thread_id, Thread.owner_id == owner_id)
    )
    if thread is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"message": "Thread not found"},
        )
    return thread


_MARKDOWN_LINK_PATTERN = re.compile(r"!?\[([^\]]+)\]\([^)]+\)")
_MARKDOWN_PREFIX_PATTERN = re.compile(
    r"^\s{0,3}(?:#{1,6}\s*|>\s*|[-+*]\s+|\d+[.)]\s+|```\w*\s*)"
)
_MARKDOWN_TOKEN_PATTERN = re.compile(r"[`*_~|]")
_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
_WHITESPACE_PATTERN = re.compile(r"\s+")


def _plain_thread_title(value: str) -> str:
    for raw_line in value.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line = _MARKDOWN_LINK_PATTERN.sub(r"\1", line)
        line = _MARKDOWN_PREFIX_PATTERN.sub("", line)
        line = _HTML_TAG_PATTERN.sub("", line)
        line = _MARKDOWN_TOKEN_PATTERN.sub("", line)
        line = _WHITESPACE_PATTERN.sub(" ", line).strip().strip("\"'")
        if line:
            return line[:80].rstrip()
    return ""


async def _generate_thread_title(request: Request, content: str) -> str:
    llm_client = get_llm_client(request)
    fallback = _plain_thread_title(content) or "New Chat"
    if llm_client is None:
        return fallback

    messages = [
        {
            "role": "system",
            "content": (
                "Generate a concise chat thread title for the user's opening "
                "message. Return exactly one line of plain text under 8 words. "
                "Do not use Markdown, headings, bullets, pipes, code fences, "
                "asterisks, underscores, brackets, or quotes."
            ),
        },
        {"role": "user", "content": content},
    ]

    try:
        title = _plain_thread_title(await llm_client.generate(messages))
    except Exception:  # noqa: BLE001 - title generation is best effort
        return fallback

    return title or fallback


async def _persist_generated_thread_title(
    request: Request,
    *,
    thread_id: UUID,
    owner_id: str,
    content: str,
    fallback_title: str,
) -> None:
    try:
        generated_title = await _generate_thread_title(request, content)
        if generated_title == fallback_title:
            return
        session_factory = get_session_factory(request)
        async with session_factory() as session:
            await session.execute(
                update(Thread)
                .where(
                    Thread.id == thread_id,
                    Thread.owner_id == owner_id,
                    Thread.title == fallback_title,
                )
                .values(
                    title=generated_title,
                    updated_at=Thread.updated_at,
                )
            )
            await session.commit()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception(
            "Could not persist title for accepted Query",
            extra={"thread_id": str(thread_id)},
        )


def _schedule_thread_title_generation(
    background_tasks: BackgroundTasks | None,
    request: Request,
    *,
    thread_id: UUID,
    owner_id: str,
    content: str,
    fallback_title: str,
) -> None:
    if background_tasks is None:
        return
    background_tasks.add_task(
        _persist_generated_thread_title,
        request,
        thread_id=thread_id,
        owner_id=owner_id,
        content=content,
        fallback_title=fallback_title,
    )


_UNSET = object()


def _parse_trace_candidate_id(candidate: object) -> UUID | None:
    if not isinstance(candidate, dict):
        return None
    try:
        return UUID(str(candidate["evidence_id"]))
    except (KeyError, ValueError, TypeError):
        return None


def _extract_trace_candidate_ids(reasoning_trace: list | None) -> set[UUID]:
    candidate_ids: set[UUID] = set()
    for item in reasoning_trace or []:
        if not isinstance(item, dict) or item.get("type") != "retrieval":
            continue
        candidates = item.get("candidates")
        if not isinstance(candidates, list):
            continue
        for candidate in candidates:
            candidate_id = _parse_trace_candidate_id(candidate)
            if candidate_id is not None:
                candidate_ids.add(candidate_id)
    return candidate_ids


def _sanitize_reasoning_trace(
    reasoning_trace: list | None, owned_candidate_ids: set[UUID]
) -> list[dict[str, object]]:
    sanitized: list[dict[str, object]] = []
    for item in reasoning_trace or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "retrieval":
            sanitized.append(item)
            continue
        candidates = item.get("candidates")
        if not isinstance(candidates, list):
            continue
        safe_candidates = [
            candidate
            for candidate in candidates
            if _parse_trace_candidate_id(candidate) in owned_candidate_ids
        ]
        sanitized.append({**item, "candidates": safe_candidates})
    return sanitized


async def _load_message_answer(session, message_id: UUID) -> Answer | None:
    return await session.scalar(
        select(Answer)
        .options(selectinload(Answer.segments))
        .where(Answer.message_id == message_id)
    )


async def _build_answer_response(
    session,
    message: Message,
    *,
    owner_id: str,
    answer: Answer | None = None,
) -> AnswerResponse | None:
    if answer is None:
        answer = await _load_message_answer(session, message.id)
    if answer is None:
        return None

    responses = await _build_answer_responses(session, [answer], owner_id=owner_id)
    return responses[answer.message_id]


_THREAD_BATCH_SIZE = 500


@dataclass
class _AnswerReferences:
    segments: list[Segment]
    segment_evidence_ids: dict[UUID, list[UUID]]
    evidence_ids: list[UUID]


def _answer_references(answer: Answer) -> _AnswerReferences:
    ordered_segments = sorted(answer.segments, key=lambda item: item.segment_index)
    segment_evidence_ids: dict[UUID, list[UUID]] = {}
    for seg in ordered_segments:
        resolved: list[UUID] = []
        for eid in seg.evidence_ids:
            try:
                parsed_eid = UUID(eid) if not isinstance(eid, UUID) else eid
            except (ValueError, AttributeError) as exc:
                record_degradation(
                    "answer_segment_evidence_id",
                    segment_id=str(seg.id),
                    error_type=type(exc).__name__,
                )
                continue
            resolved.append(parsed_eid)
        segment_evidence_ids[seg.id] = resolved

    ordered_evidence_ids: list[UUID] = []
    seen_evidence_ids: set[UUID] = set()

    def _add_ordered_evidence_id(eid: UUID) -> None:
        if eid not in seen_evidence_ids:
            seen_evidence_ids.add(eid)
            ordered_evidence_ids.append(eid)

    retrieved_evidence_ids = (
        answer.extra.get("retrieved_evidence_ids", [])
        if isinstance(answer.extra, dict)
        else []
    )
    for raw_eid in retrieved_evidence_ids:
        try:
            _add_ordered_evidence_id(UUID(str(raw_eid)))
        except ValueError:
            continue

    for seg in ordered_segments:
        for parsed_eid in segment_evidence_ids[seg.id]:
            _add_ordered_evidence_id(parsed_eid)

    return _AnswerReferences(
        ordered_segments, segment_evidence_ids, ordered_evidence_ids
    )


async def _build_answer_responses(
    session, answers: list[Answer], *, owner_id: str
) -> dict[UUID, AnswerResponse]:
    references = {a.message_id: _answer_references(a) for a in answers}
    evidence_ids = {eid for ref in references.values() for eid in ref.evidence_ids}
    evidence_by_id: dict[UUID, Evidence] = {}
    for batch in batched(evidence_ids, _THREAD_BATCH_SIZE):
        evidence_rows = await session.scalars(
            owned_evidence_stmt(owner_id)
            .options(selectinload(Evidence.document))
            .where(Evidence.id.in_(batch))
        )
        evidence_by_id.update((row.id, row) for row in evidence_rows)

    # The evidence query already checked ownership for all requested IDs.
    owned_ids = set(evidence_by_id)
    trace_ids = {
        eid for a in answers for eid in _extract_trace_candidate_ids(a.reasoning_trace)
    }
    for batch in batched(trace_ids - evidence_ids, _THREAD_BATCH_SIZE):
        owned_ids.update(await owned_evidence_ids(session, owner_id, batch))

    return {
        answer.message_id: _render_answer(
            answer, references[answer.message_id], evidence_by_id, owned_ids
        )
        for answer in answers
    }


def _render_answer(
    answer: Answer,
    references: _AnswerReferences,
    evidence_by_id: dict[UUID, Evidence],
    owned_trace_candidate_ids: set[UUID],
) -> AnswerResponse:
    evidence_metadata = (
        answer.extra.get("evidence_metadata", {})
        if isinstance(answer.extra, dict)
        else {}
    )
    hydrated_evidence = [
        build_evidence_response(
            evidence_by_id[eid], metadata=evidence_metadata.get(str(eid), {}) or {}
        )
        for eid in references.evidence_ids
        if eid in evidence_by_id
    ]
    segments = [
        SegmentResponse(
            id=seg.id,
            segment_index=seg.segment_index,
            text=seg.text,
            evidence_ids=[
                evidence_id
                for evidence_id in references.segment_evidence_ids[seg.id]
                if evidence_id in evidence_by_id
            ],
            rating=cast(Literal["up", "down"] | None, seg.rating),
        )
        for seg in references.segments
    ]

    evidence_dicts = [evidence_response_to_content_dict(ev) for ev in hydrated_evidence]
    reasoning_trace = _sanitize_reasoning_trace(
        answer.reasoning_trace, owned_trace_candidate_ids
    )

    return AnswerResponse(
        id=answer.id,
        message_id=answer.message_id,
        full_text=answer.full_text,
        reasoning_trace=reasoning_trace,
        segments=segments,
        evidence=hydrated_evidence,
        content_parts=answer_content_parts(answer.full_text, evidence_dicts),
        context_usage=(
            answer.extra.get("context_usage")
            if isinstance(answer.extra, dict)
            else None
        ),
    )


async def _build_message_response(
    session,
    message: Message,
    *,
    owner_id: str,
    answer: Answer | None | object = _UNSET,
) -> MessageResponse:
    if message.role == "assistant":
        resolved_answer = (
            await _load_message_answer(session, message.id)
            if answer is _UNSET
            else cast(Answer | None, answer)
        )
        answer_response = (
            await _build_answer_response(
                session, message, owner_id=owner_id, answer=resolved_answer
            )
            if resolved_answer is not None
            else None
        )
    else:
        answer_response = None
    return _message_response(message, answer_response)


def _message_response(
    message: Message, answer_response: AnswerResponse | None
) -> MessageResponse:
    return MessageResponse(
        id=message.id,
        thread_id=message.thread_id,
        reply_to_message_id=message.reply_to_message_id,
        position=message.position,
        role=message.role,
        content_text=(
            answer_response.full_text
            if answer_response is not None
            else message.content_text
        ),
        status=message.status,
        selected_route=message.selected_route,
        sub_queries=list(message.sub_queries or []),
        error_message=message.error_message,
        created_at=message.created_at,
        updated_at=message.updated_at,
        completed_at=message.completed_at,
        answer=answer_response,
    )


def _thread_summary_response(thread: Thread) -> ThreadSummaryResponse:
    return ThreadSummaryResponse(
        id=thread.id,
        title=thread.title,
        summary=thread.summary,
        created_at=thread.created_at,
        updated_at=thread.updated_at,
    )


async def _thread_turn_response(
    session,
    thread: Thread,
    user_message: Message,
    assistant_message: Message,
    *,
    owner_id: str,
) -> ThreadTurnResponse:
    return ThreadTurnResponse(
        thread=_thread_summary_response(thread),
        user_message=await _build_message_response(
            session, user_message, owner_id=owner_id, answer=None
        ),
        assistant_message=await _build_message_response(
            session, assistant_message, owner_id=owner_id, answer=None
        ),
    )


async def _replay_terminal_message_event(
    request: Request,
    thread_id: UUID,
    message_id: UUID,
    *,
    owner_id: str,
) -> str | None:
    session_factory = get_session_factory(request)
    async with session_factory() as session:
        message = await session.scalar(
            select(Message)
            .join(Thread, Thread.id == Message.thread_id)
            .where(
                Message.id == message_id,
                Message.thread_id == thread_id,
                Thread.owner_id == owner_id,
            )
        )
        if message is None or message.role != "assistant":
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

        if message.status == "cancelled":
            return sse_event(
                "done",
                build_done_sse_payload(
                    thread_id=thread_id,
                    message_id=message.id,
                    cancelled=True,
                ),
            )

        if message.status == "failed":
            return sse_event(
                "done",
                build_done_sse_payload(
                    thread_id=thread_id,
                    message_id=message.id,
                    error=True,
                    error_message=message.error_message or "Message failed",
                ),
            )

        if message.status != "completed":
            return None

        answer = await _build_answer_response(session, message, owner_id=owner_id)
        return sse_event(
            "done",
            build_done_sse_payload(
                thread_id=thread_id,
                message_id=message.id,
                answer=answer,
            ),
        )


async def _message_events_stream(
    request: Request,
    thread_id: UUID,
    message_id: UUID,
    *,
    owner_id: str,
    redis: Redis,
) -> AsyncIterator[str]:
    async def reconcile_message_state() -> tuple[list[str], bool]:
        replayed_event = await _replay_terminal_message_event(
            request, thread_id, message_id, owner_id=owner_id
        )
        return (
            [replayed_event] if replayed_event is not None else [],
            replayed_event is not None,
        )

    channel = message_events_channel(message_id)
    # Flush SSE headers immediately so EventSource.onopen does not block
    # waiting for the worker's first published event (route_selected).
    yield ": connected\n\n"
    async for event in redis_pubsub_stream(
        redis,
        channel,
        reconcile_state=reconcile_message_state,
        terminal_events=("done", "error"),
    ):
        yield event


async def _next_position(session, thread_id: UUID) -> int:
    return (
        await session.scalar(
            select(func.coalesce(func.max(Message.position) + 1, 0)).where(
                Message.thread_id == thread_id
            )
        )
    ) or 0


async def _create_turn(
    session, *, thread: Thread, content: str
) -> tuple[Message, Message]:
    user_position = await _next_position(session, thread.id)
    user_message = Message(
        thread_id=thread.id,
        position=user_position,
        role="user",
        content_text=content,
        status="completed",
    )
    session.add(user_message)
    await session.flush()

    assistant_message = Message(
        thread_id=thread.id,
        reply_to_message_id=user_message.id,
        position=user_position + 1,
        role="assistant",
        content_text="",
        status="pending",
        sub_queries=[],
    )
    session.add(assistant_message)
    await session.flush()
    return user_message, assistant_message


async def _submit_thread_turn(
    request: Request,
    *,
    owner_id: str,
    content: str,
    thread_id: UUID | None = None,
    action: str,
    background_tasks: BackgroundTasks | None = None,
) -> ThreadTurnResponse:
    outbox_dispatch = getattr(request.app.state, "outbox_dispatch", None)
    if outbox_dispatch is None or not getattr(outbox_dispatch, "available", False):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"message": "Message processing is unavailable"},
        )

    session_factory = get_session_factory(request)
    messaging = get_settings(request).messaging
    admission_enabled = messaging.query_admission_enabled
    fallback_title: str | None = None
    async with session_factory() as session:
        if admission_enabled:
            # Serialize admission transactions across API replicas. Job lifecycle
            # state is authoritative, so retries remain counted and terminal jobs
            # release capacity without a separate counter to reconcile.
            await session.execute(select(func.pg_advisory_xact_lock(734921046)))

        if thread_id is None:
            fallback_title = _plain_thread_title(content) or "New Chat"
            thread = Thread(
                owner_id=owner_id,
                title=fallback_title,
                summary="",
            )
            session.add(thread)
            await session.flush()
        else:
            # Validate ownership before checking per-thread capacity, so admission
            # cannot reveal activity for a thread the caller does not own.
            thread = await _owned_thread(session, thread_id, owner_id)

        if admission_enabled:
            assert messaging.query_global_limit is not None
            assert messaging.query_per_owner_limit is not None
            outstanding = JobRecord.status.in_(("queued", "running"))
            global_count = await session.scalar(
                select(func.count())
                .select_from(JobRecord)
                .where(JobRecord.job_type == "query", outstanding)
            )
            owner_count = await session.scalar(
                select(func.count())
                .select_from(JobRecord)
                .where(
                    JobRecord.job_type == "query",
                    outstanding,
                    JobRecord.owner_id == owner_id,
                )
            )
            unattributed_count = await session.scalar(
                select(func.count())
                .select_from(JobRecord)
                .where(
                    JobRecord.job_type == "query",
                    outstanding,
                    JobRecord.owner_id.is_(None),
                )
            )
            thread_count = 0
            unattributed_thread_count = 0
            mismatched_thread_count = 0
            if thread_id is not None:
                payload_thread_id = JobRecord.payload["thread_id"].astext
                thread_count = await session.scalar(
                    select(func.count())
                    .select_from(JobRecord)
                    .outerjoin(
                        Message,
                        JobRecord.payload["message_id"].astext
                        == sql_cast(Message.id, String),
                    )
                    .where(
                        JobRecord.job_type == "query",
                        outstanding,
                        JobRecord.owner_id == owner_id,
                        or_(
                            payload_thread_id == str(thread_id),
                            Message.thread_id == thread_id,
                        ),
                    )
                )
                unattributed_thread_count = await session.scalar(
                    select(func.count())
                    .select_from(JobRecord)
                    .outerjoin(
                        Message,
                        JobRecord.payload["message_id"].astext
                        == sql_cast(Message.id, String),
                    )
                    .where(
                        JobRecord.job_type == "query",
                        outstanding,
                        JobRecord.owner_id == owner_id,
                        Message.id.is_(None),
                        or_(
                            payload_thread_id.is_(None),
                            ~payload_thread_id.op("~")(
                                r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
                                r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                                r"[0-9a-fA-F]{12}$"
                            ),
                        ),
                    )
                )
                mismatched_thread_count = await session.scalar(
                    select(func.count())
                    .select_from(JobRecord)
                    .join(
                        Message,
                        JobRecord.payload["message_id"].astext
                        == sql_cast(Message.id, String),
                    )
                    .where(
                        JobRecord.job_type == "query",
                        outstanding,
                        JobRecord.owner_id == owner_id,
                        payload_thread_id.is_not(None),
                        payload_thread_id != sql_cast(Message.thread_id, String),
                    )
                )
            if (
                (global_count or 0) >= messaging.query_global_limit
                or (owner_count or 0) >= messaging.query_per_owner_limit
                or (unattributed_count or 0) > 0
                or (thread_count or 0) > 0
                or (unattributed_thread_count or 0) > 0
                or (mismatched_thread_count or 0) > 0
            ):
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail={"message": "Query capacity is full"},
                )

        user_message, assistant_message = await _create_turn(
            session, thread=thread, content=content
        )
        trace_context = inject_job_context()
        payload = dict(
            query_job_payload(
                message_id=assistant_message.id,
                trace_context=trace_context,
            )
        )
        if admission_enabled:
            payload["thread_id"] = str(thread.id)
        await create_job(
            session,
            job_type="query",
            owner_id=owner_id,
            payload=payload,
        )
        await session.commit()
        wake_outbox = getattr(outbox_dispatch, "wake", None)
        if callable(wake_outbox):
            wake_outbox()
        await session.refresh(thread)
        await session.refresh(user_message)
        await session.refresh(assistant_message)
        turn_response = await _thread_turn_response(
            session,
            thread,
            user_message,
            assistant_message,
            owner_id=owner_id,
        )

    if fallback_title is not None:
        _schedule_thread_title_generation(
            background_tasks,
            request,
            thread_id=turn_response.thread.id,
            owner_id=owner_id,
            content=content,
            fallback_title=fallback_title,
        )

    enrich_wide_event(
        action=action,
        thread={
            "id": str(turn_response.thread.id),
            "user_message_id": str(turn_response.user_message.id),
            "assistant_message_id": str(turn_response.assistant_message.id),
            "content_length": len(content),
        },
    )
    return turn_response


@router.post("", response_model=ThreadTurnResponse, status_code=status.HTTP_201_CREATED)
async def create_thread(
    payload: ThreadCreate,
    request: Request,
    background_tasks: BackgroundTasks,
    owner_id: str = Depends(get_owner_id),
) -> ThreadTurnResponse:
    return await _submit_thread_turn(
        request,
        owner_id=owner_id,
        content=payload.content,
        action="thread.create",
        background_tasks=background_tasks,
    )


@router.get("", response_model=list[ThreadSummaryResponse])
async def list_threads(
    session_factory: SessionFactoryDep,
    limit: int = 100,
    offset: int = 0,
    owner_id: str = Depends(get_owner_id),
) -> list[ThreadSummaryResponse]:
    if not 1 <= limit <= 100 or offset < 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": "limit must be 1..100 and offset must be non-negative"},
        )
    async with session_factory() as session:
        result = await session.execute(
            select(Thread)
            .where(Thread.owner_id == owner_id)
            .order_by(Thread.updated_at.desc(), Thread.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
        threads = [_thread_summary_response(thread) for thread in result.scalars()]
        enrich_wide_event(
            action="thread.list",
            result_count=len(threads),
            pagination={"limit": limit, "offset": offset},
        )
        return threads


@router.get("/{thread_id}", response_model=ThreadDetailResponse)
async def get_thread(
    thread_id: UUID,
    session_factory: SessionFactoryDep,
    owner_id: str = Depends(get_owner_id),
) -> ThreadDetailResponse:
    async with session_factory() as session:
        thread = await session.scalar(
            select(Thread)
            .options(selectinload(Thread.messages))
            .where(Thread.id == thread_id, Thread.owner_id == owner_id)
        )
        if thread is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"message": "Thread not found"},
            )

        ordered_messages = sorted(thread.messages, key=lambda message: message.position)
        enrich_wide_event(
            action="thread.get",
            thread={"id": str(thread_id), "message_count": len(ordered_messages)},
        )
        assistant_message_ids = [
            message.id for message in ordered_messages if message.role == "assistant"
        ]
        answers: list[Answer] = []
        for batch in batched(assistant_message_ids, _THREAD_BATCH_SIZE):
            answer_rows = await session.scalars(
                select(Answer)
                .options(selectinload(Answer.segments))
                .where(Answer.message_id.in_(batch))
            )
            answers.extend(answer_rows)
        responses = await _build_answer_responses(session, answers, owner_id=owner_id)

        return ThreadDetailResponse(
            **_thread_summary_response(thread).model_dump(),
            messages=[
                _message_response(message, responses.get(message.id))
                for message in ordered_messages
            ],
        )


@router.post(
    "/{thread_id}/messages",
    response_model=ThreadTurnResponse,
    status_code=status.HTTP_201_CREATED,
)
async def append_message(
    thread_id: UUID,
    payload: MessageCreate,
    request: Request,
    owner_id: str = Depends(get_owner_id),
) -> ThreadTurnResponse:
    return await _submit_thread_turn(
        request,
        owner_id=owner_id,
        content=payload.content,
        thread_id=thread_id,
        action="thread.message.create",
    )


@router.post(
    "/{thread_id}/messages/{message_id}/stop",
    response_model=MessageResponse,
)
async def stop_message(
    thread_id: UUID,
    message_id: UUID,
    request: Request,
    session_factory: SessionFactoryDep,
    owner_id: str = Depends(get_owner_id),
) -> MessageResponse:
    async with session_factory() as session:
        await _owned_thread(session, thread_id, owner_id)
        message = await session.scalar(
            select(Message).where(
                Message.id == message_id, Message.thread_id == thread_id
            )
        )
        if message is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"message": "Message not found"},
            )
        if message.role != "assistant":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": "Only assistant messages can be stopped"},
            )
        if message.status not in ("pending", "running"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": "Message has no outstanding work"},
            )

        job = await find_outstanding_job(session, message_id=message.id)
        if job is None or not await cancel_job(session, job_id=job.id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": "Message has no outstanding work"},
            )

        cancelled = await session.execute(
            update(Message)
            .where(
                Message.id == message.id,
                Message.status.in_(("pending", "running")),
            )
            .values(
                status="cancelled",
                completed_at=datetime.now(UTC),
                error_message=None,
            )
        )
        if cast(CursorResult[Any], cancelled).rowcount != 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": "Message has no outstanding work"},
            )
        await session.commit()
        await session.refresh(message)
        response = await _build_message_response(
            session, message, owner_id=owner_id, answer=None
        )

    redis = getattr(request.app.state, "redis", None)
    if redis is not None:
        try:
            await mark_message_cancelled(redis, message.id)
            await redis.publish(
                message_events_channel(message.id),
                build_done_sse_event(
                    thread_id=thread_id,
                    message_id=message.id,
                    cancelled=True,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - event publishing is best effort
            record_degradation(
                "message_event_publish",
                message_id=str(message.id),
                published_event="done",
                error_type=type(exc).__name__,
            )

    enrich_wide_event(
        action="thread.message.stop",
        thread={"id": str(thread_id), "message_id": str(message_id)},
    )
    return response


@router.get("/{thread_id}/messages/{message_id}/events")
async def get_message_events(
    thread_id: UUID,
    message_id: UUID,
    request: Request,
    session_factory: SessionFactoryDep,
    redis: RedisDep,
    owner_id: str = Depends(get_owner_id),
) -> StreamingResponse:
    async with session_factory() as session:
        await _owned_thread(session, thread_id, owner_id)
        message = await session.scalar(
            select(Message).where(
                Message.id == message_id, Message.thread_id == thread_id
            )
        )
        if message is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"message": "Message not found"},
            )
    enrich_wide_event(
        action="thread.message.events",
        thread={"id": str(thread_id), "message_id": str(message_id)},
    )
    return StreamingResponse(
        _message_events_stream(
            request, thread_id, message_id, owner_id=owner_id, redis=redis
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
