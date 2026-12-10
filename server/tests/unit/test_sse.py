from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import cast

import pytest

from app.api.sse.sse import redis_pubsub_stream, sse_event


def test_sse_event_formats_single_event() -> None:
    assert sse_event("done", {"status": "completed"}) == (
        'event: done\ndata: {"status":"completed"}\n\n'
    )


def test_sse_event_formats_nested_done_payload() -> None:
    assert sse_event(
        "done",
        {
            "id": "answer-1",
            "query_id": "query-1",
            "full_text": "First sentence. Second sentence.",
            "sentences": [
                {
                    "sentence_index": 0,
                    "sentence_text": "First sentence.",
                    "evidence_ids": ["e2"],
                }
            ],
            "evidence": [{"id": "e2", "content": "second evidence chunk"}],
        },
    ) == (
        'event: done\ndata: {"id":"answer-1","query_id":"query-1","full_text":"First sentence. Second sentence.","sentences":[{"sentence_index":0,"sentence_text":"First sentence.","evidence_ids":["e2"]}],"evidence":[{"id":"e2","content":"second evidence chunk"}]}\n\n'
    )


@pytest.mark.asyncio
async def test_redis_pubsub_stream_yields_events_until_done() -> None:
    class FakePubSub:
        def __init__(self) -> None:
            self.subscribed_channel: str | None = None
            self.unsubscribed_channel: str | None = None
            self.closed = False

        async def subscribe(self, channel: str) -> None:
            self.subscribed_channel = channel

        async def listen(self):
            for message in (
                {"type": "subscribe", "data": 1},
                {
                    "type": "message",
                    "data": '{"event":"route_selected","data":{"route":"simple"}}',
                },
                {
                    "type": "message",
                    "data": '{"event":"done","data":{"id":"answer-1","query_id":"query-1","full_text":"First sentence.","sentences":[{"sentence_index":0,"sentence_text":"First sentence.","evidence_ids":["e1"]}],"evidence":[{"id":"e1","content":"evidence chunk"}]}}',
                },
            ):
                yield message

        async def unsubscribe(self, channel: str) -> None:
            self.unsubscribed_channel = channel

        async def aclose(self) -> None:
            self.closed = True

    class FakeRedis:
        def __init__(self) -> None:
            self.instance = FakePubSub()

        def pubsub(self) -> FakePubSub:
            return self.instance

    redis = FakeRedis()

    events = [event async for event in redis_pubsub_stream(redis, "query:test:events")]

    assert events == [
        'event: route_selected\ndata: {"route":"simple"}\n\n',
        'event: done\ndata: {"id":"answer-1","query_id":"query-1","full_text":"First sentence.","sentences":[{"sentence_index":0,"sentence_text":"First sentence.","evidence_ids":["e1"]}],"evidence":[{"id":"e1","content":"evidence chunk"}]}\n\n',
    ]
    assert redis.instance.subscribed_channel == "query:test:events"
    assert redis.instance.unsubscribed_channel == "query:test:events"
    assert redis.instance.closed is True


@pytest.mark.asyncio
async def test_redis_pubsub_stream_subscribes_before_terminal_replay() -> None:
    calls: list[str] = []

    class FakePubSub:
        async def subscribe(self, channel: str) -> None:
            calls.append(f"subscribe:{channel}")

        async def listen(self):
            raise AssertionError("A terminal replay must not start listening.")
            yield

        async def unsubscribe(self, channel: str) -> None:
            calls.append(f"unsubscribe:{channel}")

        async def aclose(self) -> None:
            calls.append("close")

    class FakeRedis:
        def pubsub(self) -> FakePubSub:
            return FakePubSub()

    async def replay_terminal() -> tuple[list[str], bool]:
        calls.append("replay")
        return [sse_event("done", {"status": "completed"})], True

    events = [
        event
        async for event in redis_pubsub_stream(
            FakeRedis(),
            "query:test:events",
            reconcile_state=replay_terminal,
        )
    ]

    assert events == ['event: done\ndata: {"status":"completed"}\n\n']
    assert calls == [
        "subscribe:query:test:events",
        "replay",
        "unsubscribe:query:test:events",
        "close",
    ]


