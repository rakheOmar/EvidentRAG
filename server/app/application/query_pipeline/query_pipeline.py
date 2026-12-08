from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from time import perf_counter
from typing import Literal, cast

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload

from app.application.query_pipeline.answer_generation import AnswerGenerator
from app.application.query_pipeline.content_parts import reasoning_part
from app.application.query_pipeline.conversation_context import ConversationMemory
from app.application.query_pipeline.errors import (
    AnswerGenerationError,
    NonRetryablePipelineError,
    NoRelevantEvidenceError,
)
from app.application.query_pipeline.presentation import (
    build_done_sse_payload,
    build_sse_event,
)
from app.application.query_pipeline.retrieval import EvidenceRetriever, load_evidence
from app.core.logging import enrich_wide_event
from app.core.provider_workload import query_provider_workload
from app.core.telemetry import record_degradation
from app.infrastructure.db.job_lifecycle import (
    JobLease,
    StaleJobAttemptError,
    renew_job_lease,
)
from app.infrastructure.db.models import (
    Message,
    MessageEvidenceCandidate,
    Thread,
)
from app.infrastructure.llm.context_manager import ContextManager
from app.infrastructure.messaging.message_events import (
    is_message_cancelled,
    message_events_channel,
)

MARKDOWN_SEGMENT_INSTRUCTION = (
    'Each object must have a "text" key and an "evidence_ids" key. '
    "Use one complete Markdown block or one plain-language sentence/phrase per object. "
    "Never split a Markdown construct across objects: headings, tables, lists, fenced code blocks, and display math must each remain structurally valid when objects are concatenated in order. "
    "Use blank lines around Markdown blocks, keep a table heading on its own line before its separator row, and keep every fenced code block complete in one object. "
    "Plain-language segments must use proper capitalization and punctuation. "
)


SIMPLE_SYSTEM_PROMPT = (
    "Answer the question using ONLY the provided evidence. "
    "If the evidence does not contain the answer, respond with [] (empty array). "
    "Respond ONLY with a valid JSON array and no other text. "
    "Do not include text outside the JSON array. Markdown is allowed inside text "
    "strings, including headings, lists, tables, fenced code blocks, and LaTeX math. "
    "Never emit Markdown image syntax; EvidentRAG attaches retrieved images itself. "
    "Escape JSON characters correctly. "
    + MARKDOWN_SEGMENT_INSTRUCTION
    + "Each evidence_ids value must list the evidence IDs that support its text. "
    "If a segment uses no evidence (e.g. connective text), use an empty array []. "
    "Example: "
    '[{"text": "This first claim", "evidence_ids": ["uuid1"]}, '
    '{"text": " is supported by different evidence.", "evidence_ids": ["uuid2"]}]'
)

MULTI_HOP_SYSTEM_PROMPT = (
    "Answer the original question using the chain of reasoning and evidence provided below. "
    "Synthesize the intermediate answers into a coherent final answer. "
    "Respond ONLY with a valid JSON array and no other text. "
    "Do not include text outside the JSON array. Markdown is allowed inside text "
    "strings, including headings, lists, tables, fenced code blocks, and LaTeX math. "
    "Never emit Markdown image syntax; EvidentRAG attaches retrieved images itself. "
    "Escape JSON characters correctly. "
    + MARKDOWN_SEGMENT_INSTRUCTION
    + "Each evidence_ids value must list the evidence IDs that support its text. "
    "If a segment uses no evidence (e.g. connective text), use an empty array []. "
    "Example: "
    '[{"text": "First finding", "evidence_ids": ["uuid1"]}, '
    '{"text": " which connects to", "evidence_ids": []}, '
    '{"text": " a second finding.", "evidence_ids": ["uuid2"]}]'
)

