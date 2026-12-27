from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from time import perf_counter
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.application.query_pipeline.content_parts import reasoning_part, text_part
from app.application.query_pipeline.errors import AnswerGenerationError
from app.application.query_pipeline.json_stream_parser import (
    JsonStreamParser,
    join_segment_texts,
)
from app.application.query_pipeline.presentation import build_live_evidence_dict
from app.core.telemetry import record_degradation
from app.infrastructure.db.models import Answer, Evidence, Segment
from app.infrastructure.llm.context_manager import ContextManager

STREAM_EVENT_INTERVAL_S = 0.1


class EventPublisher(Protocol):
    async def __call__(
        self,
        message_id,
        event: str,
        data: Mapping[str, object],
    ) -> None: ...


class AnswerGenerator:
    """Streams the model's structured answer and persists its segments.

    Owns the LLM client, token accounting, and the event publisher callback.
    Callers keep orchestration, session/transaction boundaries, routing traces,
    and output assembly in ``QueryPipeline``.
    """

    def __init__(
        self,
        *,
        llm_client=None,
        context_manager: ContextManager | None = None,
        publish: EventPublisher,
        default_system_prompt: str = "",
    ) -> None:
        self._llm_client = llm_client
        self._context_manager = context_manager or ContextManager("unknown")
        self._publish = publish
        self._default_system_prompt = default_system_prompt

    async def generate_and_persist(
        self,
        session,
        message,
        query_text: str,
        selected_evidence_ids: list[uuid.UUID],
        system_prompt: str | None = None,
        *,
        context_prefix: str | None = None,
        evidence_metadata: dict[uuid.UUID, dict[str, object]] | None = None,
        reasoning_trace: list[dict[str, object]] | None = None,
    ) -> dict[str, object] | None:
        if self._llm_client is None:
            return None

        parser = JsonStreamParser()
        evidence_by_id: dict[uuid.UUID, Evidence] = {}
        if selected_evidence_ids:
            rows = await session.scalars(
                select(Evidence)
                .options(selectinload(Evidence.document))
                .where(Evidence.id.in_(selected_evidence_ids))
            )
            evidence_by_id = {row.id: row for row in rows}

        evidence_payloads: list[dict[str, object]] = []
        for evidence_id in selected_evidence_ids:
            evidence = evidence_by_id.get(evidence_id)
            if evidence is None:
                record_degradation("missing_evidence", evidence_id=str(evidence_id))
                continue
            evidence_payloads.append(
                build_live_evidence_dict(
                    evidence,
                    metadata=(evidence_metadata or {}).get(evidence_id),
                )
            )

        prompt = system_prompt or self._default_system_prompt

        user_content = f"Question: {query_text}\n"
        if context_prefix:
            user_content += f"{context_prefix}\n\n"
        user_content += "Evidence:\n" + "\n\n".join(
            f"[ID: {ev['id']}] {ev['content']}" for ev in evidence_payloads
        )

        messages = [
            {"role": "system", "content": prompt},
            {"role": "user", "content": user_content},
        ]

        usage_messages = messages
        usage_completion = ""
        last_stream_publish_at: float | None = None
        last_stream_payload: dict[str, object] | None = None

        async def publish_stream_snapshot(
            step: str, text: str, *, force: bool = False
        ) -> None:
            nonlocal last_stream_publish_at, last_stream_payload
            now = perf_counter()
            payload: dict[str, object] = {
                "parts": [reasoning_part(step), text_part(text)]
            }
            if (
                not force
                and last_stream_publish_at is not None
                and now - last_stream_publish_at < STREAM_EVENT_INTERVAL_S
            ):
                return
            if force and payload == last_stream_payload:
                return
            await self._publish(message.id, "content_parts", payload)
            last_stream_publish_at = now
            last_stream_payload = payload

        async for chunk in self._llm_client.generate_stream(messages):
            usage_completion += chunk
            parser.feed(chunk)
            await publish_stream_snapshot(
                "Generating Answer...", parser.get_accumulated_text()
            )
        await publish_stream_snapshot(
            "Generating Answer...", parser.get_accumulated_text(), force=True
        )
        if reasoning_trace is not None:
            reasoning_trace.append({"type": "step", "text": "Generating Answer..."})

        parsed = parser.parse_final()
        if not parsed:
            retry_prompt = (
                prompt
                + " Previous output could not be parsed. Return ONLY a valid JSON "
                + "array of objects with exactly the keys text and evidence_ids."
            )
            retry_parser = JsonStreamParser()
            last_stream_publish_at = None
            last_stream_payload = None
            await self._publish(
                message.id,
                "content_parts",
                {"parts": [reasoning_part("Formatting the answer...")]},
            )
            retry_messages = [
                {"role": "system", "content": retry_prompt},
                {"role": "user", "content": user_content},
            ]
            usage_messages = retry_messages
            usage_completion = ""
            async for chunk in self._llm_client.generate_stream(retry_messages):
                usage_completion += chunk
                retry_parser.feed(chunk)
                await publish_stream_snapshot(
                    "Formatting the answer...", retry_parser.get_accumulated_text()
                )
            await publish_stream_snapshot(
                "Formatting the answer...",
                retry_parser.get_accumulated_text(),
                force=True,
            )
            parsed = retry_parser.parse_final()
            if not parsed:
                raise AnswerGenerationError(
                    "The answer model returned unusable structured output. Please retry."
                )
        return self.persist_segments(
            session,
            message,
            parsed,
            evidence_payloads,
            reasoning_trace,
            self._context_manager.measure(
                usage_messages,
                usage_completion,
            ).as_dict(),
        )

    async def generate_and_persist_context(
        self,
        session,
        message,
        question_text: str,
        context_text: str,
        system_prompt: str,
        reasoning_trace: list[dict[str, object]] | None = None,
    ) -> dict[str, object] | None:
        if self._llm_client is None:
            return None

        parser = JsonStreamParser()
        messages = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": f"Question: {question_text}\n\n{context_text}",
            },
        ]
        reasoning_step = "Generating Answer from thread memory..."
        last_stream_publish_at: float | None = None
        last_stream_payload: dict[str, object] | None = None

        async def publish_stream_snapshot(text: str, *, force: bool = False) -> None:
            nonlocal last_stream_publish_at, last_stream_payload
            now = perf_counter()
            payload: dict[str, object] = {
                "parts": [reasoning_part(reasoning_step), text_part(text)]
            }
            if (
                not force
                and last_stream_publish_at is not None
                and now - last_stream_publish_at < STREAM_EVENT_INTERVAL_S
            ):
                return
            if force and payload == last_stream_payload:
                return
            await self._publish(message.id, "content_parts", payload)
            last_stream_publish_at = now
            last_stream_payload = payload

        usage_completion = ""
        async for chunk in self._llm_client.generate_stream(messages):
            usage_completion += chunk
            parser.feed(chunk)
            await publish_stream_snapshot(parser.get_accumulated_text())
        await publish_stream_snapshot(parser.get_accumulated_text(), force=True)
        if reasoning_trace is not None:
            reasoning_trace.append({"type": "step", "text": reasoning_step})

        parsed = parser.parse_final()
        if not parsed:
            return None
        return self.persist_segments(
            session,
            message,
            parsed,
            [],
            reasoning_trace,
            self._context_manager.measure(
                messages,
                usage_completion,
            ).as_dict(),
        )

    def persist_segments(
        self,
        session,
        message,
        parsed_segments: list[dict[str, object]],
        evidence_payloads: list[dict[str, object]],
        reasoning_trace: list[dict[str, object]] | None = None,
        context_usage: dict[str, object] | None = None,
    ) -> dict[str, object]:
        valid_ids = {str(ev["id"]) for ev in evidence_payloads}

        def _strip_inline_evidence_ids(text: str) -> str:
            if not valid_ids:
                return text
            id_pattern = "|".join(
                re.escape(eid) for eid in sorted(valid_ids, key=len, reverse=True)
            )
            token = rf"(?:ID:\s*)?(?:{id_pattern})"
            pattern = re.compile(
                rf"[ \t]*\[{token}(?:\s*,\s*{token})*\]", re.IGNORECASE
            )
            return pattern.sub("", text)

        def _resolve_citation(raw: object) -> str | None:
            raw_str = str(raw).strip()
            for prefix in ("[ID: ", "id: ", "ID: ", "id=", "ID="):
                if raw_str.startswith(prefix):
                    raw_str = raw_str.removeprefix(prefix).removesuffix("]")
                    break
            try:
                parsed = uuid.UUID(raw_str)
                if str(parsed) in valid_ids:
                    return str(parsed)
            except (ValueError, AttributeError):
                pass
            return None

        cleaned_segments = [
            {
                **item,
                "text": _strip_inline_evidence_ids(str(item["text"])),
            }
            for item in parsed_segments
        ]
        full_text_parts = [str(item["text"]) for item in cleaned_segments]
        answer = Answer(
            id=uuid.uuid4(),
            message_id=message.id,
            full_text=join_segment_texts(full_text_parts),
            reasoning_trace=list(reasoning_trace) if reasoning_trace else [],
        )
        session.add(answer)

        segment_payloads: list[dict[str, object]] = []

        for segment_index, item in enumerate(cleaned_segments):
            text = str(item["text"])
            raw_evidence_ids = item.get("evidence_ids", [])
            if not isinstance(raw_evidence_ids, list):
                raise ValueError("evidence_ids must be a list")  # noqa: TRY004

            resolved: list[str] = []
            for raw in raw_evidence_ids:
                citation = _resolve_citation(raw)
                if citation:
                    resolved.append(citation)

            segment_id = uuid.uuid4()
            session.add(
                Segment(
                    id=segment_id,
                    answer_id=answer.id,
                    segment_index=segment_index,
                    text=text,
                    evidence_ids=resolved,
                )
            )

            segment_payloads.append(
                {
                    "id": str(segment_id),
                    "segment_index": segment_index,
                    "text": text,
                    "evidence_ids": resolved,
                    "rating": None,
                }
            )
        answer.extra = {
            **(answer.extra or {}),
            "context_usage": context_usage or {},
            "retrieved_evidence_ids": [str(ev["id"]) for ev in evidence_payloads],
            "evidence_metadata": {
                str(ev["id"]): {
                    key: value
                    for key, value in ev.items()
                    if key in {"erm_multiplier", "erm_state"} and value is not None
                }
                for ev in evidence_payloads
                if ev.get("erm_state") is not None
                or ev.get("erm_multiplier") is not None
            },
        }
        return {
            "id": str(answer.id),
            "message_id": str(message.id),
            "full_text": answer.full_text,
            "reasoning_trace": answer.reasoning_trace,
            "segments": segment_payloads,
            "evidence": evidence_payloads,
            "context_usage": context_usage or {},
        }
