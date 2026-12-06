from __future__ import annotations

import random
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import CursorResult, RowMapping
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.db.models import OutboxEvent


@dataclass(frozen=True)
class OutboxMessage:
    """Broker-neutral event envelope; event_id is the stable deduplication key."""

    event_id: UUID
    event_type: str
    aggregate_type: str
    aggregate_id: UUID
    payload: dict


class OutboxPublisher(Protocol):
    async def publish(self, *, event_type: str, message_id: str, payload: dict) -> None:
        """Return on confirmed acceptance; use DefinitivePublishError on rejection.

        Any other exception has an ambiguous outcome and is retried indefinitely.
        """


class DefinitivePublishError(Exception):
    """A confirmed broker rejection that counts toward the terminal retry limit."""


_SECRET_WORD = (
    r"(?:secret|password|passwd|credential|token|api[_-]?key|"
    r"access[_-]?key|private[_-]?key|authorization)"
)
_URL_USERINFO = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")
_BEARER_TOKEN = re.compile(r"(?i)\bbearer\s+\S+")
_SECRET_ASSIGNMENT = re.compile(rf"(?i)\b({_SECRET_WORD})\b(\s*[:=]\s*)(\S+)")
_SECRET_KEYWORD = re.compile(rf"(?i)\b{_SECRET_WORD}\b")
_REDACTED = "[redacted]"


def sanitize_outbox_error(value: str | None) -> str | None:
    """Remove credential-like material before an error is stored or shown.

    Best-effort: broker exceptions may embed connection URLs, bearer tokens, or
    key/value credentials. Payloads and payload-derived text are never stored in
    ``last_error``; anything that still looks like a secret keyword is redacted.
    """
    if value is None:
        return None
    sanitized = _URL_USERINFO.sub(rf"\g<scheme>{_REDACTED}@", value)
    sanitized = _BEARER_TOKEN.sub(_REDACTED, sanitized)
    sanitized = _SECRET_ASSIGNMENT.sub(rf"\1\2{_REDACTED}", sanitized)
    return _SECRET_KEYWORD.sub(_REDACTED, sanitized)


@dataclass(frozen=True)
class FailedOutboxEvent:
    event_id: UUID
    event_type: str
    failed_at: datetime
    retry_count: int
    last_error: str | None


def _failed_outbox_event(row: RowMapping) -> FailedOutboxEvent:
    return FailedOutboxEvent(
        event_id=row["id"],
        event_type=row["event_type"],
        failed_at=row["failed_at"],
        retry_count=row["retry_count"],
        last_error=sanitize_outbox_error(row["last_error"]),
    )


async def list_failed_outbox_events(
    session: AsyncSession, *, limit: int = 50
) -> list[FailedOutboxEvent]:
    """Inspect at most 100 failed events without exposing payloads or secrets."""
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    result = await session.execute(
        text(
            """
            SELECT id, event_type, failed_at, retry_count, last_error
            FROM outbox_events
            WHERE failed_at IS NOT NULL AND dispatched_at IS NULL
            ORDER BY failed_at, id
            LIMIT :limit
            """
        ),
        {"limit": limit},
    )
    return [_failed_outbox_event(row) for row in result.mappings()]


async def find_failed_outbox_event(
    session: AsyncSession, *, event_id: UUID
) -> FailedOutboxEvent | None:
    """Look up one failed event by ID, beyond the bounded list page."""
    result = await session.execute(
        text(
            """
            SELECT id, event_type, failed_at, retry_count, last_error
            FROM outbox_events
            WHERE id = :event_id
              AND failed_at IS NOT NULL AND dispatched_at IS NULL
            """
        ),
        {"event_id": event_id},
    )
    row = result.mappings().one_or_none()
    return _failed_outbox_event(row) if row is not None else None


async def recover_failed_outbox_event(
    session: AsyncSession, *, event_id: UUID, failed_at: datetime, retry_count: int
) -> bool:
    """Reset exactly the observed failure; the caller owns the transaction."""
    result = await session.execute(
        text(
            """
            UPDATE outbox_events
            SET failed_at = NULL, attempts = 0, available_at = now()
            WHERE id = :event_id AND failed_at = :failed_at
              AND retry_count = :retry_count AND dispatched_at IS NULL
              AND lease_token IS NULL AND lease_until IS NULL
            """
        ),
        {"event_id": event_id, "failed_at": failed_at, "retry_count": retry_count},
    )
    return cast(CursorResult[Any], result).rowcount == 1


def enqueue_outbox_event(
    session: AsyncSession,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: UUID,
    payload: dict,
    event_id: UUID | None = None,
    available_at: datetime | None = None,
) -> OutboxEvent:
    """Add dispatch intent to the caller's transaction; the caller commits it."""
    event = OutboxEvent(
        id=event_id or uuid4(),
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=payload,
        **({"available_at": available_at} if available_at is not None else {}),
    )
    session.add(event)
    return event


