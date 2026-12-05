from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from time import perf_counter
from typing import cast

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload

from app.application.query_pipeline.answer_generation import AnswerGenerator
from app.application.query_pipeline.content_parts import (
    answer_content_parts,
    reasoning_part,
)
from app.application.query_pipeline.conversation_context import ConversationMemory
from app.application.query_pipeline.errors import (
    AnswerGenerationError,
    NonRetryablePipelineError,
    NoRelevantEvidenceError,
)
from app.application.query_pipeline.retrieval import (
    EvidenceRetriever,
    FusedRerankOutcome,
    candidate_rows,
)
from app.core.logging import enrich_wide_event
from app.core.telemetry import record_degradation
from app.infrastructure.db.models import (
    Evidence,
    Message,
    MessageEvidenceCandidate,
    Thread,
)
from app.infrastructure.llm.context_manager import ContextManager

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
        self._answer_generator = AnswerGenerator(
            llm_client=llm_client,
            context_manager=getattr(
                llm_client, "context_manager", ContextManager("unknown")
            ),
            publish=self._publish,
            default_system_prompt=SIMPLE_SYSTEM_PROMPT,
        )

    async def run(self, message_id) -> None:
        started_at = perf_counter()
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
            assistant_message_id = assistant_message.id
            assistant_message_id_str = str(assistant_message_id)
            thread_id_str = str(thread.id)

            context = await self._conversation.build_context(
                session, thread, user_message
            )
            effective_query_text = context["effective_query_text"]
            context_prefix = context["context_prefix"]
            conversation_history = context["conversation_history"]

            assistant_message.status = "running"
            await session.commit()

            try:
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
                elif route == "comparison":
                    done_payload = await self._run_comparison_route(
                        session,
                        assistant_message,
                        effective_query_text,
                        context_prefix,
                        sub_queries,
                        wide_event,
                        reasoning_trace,
                        owner_id=thread.owner_id,
                    )
                elif route == "aggregation":
                    done_payload = await self._run_aggregation_route(
                        session,
                        assistant_message,
                        effective_query_text,
                        context_prefix,
                        sub_queries,
                        wide_event,
                        reasoning_trace,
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
            except Exception as exc:
                await self._mark_message_failed(
                    session,
                    assistant_message_id,
                    CLIENT_ERROR_MESSAGE,
                )
                await self._publish(
                    assistant_message_id,
                    "done",
                    {
                        "thread_id": thread_id_str,
                        "message_id": assistant_message_id_str,
                        "content_parts": [],
                        "error": True,
                        "error_message": CLIENT_ERROR_MESSAGE,
                    },
                )
                wide_event["outcome"] = "error"
                wide_event["error_type"] = type(exc).__name__
                wide_event["error_message"] = str(exc)
                raise
            finally:
                wide_event["duration_ms"] = round(
                    (perf_counter() - started_at) * 1000, 2
                )
                enrich_wide_event(pipeline=wide_event)

            assistant_message.status = "completed"
            assistant_message.completed_at = assistant_message.updated_at = (
                datetime.now(UTC)
            )
            await session.commit()

            if done_payload:
                cp = answer_content_parts(
                    cast(str, done_payload["full_text"]),
                    cast(list[dict[str, object]], done_payload["evidence"]),
                )
                await self._publish(
                    assistant_message_id,
                    "done",
                    {
                        "thread_id": thread_id_str,
                        "message_id": assistant_message_id_str,
                        "content_parts": cp,
                        "reasoning_trace": done_payload["reasoning_trace"],
                        "segments": done_payload["segments"],
                        "evidence": done_payload["evidence"],
                        "context_usage": done_payload["context_usage"],
                        "full_text": done_payload["full_text"],
                        "id": done_payload["id"],
                        "error": False,
                    },
                )
                await self._conversation.update_summary(
                    session,
                    thread,
                    user_message.content_text,
                    cast(str, done_payload["full_text"]),
                )
            else:
                await self._publish(
                    assistant_message_id,
                    "done",
                    {
                        "thread_id": thread_id_str,
                        "message_id": assistant_message_id_str,
                        "content_parts": [],
                        "error": False,
                    },
                )

    async def _mark_message_failed(
        self,
        session,
        message_id: uuid.UUID,
        error_message: str,
    ) -> None:
        await session.rollback()

        failed_message = await session.get(Message, message_id)
        if failed_message is None:
            return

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

    async def _run_simple_route(
        self,
        session,
        message: Message,
        query_text: str,
        context_prefix: str | None = None,
        wide_event: dict[str, object] | None = None,
        reasoning_trace: list[dict[str, object]] | None = None,
        owner_id: str | None = None,
    ) -> dict[str, object] | None:
        await self._publish(
            message.id,
            "content_parts",
            {"parts": [reasoning_part("Routing Query via Simple Route...")]},
        )
        self._trace_step(reasoning_trace, "Routing Query via Simple Route...")

        if not self._retriever.can_retrieve or owner_id is None:
            return None

        search_results, dense_vector = await self._retriever.search(
            query_text, owner_id=owner_id
        )
        if isinstance(search_results, dict):
            search_results = {
                stage: await self._retriever.filter_retrievable_points(
                    session, points, owner_id=owner_id
                )
                for stage, points in search_results.items()
            }
        else:
            search_results = await self._retriever.filter_retrievable_points(
                session, search_results, owner_id=owner_id
            )
        await self._publish(
            message.id,
            "content_parts",
            {"parts": [reasoning_part("Retrieving Evidence from Qdrant...")]},
        )
        self._trace_step(reasoning_trace, "Retrieving Evidence from Qdrant...")
        await self._stage_candidates(session, message, search_results)

        fused_points = (
            search_results.get("fused", [])
            if isinstance(search_results, dict)
            else search_results
        )
        if wide_event is not None:
            wide_event["retrieval_count"] = len(fused_points)

        trace_evidence_ids: list[uuid.UUID] = []
        for point in fused_points[:5]:
            raw_eid = (point.payload or {}).get("evidence_id")
            if raw_eid is None:
                continue
            trace_evidence_ids.append(uuid.UUID(str(raw_eid)))
        if trace_evidence_ids and reasoning_trace is not None:
            trace_rows = (
                await session.scalars(
                    select(Evidence)
                    .where(Evidence.id.in_(trace_evidence_ids))
                    .options(selectinload(Evidence.document))
                )
            ).all()
            trace_by_id = {row.id: row for row in trace_rows}
            trace_candidates = [
                candidate
                for evidence_id in trace_evidence_ids
                if evidence_id in trace_by_id
                for candidate in candidate_rows(trace_by_id, [evidence_id])
            ]
            self._trace_retrieval(
                reasoning_trace,
                f"Retrieved {len(trace_candidates)} candidates",
                trace_candidates,
            )

        await self._publish(
            message.id,
            "content_parts",
            {"parts": [reasoning_part("Fusing dense + sparse candidates via RRF...")]},
        )
        self._trace_step(reasoning_trace, "Fusing dense + sparse candidates via RRF...")

        selected_evidence_ids: list[uuid.UUID] = []
        for point in fused_points:
            raw_eid = (point.payload or {}).get("evidence_id")
            if raw_eid is None:
                continue
            selected_evidence_ids.append(uuid.UUID(str(raw_eid)))
        evidence_metadata: dict[uuid.UUID, dict[str, object]] = {}
        if self._retriever.rerank_client is not None and fused_points:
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
            outcome = await self._rerank_fused_candidates(
                session, message, query_text, dense_vector, fused_points
            )
            selected_evidence_ids = outcome["evidence_ids"]
            evidence_metadata = outcome["metadata"]

        if wide_event is not None:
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
        owner_id: str | None = None,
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

            if owner_id is None:
                return None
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
                evidence_contents: list[str] = []
                for eid in evidence_ids:
                    evidence = await session.get(Evidence, eid)
                    if evidence is not None:
                        evidence_contents.append(evidence.content)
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

    async def _run_comparison_route(
        self,
        session,
        message: Message,
        query_text: str,
        context_prefix: str | None,
        sub_queries: list[str],
        wide_event: dict[str, object] | None = None,
        reasoning_trace: list[dict[str, object]] | None = None,
        owner_id: str | None = None,
    ) -> dict[str, object] | None:
        if not sub_queries:
            sub_queries = [query_text]
        sub_queries = sub_queries[:MAX_SUB_QUERIES]

        step_text = (
            f"Comparison: Retrieving evidence for {len(sub_queries)} entities..."
        )
        await self._publish(
            message.id,
            "content_parts",
            {"parts": [reasoning_part(step_text)]},
        )
        self._trace_step(reasoning_trace, step_text)

        if owner_id is None:
            return None
        tasks = [
            self._retrieve_evidence_isolated(
                sq,
                rerank_query=query_text,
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
                session, query_text, all_evidence_ids, top_n=10
            )
            all_evidence_ids = reranked["evidence_ids"]
            merged_candidates = reranked["candidates"]
            evidence_metadata_by_id = reranked["metadata"]
            self._trace_retrieval(
                reasoning_trace, "Reranked merged candidates", merged_candidates
            )

        if wide_event is not None:
            wide_event["comparison_entities"] = len(sub_queries)
            wide_event["retrieved_evidence_count"] = len(all_evidence_ids)

        if self._llm_client is not None and all_evidence_ids:
            return await self._answer_generator.generate_and_persist(
                session,
                message,
                query_text,
                all_evidence_ids,
                COMPARISON_SYSTEM_PROMPT,
                context_prefix=context_prefix,
                evidence_metadata=evidence_metadata_by_id,
                reasoning_trace=reasoning_trace,
            )

        return None

    async def _run_aggregation_route(
        self,
        session,
        message: Message,
        query_text: str,
        context_prefix: str | None,
        sub_queries: list[str],
        wide_event: dict[str, object] | None = None,
        reasoning_trace: list[dict[str, object]] | None = None,
        owner_id: str | None = None,
    ) -> dict[str, object] | None:
        if not sub_queries:
            sub_queries = [query_text]
        sub_queries = sub_queries[:MAX_SUB_QUERIES]

        step_text = (
            f"Aggregation: Retrieving across {len(sub_queries)} reformulations..."
        )
        await self._publish(
            message.id,
            "content_parts",
            {"parts": [reasoning_part(step_text)]},
        )
        self._trace_step(reasoning_trace, step_text)

        if owner_id is None:
            return None
        tasks = [
            self._retrieve_evidence_isolated(
                sq, top_n=20, rerank=False, owner_id=owner_id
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
                session, query_text, all_evidence_ids, top_n=10
            )
            all_evidence_ids = reranked["evidence_ids"]
            merged_candidates = reranked["candidates"]
            evidence_metadata_by_id = reranked["metadata"]
            self._trace_retrieval(
                reasoning_trace, "Reranked merged candidates", merged_candidates
            )

        if wide_event is not None:
            wide_event["aggregation_reformulations"] = len(sub_queries)
            wide_event["retrieved_evidence_count"] = len(all_evidence_ids)

        if self._llm_client is not None and all_evidence_ids:
            return await self._answer_generator.generate_and_persist(
                session,
                message,
                query_text,
                all_evidence_ids,
                AGGREGATION_SYSTEM_PROMPT,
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

    async def _stage_candidates(
        self, session, message: Message, search_results
    ) -> None:
        if isinstance(search_results, dict):
            stages = search_results.items()
        else:
            stages = (("fused", search_results),)

        for stage, points in stages:
            for rank, point in enumerate(points):
                raw_eid = (point.payload or {}).get("evidence_id")
                if raw_eid is None:
                    continue
                session.add(
                    MessageEvidenceCandidate(
                        message_id=message.id,
                        stage=stage,
                        evidence_id=uuid.UUID(str(raw_eid)),
                        rank=rank,
                        score=point.score,
                    )
                )

    async def _rerank_fused_candidates(
        self,
        session,
        message: Message,
        query_text: str,
        query_embedding: list[float],
        fused_points,
    ) -> FusedRerankOutcome:
        outcome = await self._retriever.rerank_fused(
            session,
            query_text=query_text,
            query_embedding=query_embedding,
            fused_points=fused_points,
        )
        for stage in ("reranked", "selected"):
            for rank, item in enumerate(outcome["ranked"]):
                session.add(
                    MessageEvidenceCandidate(
                        message_id=message.id,
                        stage=stage,
                        evidence_id=item["evidence_id"],
                        rank=rank,
                        score=item["score"],
                        extra=item["metadata"] or {},
                    )
                )
        return outcome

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

    async def _publish(
        self,
        message_id,
        event: str,
        data: Mapping[str, object],
        throttle: bool = True,
    ) -> None:
        if throttle:
            now = perf_counter()
            if self._last_publish_at is not None:
                elapsed = now - self._last_publish_at
                if elapsed < MIN_EVENT_INTERVAL_S:
                    await asyncio.sleep(MIN_EVENT_INTERVAL_S - elapsed)
            self._last_publish_at = perf_counter()

        channel = f"message:{message_id}:events"
        message = json.dumps({"event": event, "data": data})
        try:
            await self._redis.publish(channel, message)
        except Exception as exc:  # noqa: BLE001 - event publishing is best effort
            record_degradation(
                "message_event_publish",
                message_id=str(message_id),
                published_event=event,
                error_type=type(exc).__name__,
            )
