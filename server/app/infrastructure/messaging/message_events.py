from __future__ import annotations

from uuid import UUID

from redis.asyncio import Redis

MESSAGE_CANCEL_MARKER_TTL_SECONDS = 3600


def message_events_channel(message_id: UUID | str) -> str:
    """Return the SSE pub/sub channel for one assistant message."""
    return f"message:{message_id}:events"


def message_cancel_marker(message_id: UUID | str) -> str:
    """Return the short-lived marker read by an in-flight pipeline attempt."""
    return f"message:{message_id}:cancelled"


async def mark_message_cancelled(redis: Redis, message_id: UUID | str) -> None:
    """Signal in-flight work to stop before the terminal event is published."""
    await redis.set(
        message_cancel_marker(message_id),
        "1",
        ex=MESSAGE_CANCEL_MARKER_TTL_SECONDS,
    )


async def is_message_cancelled(redis: Redis, message_id: UUID | str) -> bool:
    """Check the cancellation marker; one Redis round trip at a bounded point."""
    return bool(await redis.exists(message_cancel_marker(message_id)))
