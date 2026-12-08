from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Collection

TERMINAL_CHECK_INTERVAL_S = 5.0
HEARTBEAT_INTERVAL_S = 15.0


def sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def redis_pubsub_stream(
    redis,
    channel: str,
    reconcile_state: Callable[[], Awaitable[tuple[list[str], bool]]] | None = None,
    *,
    terminal_events: Collection[str] = ("done", "error"),
) -> AsyncIterator[str]:
    terminal_event_set = frozenset(terminal_events)
    pubsub = redis.pubsub()
    await pubsub.subscribe(channel)
    pending = None
    try:
        if reconcile_state is not None:
            initial_events, terminal = await reconcile_state()
            for event in initial_events:
                yield event
            if terminal:
                return

        listener = pubsub.listen().__aiter__()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TERMINAL_CHECK_INTERVAL_S
        heartbeat_deadline = loop.time() + HEARTBEAT_INTERVAL_S
        while True:
            if pending is None:
                pending = asyncio.create_task(anext(listener))
            if reconcile_state is not None and loop.time() >= deadline:
                events, terminal = await reconcile_state()
                for event in events:
                    yield event
                if terminal:
                    break
                deadline = loop.time() + TERMINAL_CHECK_INTERVAL_S
            now = loop.time()
            next_deadline = min(
                heartbeat_deadline,
                deadline if reconcile_state is not None else heartbeat_deadline,
            )
            timeout = max(0, next_deadline - now)
            ready, _ = await asyncio.wait({pending}, timeout=timeout)
            if not ready:
                now = loop.time()
                if now >= heartbeat_deadline:
                    yield ": heartbeat\n\n"
                    heartbeat_deadline = loop.time() + HEARTBEAT_INTERVAL_S
                continue
            completed = pending
            pending = None
            try:
                message = completed.result()
            except StopAsyncIteration:
                break
            if message.get("type") != "message":
                continue

            raw_data = message.get("data")
            if isinstance(raw_data, bytes):
                raw_data = raw_data.decode("utf-8")

            payload = json.loads(raw_data)
            event_name = payload["event"]
            yield sse_event(event_name, payload["data"])

            if event_name in terminal_event_set:
                break
    finally:
        if pending is not None:
            pending.cancel()
            with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                await pending
        await pubsub.unsubscribe(channel)
        await pubsub.aclose()
