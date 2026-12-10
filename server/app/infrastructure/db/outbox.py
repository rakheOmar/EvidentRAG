from __future__ import annotations

import random
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    ColumnElement,
    Select,
    and_,
    bindparam,
    case,
    func,
    literal_column,
    or_,
    select,
    update,
)
from sqlalchemy import (
    cast as sa_cast,
)
from sqlalchemy.dialects.postgresql import DOUBLE_PRECISION
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult, RowMapping
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.db.models import OutboxEvent

MAX_FAILED_OUTBOX_LIMIT = 100
MAX_STORED_ERROR_LENGTH = 2000


@dataclass(frozen=True)
class OutboxMessage:
    """Broker-neutral event envelope; event_id is the stable deduplication key."""

    event_id: UUID
    event_type: str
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


def _failed_outbox_where() -> ColumnElement[bool]:
    return and_(
        OutboxEvent.failed_at.is_not(None),
        OutboxEvent.dispatched_at.is_(None),
    )


def _failed_outbox_select() -> Select[Any]:
    return select(
        OutboxEvent.id,
        OutboxEvent.event_type,
        OutboxEvent.failed_at,
        OutboxEvent.retry_count,
        OutboxEvent.last_error,
    ).where(_failed_outbox_where())


def _seconds_interval(seconds: float) -> ColumnElement[Any]:
    return sa_cast(seconds, DOUBLE_PRECISION) * literal_column("interval '1 second'")


async def list_failed_outbox_events(
    session: AsyncSession, *, limit: int = 50
) -> list[FailedOutboxEvent]:
    """Inspect at most 100 failed events without exposing payloads or secrets."""
    if not 1 <= limit <= MAX_FAILED_OUTBOX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_FAILED_OUTBOX_LIMIT}")
    stmt = (
        _failed_outbox_select()
        .order_by(OutboxEvent.failed_at, OutboxEvent.id)
        .limit(limit)
    )
    result = await session.execute(stmt)
    return [_failed_outbox_event(row) for row in result.mappings()]


async def find_failed_outbox_event(
    session: AsyncSession, *, event_id: UUID
) -> FailedOutboxEvent | None:
    """Look up one failed event by ID, beyond the bounded list page."""
    stmt = _failed_outbox_select().where(OutboxEvent.id == event_id)
    result = await session.execute(stmt)
    row = result.mappings().one_or_none()
    return _failed_outbox_event(row) if row is not None else None


async def recover_failed_outbox_event(
    session: AsyncSession, *, event_id: UUID, failed_at: datetime, retry_count: int
) -> bool:
    """Reset exactly the observed failure; the caller owns the transaction."""
    stmt = (
        update(OutboxEvent)
        .where(
            OutboxEvent.id == event_id,
            OutboxEvent.failed_at == failed_at,
            OutboxEvent.retry_count == retry_count,
            OutboxEvent.dispatched_at.is_(None),
            OutboxEvent.lease_token.is_(None),
            OutboxEvent.lease_until.is_(None),
        )
        .values(
            failed_at=None,
            attempts=0,
            available_at=func.now(),
        )
    )
    result = await session.execute(stmt)
    return cast(CursorResult[Any], result).rowcount == 1


def _outbox_event_values(
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: UUID,
    payload: dict,
    event_id: UUID | None,
    available_at: datetime | None,
) -> dict:
    """Build one row shape for both enqueue paths."""
    return {
        "id": event_id or uuid4(),
        "event_type": event_type,
        "aggregate_type": aggregate_type,
        "aggregate_id": aggregate_id,
        "payload": payload,
        **({"available_at": available_at} if available_at is not None else {}),
    }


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
        **_outbox_event_values(
            event_type=event_type,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            payload=payload,
            event_id=event_id,
            available_at=available_at,
        )
    )
    session.add(event)
    return event


async def enqueue_outbox_event_once(
    session: AsyncSession,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: UUID,
    payload: dict,
    event_id: UUID,
    available_at: datetime | None = None,
) -> None:
    """Insert dispatch intent idempotently; a repeated event id is a no-op."""
    values = _outbox_event_values(
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=payload,
        event_id=event_id,
        available_at=available_at,
    )
    await session.execute(
        pg_insert(OutboxEvent)
        .values(**values)
        .on_conflict_do_nothing(index_elements=[OutboxEvent.id])
    )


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
            picked = (
                select(OutboxEvent.id)
                .where(
                    OutboxEvent.dispatched_at.is_(None),
                    OutboxEvent.failed_at.is_(None),
                    OutboxEvent.available_at <= func.now(),
                    or_(
                        OutboxEvent.lease_until.is_(None),
                        OutboxEvent.lease_until <= func.now(),
                    ),
                )
                .order_by(
                    OutboxEvent.available_at,
                    OutboxEvent.created_at,
                    OutboxEvent.id,
                )
                .limit(1)
                .with_for_update(skip_locked=True)
                .cte("picked")
            )
            claim_stmt = (
                update(OutboxEvent)
                .where(OutboxEvent.id == picked.c.id)
                .values(
                    lease_token=lease_token,
                    lease_until=func.now() + _seconds_interval(lease_seconds),
                )
                .returning(
                    OutboxEvent.id,
                    OutboxEvent.event_type,
                    OutboxEvent.payload,
                    OutboxEvent.attempts,
                    OutboxEvent.retry_count,
                )
            )
            result = await session.execute(claim_stmt)
            rows = result.mappings().all()
            await session.commit()
        if not rows:
            break
        row = rows[0]
        envelope = OutboxMessage(
            event_id=row["id"],
            event_type=row["event_type"],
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
                :MAX_STORED_ERROR_LENGTH
            ]
            definitive = bindparam(
                "definitive",
                isinstance(exc, DefinitivePublishError),
                type_=Boolean,
            )
            delay = _retry_delay(
                row,
                base_backoff_seconds=base_backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
            )
            is_terminal = and_(definitive, OutboxEvent.attempts + 1 >= max_attempts)
            async with session_factory() as session:
                failure_stmt = (
                    update(OutboxEvent)
                    .where(
                        OutboxEvent.id == envelope.event_id,
                        OutboxEvent.lease_token == lease_token,
                        OutboxEvent.dispatched_at.is_(None),
                    )
                    .values(
                        attempts=OutboxEvent.attempts + case((definitive, 1), else_=0),
                        retry_count=OutboxEvent.retry_count + 1,
                        available_at=case(
                            (is_terminal, OutboxEvent.available_at),
                            else_=func.now() + _seconds_interval(delay),
                        ),
                        failed_at=case((is_terminal, func.now()), else_=None),
                        last_error=diagnostic,
                        lease_token=None,
                        lease_until=None,
                    )
                )
                await session.execute(failure_stmt)
                await session.commit()
            continue

        async with session_factory() as session:
            complete_stmt = (
                update(OutboxEvent)
                .where(
                    OutboxEvent.id == envelope.event_id,
                    OutboxEvent.lease_token == lease_token,
                    OutboxEvent.dispatched_at.is_(None),
                )
                .values(
                    dispatched_at=func.now(),
                    lease_token=None,
                    lease_until=None,
                    last_error=None,
                )
            )
            result = await session.execute(complete_stmt)
            await session.commit()
        delivered += int(cast(CursorResult[Any], result).rowcount == 1)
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
    return random.uniform(ceiling / 2, ceiling)