@pytest.mark.asyncio
async def test_open_stream_recovers_terminal_event_missed_by_redis(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.api.sse.sse.TERMINAL_CHECK_INTERVAL_S", 0.01, raising=False
    )

    class FakePubSub:
        closed = False

        async def subscribe(self, channel: str) -> None:
            pass

        async def listen(self):
            await asyncio.Event().wait()
            yield {}

        async def unsubscribe(self, channel: str) -> None:
            pass

        async def aclose(self) -> None:
            self.closed = True

    pubsub = FakePubSub()

    class FakeRedis:
        def pubsub(self) -> FakePubSub:
            return pubsub

    checks = 0

    async def terminal_state() -> tuple[list[str], bool]:
        nonlocal checks
        checks += 1
        if checks == 1:
            return [], False
        return [sse_event("done", {"status": "completed"})], True

    async def collect() -> list[str]:
        return [
            event
            async for event in redis_pubsub_stream(
                FakeRedis(), "message:test:events", reconcile_state=terminal_state
            )
        ]

    events = await asyncio.wait_for(collect(), timeout=0.5)
    assert events == ['event: done\ndata: {"status":"completed"}\n\n']
    assert pubsub.closed


@pytest.mark.asyncio
async def test_idle_stream_emits_sse_comment_heartbeat(monkeypatch) -> None:
    monkeypatch.setattr("app.api.sse.sse.HEARTBEAT_INTERVAL_S", 0.01, raising=False)

    class FakePubSub:
        async def subscribe(self, channel: str) -> None:
            pass

        async def listen(self):
            await asyncio.Event().wait()
            yield {}

        async def unsubscribe(self, channel: str) -> None:
            pass

        async def aclose(self) -> None:
            pass

    class FakeRedis:
        def pubsub(self) -> FakePubSub:
            return FakePubSub()

    stream = cast(
        AsyncGenerator[str],
        redis_pubsub_stream(FakeRedis(), "query:test:events"),
    )
    try:
        heartbeat = await asyncio.wait_for(anext(stream), timeout=0.5)
    finally:
        await stream.aclose()

    assert heartbeat == ": heartbeat\n\n"


@pytest.mark.asyncio
async def test_redis_pubsub_stream_respects_custom_terminal_events() -> None:
    class FakePubSub:
        async def subscribe(self, channel: str) -> None:
            pass

        async def listen(self):
            for message in (
                {
                    "type": "message",
                    "data": '{"event":"done","data":{"step":1}}',
                },
                {
                    "type": "message",
                    "data": '{"event":"finished","data":{"step":2}}',
                },
                {
                    "type": "message",
                    "data": '{"event":"trailing","data":{"step":3}}',
                },
            ):
                yield message

        async def unsubscribe(self, channel: str) -> None:
            pass

        async def aclose(self) -> None:
            pass

    class FakeRedis:
        def pubsub(self) -> FakePubSub:
            return FakePubSub()

    events = [
        event
        async for event in redis_pubsub_stream(
            FakeRedis(),
            "job:test:events",
            terminal_events=("finished",),
        )
    ]

    assert events == [
        'event: done\ndata: {"step":1}\n\n',
        'event: finished\ndata: {"step":2}\n\n',
    ]


@pytest.mark.asyncio
async def test_redis_pubsub_stream_continues_after_non_terminal_reconcile_state() -> (
    None
):
    class FakePubSub:
        async def subscribe(self, channel: str) -> None:
            pass

        async def listen(self):
            yield {
                "type": "message",
                "data": '{"event":"closed","data":{"ok":true}}',
            }

        async def unsubscribe(self, channel: str) -> None:
            pass

        async def aclose(self) -> None:
            pass

    class FakeRedis:
        def pubsub(self) -> FakePubSub:
            return FakePubSub()

    async def initial_snapshot() -> tuple[list[str], bool]:
        return [sse_event("snapshot", {"count": 1})], False

    events = [
        event
        async for event in redis_pubsub_stream(
            FakeRedis(),
            "job:test:events",
            reconcile_state=initial_snapshot,
            terminal_events=("closed",),
        )
    ]

    assert events == [
        'event: snapshot\ndata: {"count":1}\n\n',
        'event: closed\ndata: {"ok":true}\n\n',
    ]
