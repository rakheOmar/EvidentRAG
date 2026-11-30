from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import cast

import pytest

from app.application.query_pipeline.conversation_context import (
    LLM_SUMMARY_LIMIT,
    NO_LLM_SUMMARY_LIMIT,
    ConversationMemory,
)
from app.infrastructure.db.models import Message, Thread


class _ExecResult:
    def __init__(self, values) -> None:
        self._values = values

    def scalars(self) -> _ExecResult:
        return self

    def __iter__(self):
        return iter(self._values)


class _Session:
    def __init__(self, messages) -> None:
        self._messages = messages
        self.commits = 0

    async def execute(self, _statement):
        return _ExecResult(self._messages)

    async def commit(self) -> None:
        self.commits += 1


def _turn(role: str, text: str, *, answer_text: str | None = None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        role=role,
        content_text=text,
        answer=(
            None if answer_text is None else SimpleNamespace(full_text=answer_text)
        ),
    )


def _thread(summary: str = "") -> Thread:
    return cast(Thread, SimpleNamespace(id=uuid.uuid4(), summary=summary))


def _user(position: int, text: str) -> Message:
    return cast(
        Message,
        SimpleNamespace(id=uuid.uuid4(), position=position, content_text=text),
    )


class _RewriteLLM:
    def __init__(self, value: str) -> None:
        self.value = value
        self.calls: list[list[dict[str, str]]] = []

    async def generate(self, messages, model=None) -> str:
        self.calls.append(messages)
        return self.value


class _FailingLLM:
    async def generate(self, messages, model=None) -> str:
        raise RuntimeError("llm unavailable")


@pytest.mark.asyncio
async def test_build_context_uses_summary_history_and_rewrite() -> None:
    llm = _RewriteLLM("  standalone retrieval query  ")
    memory = ConversationMemory(llm)
    thread = _thread("Earlier the user asked about BERT.")
    prior_user = _turn("user", "What is BERT?")
    prior_assistant = _turn("assistant", "", answer_text="A transformer model.")
    user = _user(3, "And its limitations?")
    session = _Session([prior_user, prior_assistant, user])

    context = await memory.build_context(session, thread, user)

    assert context["effective_query_text"] == "standalone retrieval query"
    context_prefix = cast(str, context["context_prefix"])
    assert "Prior thread summary:\nEarlier the user asked about BERT." in context_prefix
    assert (
        "Recent conversation:\nUser: What is BERT?\nAssistant: A transformer model."
        in (context_prefix)
    )
    assert context["conversation_history"] == (
        "User: What is BERT?\nAssistant: A transformer model."
    )
    assert len(llm.calls) == 1
    user_prompt = llm.calls[0][1]["content"]
    assert "Prior thread summary:" in user_prompt
    assert "Latest user message:\nAnd its limitations?" in user_prompt


@pytest.mark.asyncio
async def test_build_context_without_history_skips_rewrite() -> None:
    llm = _RewriteLLM("should not be used")
    memory = ConversationMemory(llm)
    thread = _thread()
    user = _user(0, "What is BERT?")
    session = _Session([user])

    context = await memory.build_context(session, thread, user)

    assert context["conversation_history"] is None
    assert context["context_prefix"] is None
    assert context["effective_query_text"] == "What is BERT?"
    assert llm.calls == []


@pytest.mark.asyncio
async def test_build_context_rewrite_failure_falls_back_to_raw_query() -> None:
    memory = ConversationMemory(_FailingLLM())
    thread = _thread("Earlier the user asked about BERT.")
    user = _user(1, "And its limitations?")
    session = _Session([_turn("user", "What is BERT?"), user])

    context = await memory.build_context(session, thread, user)

    assert context["effective_query_text"] == "And its limitations?"
    assert context["context_prefix"] is not None


@pytest.mark.asyncio
async def test_build_context_prefix_limits_recent_turns_but_keeps_full_history() -> (
    None
):
    memory = ConversationMemory()
    thread = _thread()
    turns = [_turn("user", f"question {i}") for i in range(10)]
    user = _user(10, "latest question")
    session = _Session([*turns, user])

    context = await memory.build_context(session, thread, user)

    history = cast(str, context["conversation_history"])
    assert history.count("\n") == 9
    context_prefix = cast(str, context["context_prefix"])
    prefix_turns = context_prefix.splitlines()[1:]
    assert prefix_turns == [f"User: question {i}" for i in range(4, 10)]


@pytest.mark.asyncio
async def test_update_summary_without_llm_appends_and_truncates() -> None:
    memory = ConversationMemory()
    thread = _thread("old")
    session = _Session([])

    await memory.update_summary(session, thread, "u" * 3000, "a" * 3000)

    assert thread.summary.startswith("old\nUser:")
    assert len(thread.summary) == NO_LLM_SUMMARY_LIMIT
    assert session.commits == 1


@pytest.mark.asyncio
async def test_update_summary_with_llm_uses_generated_text_and_truncates() -> None:
    llm = _RewriteLLM("  concise summary  ")
    memory = ConversationMemory(llm)
    thread = _thread("old")
    session = _Session([])

    await memory.update_summary(session, thread, "new question", "new answer")

    assert thread.summary == "concise summary"
    assert llm.calls[0][1]["content"] == (
        "Existing summary:\nold\n\n"
        "New user message:\nnew question\n\n"
        "New assistant answer:\nnew answer"
    )
    assert session.commits == 1


@pytest.mark.asyncio
async def test_update_summary_llm_failure_falls_back_and_commits() -> None:
    memory = ConversationMemory(_FailingLLM())
    thread = _thread("old")
    session = _Session([])

    await memory.update_summary(session, thread, "question", "answer")

    assert thread.summary == "old\nUser: question\nAssistant: answer"
    assert session.commits == 1


@pytest.mark.asyncio
async def test_update_summary_generated_text_is_truncated_to_llm_limit() -> None:
    memory = ConversationMemory(_RewriteLLM("x" * (LLM_SUMMARY_LIMIT + 100)))
    thread = _thread()
    session = _Session([])

    await memory.update_summary(session, thread, "question", "answer")

    assert thread.summary == "x" * LLM_SUMMARY_LIMIT