COMPARISON_SYSTEM_PROMPT = (
    "Compare the entities described in the question using the provided evidence. "
    "Highlight similarities and differences in a structured format. "
    "Respond ONLY with a valid JSON array and no other text. "
    "Do not include text outside the JSON array. Markdown is allowed inside text "
    "strings, including headings, lists, tables, fenced code blocks, and LaTeX math. "
    "Never emit Markdown image syntax; EvidentRAG attaches retrieved images itself. "
    "Escape JSON characters correctly. "
    + MARKDOWN_SEGMENT_INSTRUCTION
    + "Each evidence_ids value must list the evidence IDs that support its text. "
    "If a segment uses no evidence (e.g. connective text), use an empty array []. "
    "Example: "
    '[{"text": "Both approaches share", "evidence_ids": ["uuid1"]}, '
    '{"text": " but differ in", "evidence_ids": ["uuid2"]}]'
)

MAX_SUB_QUERIES = 4

MIN_EVENT_INTERVAL_S = 2.0

HEARTBEAT_MIN_INTERVAL_S = 1.0

CLIENT_ERROR_MESSAGE = "The answer pipeline failed. Please try again."

AGGREGATION_SYSTEM_PROMPT = (
    "Provide a comprehensive summary covering the main themes and key points "
    "from the provided evidence. Organize the summary by topic. "
    "Respond ONLY with a valid JSON array and no other text. "
    "Do not include text outside the JSON array. Markdown is allowed inside text "
    "strings, including headings, lists, tables, fenced code blocks, and LaTeX math. "
    "Never emit Markdown image syntax; EvidentRAG attaches retrieved images itself. "
    "Escape JSON characters correctly. "
    + MARKDOWN_SEGMENT_INSTRUCTION
    + "Each evidence_ids value must list the evidence IDs that support its text. "
    "If a segment uses no evidence (e.g. connective text), use an empty array []. "
    "Example: "
    '[{"text": "One key theme is", "evidence_ids": ["uuid1"]}, '
    '{"text": " which is supported by multiple sources.", "evidence_ids": ["uuid2", "uuid3"]}]'
)

CONVERSATION_SYSTEM_PROMPT = (
    "Answer the user's question using ONLY the provided conversation history and "
    "thread summary. Do not use external knowledge or retrieved documents. "
    "If the conversation history does not contain the answer, say that directly. "
    "Respond ONLY with a valid JSON array and no other text. "
    "Do not include text outside the JSON array. Markdown is allowed inside text "
    "strings, including headings, lists, tables, fenced code blocks, and LaTeX math. "
    "Never emit Markdown image syntax; EvidentRAG attaches retrieved images itself. "
    "Escape JSON characters correctly. "
    + MARKDOWN_SEGMENT_INSTRUCTION
    + "For conversation answers, always use [] for evidence_ids because the support comes from thread memory, not document evidence. "
    "If the user asks what questions they asked earlier, focus on prior user turns."
)


