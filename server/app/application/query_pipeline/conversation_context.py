from __future__ import annotations

from typing import TypedDict

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.infrastructure.db.models import Message, Thread


class ConversationContext(TypedDict):
    conversation_history: str | None
    context_prefix: str | None
    effective_query_text: str


RECENT_TURN_LIMIT = 6

NO_LLM_SUMMARY_LIMIT = 2000
LLM_SUMMARY_LIMIT = 4000

_REWRITE_SYSTEM_PROMPT = (
    "Rewrite the user's latest message into a single "
    "standalone retrieval query using the conversation "
    "context. Output ONLY the query and never answer it or "
    "add any explanation."
)

_SUMMARY_SYSTEM_PROMPT = (
    "Update the conversation summary for a chat thread. Keep the "
    "summary concise, factual, and useful for follow-up retrieval. "
    "Return plain text only."
)


class ConversationMemory:
    """Builds retrieval context from thread history and maintains the
    running thread summary.

    The optional LLM client is held once so both operations share the same
    dependency and callers keep orchestration in ``QueryPipeline``.
    """

    def __init__(self, llm_client=None) -> None:
        self._llm_client = llm_client

    async def build_context(
        self,
        session,
        thread: Thread,
        user_message: Message,
    ) -> ConversationContext:
        messages = (
            await session.execute(
                select(Message)
                .options(selectinload(Message.answer))
                .where(
                    Message.thread_id == thread.id,
                    Message.position <= user_message.position,
                )
                .order_by(Message.position)
            )
        ).scalars()
        prior_messages = [
            message for message in messages if message.id != user_message.id
        ]

        transcript_lines: list[str] = []
        for message in prior_messages:
            if message.role == "assistant":
                content = (
                    message.answer.full_text
                    if message.answer is not None
                    else message.content_text
                )
            else:
                content = message.content_text
            if not content.strip():
                continue
            transcript_lines.append(f"{message.role.title()}: {content.strip()}")

        recent_lines = transcript_lines[-RECENT_TURN_LIMIT:]
        context_prefix = ""
        if thread.summary.strip():
            context_prefix += f"Prior thread summary:\n{thread.summary.strip()}\n\n"
        if recent_lines:
            context_prefix += (
                "Recent conversation:\n" + "\n".join(recent_lines) + "\n\n"
            )

        effective_query_text = user_message.content_text
        if context_prefix and self._llm_client is not None:
            try:
                rewritten = await self._llm_client.generate(
                    [
                        {
                            "role": "system",
                            "content": _REWRITE_SYSTEM_PROMPT,
                        },
                        {
                            "role": "user",
                            "content": (
                                f"{context_prefix}Latest user message:\n"
                                f"{user_message.content_text}"
                            ),
                        },
                    ]
                )
                effective_query_text = rewritten.strip() or user_message.content_text
            except Exception:  # noqa: BLE001 - query rewriting is best effort
                effective_query_text = user_message.content_text

        return {
            "conversation_history": "\n".join(transcript_lines).strip() or None,
            "context_prefix": context_prefix.strip() or None,
            "effective_query_text": effective_query_text,
        }

    async def update_summary(
        self,
        session,
        thread: Thread,
        user_text: str,
        answer_text: str,
    ) -> None:
        if self._llm_client is None:
            thread.summary = (
                thread.summary + f"\nUser: {user_text}\nAssistant: {answer_text}"
            ).strip()[:NO_LLM_SUMMARY_LIMIT]
            await session.commit()
            return

        messages = [
            {
                "role": "system",
                "content": _SUMMARY_SYSTEM_PROMPT,
            },
            {
                "role": "user",
                "content": (
                    f"Existing summary:\n{thread.summary or '(none)'}\n\n"
                    f"New user message:\n{user_text}\n\n"
                    f"New assistant answer:\n{answer_text}"
                ),
            },
        ]
        try:
            summary = (await self._llm_client.generate(messages)).strip()
        except Exception:  # noqa: BLE001 - preserve a fallback summary on failure
            summary = (
                thread.summary + f"\nUser: {user_text}\nAssistant: {answer_text}"
            ).strip()
        thread.summary = summary[:LLM_SUMMARY_LIMIT]
        await session.commit()