async def dispatch_outbox_batch(
    session_factory: async_sessionmaker,
    publisher: OutboxPublisher,
    *,
    batch_size: int = 50,
    lease_seconds: int = 60,
    max_attempts: int = 10,
    base_backoff_seconds: float = 1,
    max_backoff_seconds: float = 300,
) -> int:
    """Publish a bounded batch, returning confirmed deliveries.

    Claims are committed one at a time before broker I/O. Lease tokens fence
    completion and failure updates from expired/stale dispatchers. Only explicit
    definitive rejections count toward max_attempts; ambiguous failures and
    abandoned leases remain recoverable. A crash after broker acceptance but
    before completion can duplicate delivery; consumers should deduplicate
    using the stable event id.
    """
    if batch_size < 1 or lease_seconds < 1 or max_attempts < 1:
        raise ValueError("batch_size, lease_seconds, and max_attempts must be positive")
    if base_backoff_seconds < 0 or max_backoff_seconds < 0:
        raise ValueError("backoff values must be non-negative")

    delivered = 0
    for _ in range(batch_size):
        lease_token = uuid4()
        async with session_factory() as session:
            result = await session.execute(
                text(
                    """
                    WITH picked AS (
                        SELECT id
                        FROM outbox_events
                        WHERE dispatched_at IS NULL
                          AND failed_at IS NULL
                          AND available_at <= now()
                          AND (lease_until IS NULL OR lease_until <= now())
                        ORDER BY available_at, created_at, id
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE outbox_events AS event
                    SET lease_token = :lease_token,
                        lease_until = now() + (:lease_seconds * interval '1 second')
                    FROM picked
                    WHERE event.id = picked.id
                    RETURNING event.id, event.event_type, event.aggregate_type,
                              event.aggregate_id, event.payload, event.attempts,
                              event.retry_count
                    """
                ),
                {"lease_seconds": lease_seconds, "lease_token": lease_token},
            )
            rows = result.mappings().all()
            await session.commit()
        if not rows:
            break
        row = rows[0]
        envelope = OutboxMessage(
            event_id=row["id"],
            event_type=row["event_type"],
            aggregate_type=row["aggregate_type"],
            aggregate_id=row["aggregate_id"],
            payload=row["payload"],
        )
        try:
            await publisher.publish(
                event_type=envelope.event_type,
                message_id=str(envelope.event_id),
                payload=envelope.payload,
            )
        except Exception as exc:  # noqa: BLE001 - publisher failures are adapter-specific
            diagnostic = (sanitize_outbox_error(f"{type(exc).__name__}: {exc}") or "")[
                :2000
            ]
            async with session_factory() as session:
                await session.execute(
                    text(
                        """
                        UPDATE outbox_events
                        SET attempts = attempts
                                + CASE WHEN :definitive THEN 1 ELSE 0 END,
                            retry_count = retry_count + 1,
                            available_at = CASE
                                WHEN :definitive AND attempts + 1 >= :max_attempts
                                    THEN available_at
                                ELSE now() + (:delay * interval '1 second')
                            END,
                            failed_at = CASE
                                WHEN :definitive AND attempts + 1 >= :max_attempts
                                    THEN now()
                                ELSE NULL
                            END,
                            last_error = :last_error,
                            lease_token = NULL,
                            lease_until = NULL
                        WHERE id = :event_id AND lease_token = :lease_token
                          AND dispatched_at IS NULL
                        """
                    ),
                    {
                        "event_id": envelope.event_id,
                        "lease_token": lease_token,
                        "max_attempts": max_attempts,
                        "definitive": isinstance(exc, DefinitivePublishError),
                        "delay": _retry_delay(
                            row,
                            base_backoff_seconds=base_backoff_seconds,
                            max_backoff_seconds=max_backoff_seconds,
                        ),
                        "last_error": diagnostic,
                    },
                )
                await session.commit()
            continue

        async with session_factory() as session:
            result = await session.execute(
                text(
                    """
                    UPDATE outbox_events
                    SET dispatched_at = now(),
                        lease_token = NULL,
                        lease_until = NULL,
                        last_error = NULL
                    WHERE id = :event_id AND lease_token = :lease_token
                      AND dispatched_at IS NULL
                    """
                ),
                {"event_id": envelope.event_id, "lease_token": lease_token},
            )
            await session.commit()
        delivered += int(result.rowcount == 1)
    return delivered


def _retry_delay(
    row: Mapping[str, object],
    *,
    base_backoff_seconds: float,
    max_backoff_seconds: float,
) -> float:
    retries = int(cast(int, row["retry_count"])) + 1
    if base_backoff_seconds <= 0 or max_backoff_seconds <= 0:
        return 0
    ceiling = min(base_backoff_seconds, max_backoff_seconds)
    if ceiling < max_backoff_seconds:
        for _ in range(retries - 1):
            if ceiling >= max_backoff_seconds / 2:
                ceiling = max_backoff_seconds
                break
            ceiling *= 2
    return random.uniform(ceiling / 2, ceiling) if ceiling else 0