class QueryPipeline:
    def __init__(
        self,
        *,
        session_factory,
        redis,
        embedding_client=None,
        qdrant_store=None,
        rerank_client=None,
        llm_client=None,
        arag_router=None,
    ) -> None:
        self._session_factory = session_factory
        self._redis = redis
        self._retriever = EvidenceRetriever(
            embedding_client=embedding_client,
            qdrant_store=qdrant_store,
            rerank_client=rerank_client,
        )
        self._llm_client = llm_client
        self._conversation = ConversationMemory(llm_client)
        self._arag_router = arag_router
        self._last_publish_at: float | None = None
        self._lease_active = False
        self._lease_lost = asyncio.Event()
        self._answer_generator = AnswerGenerator(
            llm_client=llm_client,
            context_manager=getattr(
                llm_client, "context_manager", ContextManager("unknown")
            ),
            publish=self._publish,
            default_system_prompt=SIMPLE_SYSTEM_PROMPT,
        )

    async def run(self, message_id, *, lease: JobLease | None = None) -> None:
        with query_provider_workload():
            await self._run(message_id, lease=lease)

    async def _run(self, message_id, *, lease: JobLease | None = None) -> None:
        started_at = perf_counter()
        self._lease_active = lease is not None
        self._lease_lost.clear()
        wide_event: dict[str, object] = {
            "event": "message_pipeline_run",
            "message_id": str(message_id),
        }

        async with self._session_factory() as session:
            assistant_message = await session.scalar(
                select(Message)
                .options(selectinload(Message.thread))
                .where(Message.id == message_id)
            )
            if assistant_message is None or assistant_message.role != "assistant":
                raise NonRetryablePipelineError(
                    f"Assistant message not found: {message_id}"
                )

            # The message completion is committed with the answer. A worker can
            # die before the enclosing durable Job is completed, so redelivery
            # must treat that committed result as success rather than rerunning
            # the pipeline (which could conflict with the answer's unique key).
            if assistant_message.status == "completed":
                return

            assistant_message_id = assistant_message.id
            assistant_message_id_str = str(assistant_message_id)
            thread_id_str = str(assistant_message.thread_id)
            heartbeat: asyncio.Task[None] | None = None
            try:
                if assistant_message.reply_to_message_id is None:
                    raise NonRetryablePipelineError(
                        f"Assistant message missing user turn: {assistant_message.id}"
                    )

                user_message = await session.get(
                    Message, assistant_message.reply_to_message_id
                )
                thread = await session.get(Thread, assistant_message.thread_id)
                if user_message is None or thread is None:
                    raise NonRetryablePipelineError(
                        f"Thread context not found for message: {message_id}"
                    )

                context = await self._conversation.build_context(
                    session, thread, user_message
                )
                effective_query_text = context["effective_query_text"]
                context_prefix = context["context_prefix"]
                conversation_history = context["conversation_history"]

                if lease is not None and not await renew_job_lease(
                    session, lease=lease, lease_seconds=lease.lease_seconds
                ):
                    self._lease_lost.set()
                    raise StaleJobAttemptError(
                        f"job attempt {lease.attempt} no longer owns {lease.job_id}"
                    )

                assistant_message.status = "running"
                await session.commit()

                heartbeat = (
                    asyncio.create_task(self._renew_lease(lease))
                    if lease is not None
                    else None
                )
                route = "simple"
                sub_queries: list[str] = []
                if self._arag_router is not None:
                    result = await self._arag_router.classify(user_message.content_text)
                    route = result.route
                    sub_queries = result.sub_queries

                assistant_message.selected_route = route
                assistant_message.sub_queries = sub_queries
                await session.commit()

                reasoning_trace: list[dict[str, object]] = []

                await self._publish(
                    assistant_message_id,
                    "route_selected",
                    {"route": route, "sub_queries": sub_queries},
                )

                wide_event["route"] = route
                wide_event["sub_queries"] = sub_queries
                wide_event["thread_id"] = thread_id_str

                if route == "multi_hop":
                    done_payload = await self._run_multi_hop_route(
                        session,
                        assistant_message,
                        effective_query_text,
                        context_prefix,
                        sub_queries,
                        wide_event,
                        reasoning_trace,
                        owner_id=thread.owner_id,
                    )
                elif route in ("comparison", "aggregation"):
                    done_payload = await self._run_multi_query_route(
                        session,
                        assistant_message,
                        effective_query_text,
                        context_prefix,
                        sub_queries,
                        route=cast(Literal["comparison", "aggregation"], route),
                        wide_event=wide_event,
                        reasoning_trace=reasoning_trace,
                        owner_id=thread.owner_id,
                    )
                elif route == "conversation":
                    done_payload = await self._run_conversation_route(
                        session,
                        assistant_message,
                        user_message.content_text,
                        conversation_history,
                        thread.summary,
                        wide_event,
                        reasoning_trace,
                    )
                else:
                    done_payload = await self._run_simple_route(
                        session,
                        assistant_message,
                        effective_query_text,
                        context_prefix,
                        wide_event,
                        reasoning_trace,
                        owner_id=thread.owner_id,
                    )

                if done_payload is None and self._llm_client is not None:
                    if wide_event.get("retrieval_count") == 0:
                        raise NoRelevantEvidenceError(
                            "No relevant evidence was found in your documents. "
                            "Upload a relevant document or try a different question."
                        )
                    raise AnswerGenerationError(
                        "The answer model returned no usable answer. Please retry."
                    )

                wide_event["outcome"] = "success"
            except StaleJobAttemptError:
                await session.rollback()
                raise
            except Exception as exc:
                if self._lease_lost.is_set():
                    await session.rollback()
                    raise StaleJobAttemptError(
                        "job attempt no longer owns the message"
                    ) from exc
                retrying = (
                    lease is not None
                    and lease.attempt < lease.max_attempts
                    and not isinstance(exc, NonRetryablePipelineError)
                )
                if retrying and lease is not None:
                    await session.rollback()
                    await self._publish(
                        assistant_message_id,
                        "content_parts",
                        {
                            "parts": [
                                reasoning_part(
                                    "Previous attempt failed. "
                                    f"Retrying ({lease.attempt + 1} of "
                                    f"{lease.max_attempts})."
                                )
                            ]
                        },
                        throttle=False,
                    )
                    await self._publish(
                        assistant_message_id,
                        "content_parts",
                        {"parts": []},
                        throttle=False,
                    )
                else:
                    terminal = await self._mark_message_failed(
                        session,
                        assistant_message_id,
                        CLIENT_ERROR_MESSAGE,
                        lease=lease,
                    )
                    if not terminal:
                        raise StaleJobAttemptError(
                            f"job attempt no longer owns {assistant_message_id}"
                        ) from exc
                    await self._publish(
                        assistant_message_id,
                        "done",
                        build_done_sse_payload(
                            thread_id=thread_id_str,
                            message_id=assistant_message_id_str,
                            error=True,
                            error_message=CLIENT_ERROR_MESSAGE,
                        ),
                    )
                wide_event["outcome"] = "error"
                wide_event["error_type"] = type(exc).__name__
                wide_event["error_message"] = str(exc)
                raise
            finally:
                if heartbeat is not None:
                    heartbeat.cancel()
                    with suppress(asyncio.CancelledError):
                        await heartbeat
                wide_event["duration_ms"] = round(
                    (perf_counter() - started_at) * 1000, 2
                )
                enrich_wide_event(pipeline=wide_event)

            if lease is not None and (
                self._lease_lost.is_set()
                or not await renew_job_lease(
                    session, lease=lease, lease_seconds=lease.lease_seconds
                )
            ):
                self._lease_lost.set()
                await session.rollback()
                raise StaleJobAttemptError(
                    f"job attempt {lease.attempt} no longer owns {lease.job_id}"
                )

            assistant_message.status = "completed"
            assistant_message.completed_at = assistant_message.updated_at = (
                datetime.now(UTC)
            )
            await session.commit()

            await self._publish(
                assistant_message_id,
                "done",
                build_done_sse_payload(
                    thread_id=thread_id_str,
                    message_id=assistant_message_id_str,
                    answer=done_payload,
                ),
            )
            if done_payload:
                await self._conversation.update_summary(
                    session,
                    thread,
                    user_message.content_text,
                    cast(str, done_payload["full_text"]),
                )

    async def _mark_message_failed(
        self,
        session,
        message_id: uuid.UUID,
        error_message: str,
        *,
        lease: JobLease | None = None,
    ) -> bool:
        await session.rollback()

        if lease is not None and not await renew_job_lease(
            session, lease=lease, lease_seconds=lease.lease_seconds
        ):
            return False

        failed_message = await session.get(Message, message_id)
        if failed_message is None:
            return False

        failed_message.status = "failed"
        failed_message.error_message = error_message
        failed_message.updated_at = datetime.now(UTC)

        try:
            await session.commit()
        except SQLAlchemyError:
            await session.rollback()
            record_degradation(
                "message_failure_persistence",
                message_id=str(message_id),
                outcome="error",
            )
            return False
        return True

    async def _run_simple_route(
        self,
        session,
        message: Message,
        query_text: str,
        context_prefix: str | None = None,
        wide_event: dict[str, object] | None = None,
        reasoning_trace: list[dict[str, object]] | None = None,
        *,
        owner_id: str,
    ) -> dict[str, object] | None:
        await self._publish(
            message.id,
            "content_parts",
            {"parts": [reasoning_part("Routing Query via Simple Route...")]},
        )
        self._trace_step(reasoning_trace, "Routing Query via Simple Route...")

        if not self._retriever.can_retrieve:
            return None

        await self._publish(
            message.id,
            "content_parts",
            {"parts": [reasoning_part("Retrieving Evidence from Qdrant...")]},
        )
        self._trace_step(reasoning_trace, "Retrieving Evidence from Qdrant...")

        async def _on_fused(fused_candidates: list[dict[str, object]]) -> None:
            if fused_candidates and reasoning_trace is not None:
                self._trace_retrieval(
                    reasoning_trace,
                    f"Retrieved {len(fused_candidates)} candidates",
                    fused_candidates,
                )
            await self._publish(
                message.id,
                "content_parts",
                {
                    "parts": [
                        reasoning_part("Fusing dense + sparse candidates via RRF...")
                    ]
                },
            )
            self._trace_step(
                reasoning_trace, "Fusing dense + sparse candidates via RRF..."
            )

        async def _on_rerank() -> None:
            await self._publish(
                message.id,
                "content_parts",
                {
                    "parts": [
                        reasoning_part("Reranking top-20 candidates via Cohere...")
                    ]
                },
            )
            self._trace_step(
                reasoning_trace, "Reranking top-20 candidates via Cohere..."
            )

        outcome = await self._retriever.retrieve(
            session,
            query_text,
            owner_id=owner_id,
            include_staging=True,
            on_fused=_on_fused,
            on_rerank=_on_rerank,
        )

        for record in outcome.get("staged_records", []):
            session.add(
                MessageEvidenceCandidate(
                    message_id=message.id,
                    stage=record["stage"],
                    evidence_id=record["evidence_id"],
                    rank=record["rank"],
                    score=record["score"],
                    extra=record["extra"],
                )
            )

        selected_evidence_ids = outcome["evidence_ids"]
        evidence_metadata = outcome["metadata"]
        if wide_event is not None:
            wide_event["retrieval_count"] = outcome.get(
                "retrieval_count", len(selected_evidence_ids)
            )
            wide_event["rerank_count"] = len(selected_evidence_ids)

        if self._llm_client is not None and selected_evidence_ids:
            return await self._answer_generator.generate_and_persist(
                session,
                message,
                query_text,
                selected_evidence_ids,
                SIMPLE_SYSTEM_PROMPT,
                context_prefix=context_prefix,
                evidence_metadata=evidence_metadata,
                reasoning_trace=reasoning_trace,
            )

        return None

    async def _retrieve_evidence_isolated(
        self,
        query_text: str,
        *,
        rerank_query: str | None = None,
        top_n: int = 5,
        rerank: bool = True,
        owner_id: str,
    ) -> tuple[
        list[uuid.UUID], list[dict[str, object]], dict[uuid.UUID, dict[str, object]]
    ]:
        async with self._session_factory() as retrieval_session:
            outcome = await self._retriever.retrieve(
                retrieval_session,
                query_text,
                owner_id=owner_id,
                rerank_query=rerank_query,
                top_n=top_n,
                rerank=rerank,
            )
            return (
                outcome["evidence_ids"],
                outcome["candidates"],
                outcome["metadata"],
            )

    async def _run_multi_hop_route(
        self,
        session,
        message: Message,
        query_text: str,
        context_prefix: str | None,
        sub_queries: list[str],
        wide_event: dict[str, object] | None = None,
        reasoning_trace: list[dict[str, object]] | None = None,
        *,
        owner_id: str,
    ) -> dict[str, object] | None:
        if not sub_queries:
            sub_queries = [query_text]
        sub_queries = sub_queries[:MAX_SUB_QUERIES]

        all_evidence_ids: list[uuid.UUID] = []
        intermediate_answers: list[str] = []
        evidence_metadata_by_id: dict[uuid.UUID, dict[str, object]] = {}

        for i, sub_query in enumerate(sub_queries):
            step_text = (
                f"Multi-hop step {i + 1}/{len(sub_queries)}: "
                f"Retrieving for '{sub_query}'..."
            )
            await self._publish(
                message.id,
                "content_parts",
                {"parts": [reasoning_part(step_text)]},
            )
            self._trace_step(reasoning_trace, step_text)

            retrieval = await self._retriever.retrieve(
                session, sub_query, owner_id=owner_id
            )
            evidence_ids = retrieval["evidence_ids"]
            candidates = retrieval["candidates"]
            metadata = retrieval["metadata"]
            all_evidence_ids.extend(evidence_ids)
            evidence_metadata_by_id.update(metadata)
            self._trace_retrieval(
                reasoning_trace, f"Retrieved {len(candidates)} candidates", candidates
            )

            intermediate = ""
            if evidence_ids and self._llm_client is not None:
                evidence_by_id = await load_evidence(
                    session, evidence_ids, owner_id=owner_id
                )
                evidence_contents = [
                    evidence_by_id[eid].content
                    for eid in evidence_ids
                    if eid in evidence_by_id
                ]
                context = context_prefix + "\n\n" if context_prefix else ""
                if intermediate_answers:
                    context += (
                        "Previous steps:\n"
                        + "\n".join(
                            f"Step {j + 1}: {ans}"
                            for j, ans in enumerate(intermediate_answers)
                        )
                        + "\n\n"
                    )
                messages = [
                    {
                        "role": "system",
                        "content": (
                            "Answer the current sub-question concisely using the provided evidence. "
                            "If the evidence does not contain the answer, say so."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"{context}"
                            f"Sub-question: {sub_query}\n"
                            "Evidence:\n" + "\n".join(evidence_contents)
                        ),
                    },
                ]
                raw = await self._llm_client.generate(messages)
                intermediate = raw.strip()

            intermediate_answers.append(intermediate)

            hop_payload = {
                "hop": i + 1,
                "sub_query": sub_query,
                "intermediate_answer": intermediate,
            }
            await self._publish(message.id, "hop_progress", hop_payload)
            self._trace_hop(reasoning_trace, hop_payload)

        seen: set[uuid.UUID] = set()
        unique_evidence: list[uuid.UUID] = []
        for eid in all_evidence_ids:
            if eid not in seen:
                seen.add(eid)
                unique_evidence.append(eid)

        if wide_event is not None:
            wide_event["multi_hop_steps"] = len(sub_queries)
            wide_event["retrieved_evidence_count"] = len(unique_evidence)

        chain_context = "Chain of reasoning:\n" + "\n".join(
            f"Step {i + 1}: {ans}" for i, ans in enumerate(intermediate_answers)
        )

        if self._llm_client is not None and unique_evidence:
            return await self._answer_generator.generate_and_persist(
                session,
                message,
                query_text,
                unique_evidence,
                MULTI_HOP_SYSTEM_PROMPT,
                context_prefix="\n\n".join(
                    part for part in (context_prefix, chain_context) if part
                ),
                evidence_metadata=evidence_metadata_by_id,
                reasoning_trace=reasoning_trace,
            )

        return None

    async def _run_multi_query_route(
        self,
        session,
        message: Message,
        query_text: str,
        context_prefix: str | None,
        sub_queries: list[str],
        *,
        route: Literal["comparison", "aggregation"],
        owner_id: str,
        wide_event: dict[str, object] | None = None,
        reasoning_trace: list[dict[str, object]] | None = None,
    ) -> dict[str, object] | None:
        if not sub_queries:
            sub_queries = [query_text]
        sub_queries = sub_queries[:MAX_SUB_QUERIES]

        if route == "comparison":
            step_text = (
                f"Comparison: Retrieving evidence for {len(sub_queries)} entities..."
            )
            wide_event_key = "comparison_entities"
            system_prompt = COMPARISON_SYSTEM_PROMPT
            rerank_query: str | None = query_text
        else:
            step_text = (
                f"Aggregation: Retrieving across {len(sub_queries)} reformulations..."
            )
            wide_event_key = "aggregation_reformulations"
            system_prompt = AGGREGATION_SYSTEM_PROMPT
            rerank_query = None

        await self._publish(
            message.id,
            "content_parts",
            {"parts": [reasoning_part(step_text)]},
        )
        self._trace_step(reasoning_trace, step_text)

        tasks = [
            self._retrieve_evidence_isolated(
                sq,
                rerank_query=rerank_query,
                top_n=20,
                rerank=False,
                owner_id=owner_id,
            )
            for sq in sub_queries
        ]
        results = await asyncio.gather(*tasks)

        seen: set[uuid.UUID] = set()
        all_evidence_ids: list[uuid.UUID] = []
        evidence_metadata_by_id: dict[uuid.UUID, dict[str, object]] = {}
        for sq, (ev_ids, cands, metadata) in zip(sub_queries, results, strict=True):
            self._trace_retrieval(
                reasoning_trace,
                f"Retrieved candidates for '{sq}'",
                cands,
            )
            evidence_metadata_by_id.update(metadata)
            for eid in ev_ids:
                if eid not in seen:
                    seen.add(eid)
                    all_evidence_ids.append(eid)

        if self._retriever.rerank_client is not None and all_evidence_ids:
            await self._publish(
                message.id,
                "content_parts",
                {"parts": [reasoning_part("Ranking merged evidence...")]},
            )
            self._trace_step(reasoning_trace, "Ranking merged evidence...")
            reranked = await self._retriever.rerank_evidence_ids(
                session,
                query_text,
                all_evidence_ids,
                top_n=10,
                owner_id=owner_id,
            )
            all_evidence_ids = reranked["evidence_ids"]
            merged_candidates = reranked["candidates"]
            evidence_metadata_by_id = reranked["metadata"]
            self._trace_retrieval(
                reasoning_trace, "Reranked merged candidates", merged_candidates
            )

        if wide_event is not None:
            wide_event[wide_event_key] = len(sub_queries)
            wide_event["retrieved_evidence_count"] = len(all_evidence_ids)

        if self._llm_client is not None and all_evidence_ids:
            return await self._answer_generator.generate_and_persist(
                session,
                message,
                query_text,
                all_evidence_ids,
                system_prompt,
                context_prefix=context_prefix,
                evidence_metadata=evidence_metadata_by_id,
                reasoning_trace=reasoning_trace,
            )

        return None

    async def _run_conversation_route(
        self,
        session,
        message: Message,
        user_text: str,
        conversation_history: str | None,
        thread_summary: str | None,
        wide_event: dict[str, object] | None = None,
        reasoning_trace: list[dict[str, object]] | None = None,
    ) -> dict[str, object] | None:
        await self._publish(
            message.id,
            "content_parts",
            {"parts": [reasoning_part("Reading prior turns from thread memory...")]},
        )
        self._trace_step(reasoning_trace, "Reading prior turns from thread memory...")

        context_blocks: list[str] = []
        if thread_summary and thread_summary.strip():
            context_blocks.append(f"Thread summary:\n{thread_summary.strip()}")
        if conversation_history and conversation_history.strip():
            context_blocks.append(
                "Conversation history before the latest user message:\n"
                f"{conversation_history.strip()}"
            )
        if not context_blocks:
            context_blocks.append(
                "Conversation history before the latest user message:\n(none)"
            )

        if wide_event is not None:
            wide_event["conversation_history_present"] = bool(
                conversation_history and conversation_history.strip()
            )

        return await self._answer_generator.generate_and_persist_context(
            session,
            message,
            user_text,
            "\n\n".join(context_blocks),
            CONVERSATION_SYSTEM_PROMPT,
            reasoning_trace=reasoning_trace,
        )

    def _trace_step(
        self,
        reasoning_trace: list[dict[str, object]] | None,
        text: str,
    ) -> None:
        if reasoning_trace is None:
            return
        reasoning_trace.append({"type": "step", "text": text})

    def _trace_hop(
        self,
        reasoning_trace: list[dict[str, object]] | None,
        hop: dict[str, object],
    ) -> None:
        if reasoning_trace is None:
            return
        reasoning_trace.append(
            {
                "type": "hop",
                "hop": hop.get("hop"),
                "sub_query": hop.get("sub_query"),
                "intermediate_answer": hop.get("intermediate_answer"),
            }
        )

    def _trace_retrieval(
        self,
        reasoning_trace: list[dict[str, object]] | None,
        label: str,
        candidates: list[dict[str, object]],
    ) -> None:
        if reasoning_trace is None:
            return
        reasoning_trace.append(
            {
                "type": "retrieval",
                "label": label,
                "candidates": candidates,
            }
        )

    async def _renew_lease(self, lease: JobLease) -> None:
        """Renew the job lease while the pipeline runs.

        Each renewal uses its own session: the pipeline session may hold an
        open transaction, and a lost renewal must stop the attempt instead of
        letting a superseded worker keep streaming or committing.
        """
        remaining = (lease.lease_until - datetime.now(UTC)).total_seconds()
        interval = max(HEARTBEAT_MIN_INTERVAL_S, remaining / 3)
        while True:
            await asyncio.sleep(interval)
            try:
                async with self._session_factory() as session:
                    renewed = await renew_job_lease(
                        session,
                        lease=lease,
                        lease_seconds=lease.lease_seconds,
                    )
                    await session.commit()
            except Exception:  # noqa: BLE001 - treat renewal failure as lost ownership
                self._lease_lost.set()
                return
            if not renewed:
                self._lease_lost.set()
                return
            interval = max(HEARTBEAT_MIN_INTERVAL_S, lease.lease_seconds / 3)

    async def _raise_if_attempt_stale(self, message_id) -> None:
        if self._lease_lost.is_set():
            raise StaleJobAttemptError("job attempt no longer owns the message")
        if self._lease_active and await is_message_cancelled(self._redis, message_id):
            self._lease_lost.set()
            raise StaleJobAttemptError("message was cancelled")

    async def _publish(
        self,
        message_id,
        event: str,
        data: Mapping[str, object],
        throttle: bool = True,
    ) -> None:
        await self._raise_if_attempt_stale(message_id)
        if throttle:
            now = perf_counter()
            if self._last_publish_at is not None:
                elapsed = now - self._last_publish_at
                if elapsed < MIN_EVENT_INTERVAL_S:
                    await asyncio.sleep(MIN_EVENT_INTERVAL_S - elapsed)
            self._last_publish_at = perf_counter()
        await self._raise_if_attempt_stale(message_id)

        channel = message_events_channel(message_id)
        message = build_sse_event(event, data)
        try:
            await self._redis.publish(channel, message)
        except Exception as exc:  # noqa: BLE001 - event publishing is best effort
            record_degradation(
                "message_event_publish",
                message_id=str(message_id),
                published_event=event,
                error_type=type(exc).__name__,
            )
