from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid4, uuid5

from sqlalchemy import (
    Boolean,
    ColumnElement,
    and_,
    bindparam,
    case,
    func,
    insert,
    literal_column,
    select,
    update,
)
from sqlalchemy import (
    cast as sa_cast,
)
from sqlalchemy.dialects.postgresql import DOUBLE_PRECISION
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.infrastructure.db.job_payloads import message_id_column
from app.infrastructure.db.models import JobRecord
from app.infrastructure.db.outbox import MAX_STORED_ERROR_LENGTH, enqueue_outbox_event
from app.infrastructure.messaging.contracts import build_job_delivery_envelope

DEFAULT_BASE_BACKOFF_SECONDS = 30
DEFAULT_MAX_BACKOFF_SECONDS = 3600


class StaleJobAttemptError(RuntimeError):
    """The attempt no longer holds the job lease and must not write results."""


@dataclass(frozen=True)
class JobLease:
    """A claim generation; mutations require this token and an unexpired lease."""

    job_id: UUID
    token: UUID
    attempt: int
    lease_until: datetime
    lease_seconds: int
    max_attempts: int = 3


@dataclass(frozen=True)
class LeaseRecovery:
    """Outcome of reconciling one expired attempt."""

    requeued: int
    finalized: int

    @property
    def recovered(self) -> bool:
        return bool(self.requeued or self.finalized)


@dataclass(frozen=True)
class FinalizedJob:
    """A running job whose final attempt expired and was marked failed."""

    id: UUID
    payload: dict


def _active_lease_where(lease: JobLease) -> ColumnElement[bool]:
    return and_(
        JobRecord.id == lease.job_id,
        JobRecord.status == "running",
        JobRecord.lease_token == lease.token,
        JobRecord.lease_until > func.now(),
    )


def _expired_lease_where(*, exhausted: bool) -> ColumnElement[bool]:
    attempts_predicate = (
        JobRecord.attempts >= JobRecord.max_attempts
        if exhausted
        else JobRecord.attempts < JobRecord.max_attempts
    )
    return and_(
        JobRecord.status == "running",
        JobRecord.lease_until <= func.now(),
        attempts_predicate,
    )


def _lease_until_expr(lease_seconds: int) -> ColumnElement[datetime]:
    return func.now() + sa_cast(lease_seconds, DOUBLE_PRECISION) * literal_column(
        "interval '1 second'"
    )


def _validate_backoff(base_backoff_seconds: int, max_backoff_seconds: int) -> None:
    if base_backoff_seconds < 1:
        raise ValueError("base_backoff_seconds must be positive")
    if max_backoff_seconds < base_backoff_seconds:
        raise ValueError("max_backoff_seconds must be at least base_backoff_seconds")


def _equal_jitter_available_at(
    *,
    attempts_expr: ColumnElement[int] | InstrumentedAttribute[int],
    base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
) -> ColumnElement[datetime]:
    capped_backoff = func.least(
        sa_cast(max_backoff_seconds, DOUBLE_PRECISION),
        sa_cast(base_backoff_seconds, DOUBLE_PRECISION)
        * func.power(2.0, func.greatest(attempts_expr - 1, 0)),
    )
    jittered_seconds = capped_backoff * (0.5 + func.random() * 0.5)
    return func.now() + jittered_seconds * literal_column("interval '1 second'")


async def _finalize_exhausted_leases(
    session: AsyncSession, *, where_clause: ColumnElement[bool]
) -> list[FinalizedJob]:
    result = await session.execute(
        update(JobRecord)
        .where(where_clause)
        .values(
            status="failed",
            lease_token=None,
            lease_until=None,
            last_error=func.coalesce(
                JobRecord.last_error, "lease expired after final attempt"
            ),
        )
        .returning(JobRecord.id, JobRecord.payload)
    )
    return [FinalizedJob(id=row.id, payload=row.payload) for row in result]


async def create_job(
    session: AsyncSession,
    *,
    job_type: str,
    payload: dict,
    owner_id: str | None = None,
    job_id: UUID | None = None,
    event_id: UUID | None = None,
    max_attempts: int = 3,
) -> UUID:
    """Add job intent and its stable outbox event to the caller's transaction."""
    if not job_type:
        raise ValueError("job_type must not be empty")
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    stable_job_id = job_id or uuid4()
    event_type, outbound_payload = build_job_delivery_envelope(
        job_id=stable_job_id, job_type=job_type, payload=payload
    )
    await session.execute(
        insert(JobRecord).values(
            id=stable_job_id,
            job_type=job_type,
            owner_id=owner_id,
            payload=payload,
            status="queued",
            attempts=0,
            max_attempts=max_attempts,
            available_at=func.now(),
            created_at=func.now(),
        )
    )
    enqueue_outbox_event(
        session,
        event_id=event_id or stable_job_id,
        event_type=event_type,
        aggregate_type="job",
        aggregate_id=stable_job_id,
        payload=outbound_payload,
    )
    return stable_job_id


async def claim_job(
    session: AsyncSession, *, job_id: UUID, lease_seconds: int = 60
) -> JobLease | None:
    """Atomically claim due queued work; expired attempts require reconciliation."""
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be positive")
    token = uuid4()
    await _finalize_exhausted_leases(
        session,
        where_clause=and_(
            JobRecord.id == job_id,
            _expired_lease_where(exhausted=True),
        ),
    )
    result = await session.execute(
        update(JobRecord)
        .where(
            JobRecord.id == job_id,
            JobRecord.status == "queued",
            JobRecord.attempts < JobRecord.max_attempts,
            JobRecord.available_at <= func.now(),
        )
        .values(
            status="running",
            attempts=JobRecord.attempts + 1,
            lease_token=token,
            lease_until=_lease_until_expr(lease_seconds),
        )
        .returning(
            JobRecord.id,
            JobRecord.lease_token,
            JobRecord.attempts,
            JobRecord.lease_until,
            JobRecord.max_attempts,
        )
    )
    row = result.mappings().first()
    if row is None:
        return None
    return JobLease(
        job_id=row["id"],
        token=row["lease_token"],
        attempt=row["attempts"],
        lease_until=row["lease_until"],
        lease_seconds=lease_seconds,
        max_attempts=row["max_attempts"],
    )


async def renew_job_lease(
    session: AsyncSession, *, lease: JobLease, lease_seconds: int = 60
) -> bool:
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be positive")
    result = await session.execute(
        update(JobRecord)
        .where(_active_lease_where(lease))
        .values(lease_until=_lease_until_expr(lease_seconds))
    )
    return cast(CursorResult[Any], result).rowcount == 1


async def complete_job(session: AsyncSession, *, lease: JobLease) -> bool:
    result = await session.execute(
        update(JobRecord)
        .where(_active_lease_where(lease))
        .values(
            status="completed",
            last_error=None,
            lease_token=None,
            lease_until=None,
        )
    )
    return cast(CursorResult[Any], result).rowcount == 1


async def fail_job(
    session: AsyncSession,
    *,
    lease: JobLease,
    error: str,
    retryable: bool,
    base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
) -> bool:
    """Release a failed attempt with capped equal-jitter backoff when retryable."""
    _validate_backoff(base_backoff_seconds, max_backoff_seconds)
    retryable_param = bindparam("retryable", retryable, type_=Boolean)
    should_retry = and_(retryable_param, JobRecord.attempts < JobRecord.max_attempts)
    result = await session.execute(
        update(JobRecord)
        .where(_active_lease_where(lease))
        .values(
            status=case((should_retry, "queued"), else_="failed"),
            available_at=case(
                (
                    should_retry,
                    _equal_jitter_available_at(
                        attempts_expr=JobRecord.attempts,
                        base_backoff_seconds=base_backoff_seconds,
                        max_backoff_seconds=max_backoff_seconds,
                    ),
                ),
                else_=JobRecord.available_at,
            ),
            last_error=error[:MAX_STORED_ERROR_LENGTH],
            lease_token=None,
            lease_until=None,
        )
        .returning(
            JobRecord.id,
            JobRecord.job_type,
            JobRecord.payload,
            JobRecord.attempts,
            JobRecord.available_at,
            JobRecord.status,
        )
    )
    row = result.mappings().first()
    if row is None:
        return False
    if row["status"] == "queued":
        _enqueue_retry_delivery(session, row)
    return True


async def _requeue_expired_leases(
    session: AsyncSession,
    *,
    where_clause: ColumnElement[bool],
    base_backoff_seconds: int,
    max_backoff_seconds: int,
) -> int:
    result = await session.execute(
        update(JobRecord)
        .where(where_clause)
        .values(
            status="queued",
            available_at=_equal_jitter_available_at(
                attempts_expr=JobRecord.attempts,
                base_backoff_seconds=base_backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
            ),
            lease_token=None,
            lease_until=None,
            last_error=func.coalesce(JobRecord.last_error, "lease expired"),
        )
        .returning(
            JobRecord.id,
            JobRecord.job_type,
            JobRecord.payload,
            JobRecord.attempts,
            JobRecord.available_at,
        )
    )
    rows = result.mappings().all()
    for row in rows:
        _enqueue_retry_delivery(session, row)
    return len(rows)


async def reconcile_exhausted_leases(
    session: AsyncSession, *, limit: int = 100
) -> list[FinalizedJob]:
    """Finalize expired final attempts; call periodically, independent of broker delivery."""
    if limit < 1:
        raise ValueError("limit must be positive")
    exhausted = (
        select(JobRecord.id)
        .where(_expired_lease_where(exhausted=True))
        .order_by(JobRecord.lease_until, JobRecord.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .cte("exhausted")
    )
    return await _finalize_exhausted_leases(
        session, where_clause=JobRecord.id == exhausted.c.id
    )


async def reconcile_expired_leases(
    session: AsyncSession,
    *,
    limit: int = 100,
    base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
) -> int:
    """Requeue expired nonfinal attempts and atomically record their delivery intent."""
    if limit < 1:
        raise ValueError("limit must be positive")
    _validate_backoff(base_backoff_seconds, max_backoff_seconds)
    expired = (
        select(JobRecord.id)
        .where(_expired_lease_where(exhausted=False))
        .order_by(JobRecord.lease_until, JobRecord.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .cte("expired")
    )
    return await _requeue_expired_leases(
        session,
        where_clause=JobRecord.id == expired.c.id,
        base_backoff_seconds=base_backoff_seconds,
        max_backoff_seconds=max_backoff_seconds,
    )


async def reconcile_job(
    session: AsyncSession,
    *,
    job_id: UUID,
    base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
) -> LeaseRecovery:
    """Recover one expired running attempt: requeue it or finalize it if exhausted."""
    _validate_backoff(base_backoff_seconds, max_backoff_seconds)
    finalized = await _finalize_exhausted_leases(
        session,
        where_clause=and_(JobRecord.id == job_id, _expired_lease_where(exhausted=True)),
    )
    requeued = await _requeue_expired_leases(
        session,
        where_clause=and_(
            JobRecord.id == job_id, _expired_lease_where(exhausted=False)
        ),
        base_backoff_seconds=base_backoff_seconds,
        max_backoff_seconds=max_backoff_seconds,
    )
    return LeaseRecovery(requeued=requeued, finalized=len(finalized))


def _enqueue_retry_delivery(session: AsyncSession, row: Any) -> None:
    job_id = row["id"]
    event_type, outbound_payload = build_job_delivery_envelope(
        job_id=job_id,
        job_type=row["job_type"],
        payload=row["payload"],
    )
    enqueue_outbox_event(
        session,
        event_id=uuid5(job_id, f"retry:{row['attempts']}"),
        event_type=event_type,
        aggregate_type="job",
        aggregate_id=job_id,
        payload=outbound_payload,
        available_at=row["available_at"],
    )


async def cancel_job(session: AsyncSession, *, job_id: UUID) -> bool:
    """Cancel queued or running work; a worker holding an old lease is fenced out."""
    result = await session.execute(
        update(JobRecord)
        .where(
            JobRecord.id == job_id,
            JobRecord.status.in_(("queued", "running")),
        )
        .values(status="cancelled", lease_token=None, lease_until=None)
    )
    return cast(CursorResult[Any], result).rowcount == 1


async def find_outstanding_job(
    session: AsyncSession, *, message_id: UUID
) -> JobRecord | None:
    """Return the queued or running query job for a message, if one exists.

    ``payload->>'message_id'`` is the durable identity the consumer already
    relies on, so it stays the single source of truth instead of a parallel
    mapping that could drift. A partial expression index keeps this lookup cheap.
    """
    return await session.scalar(
        select(JobRecord)
        .where(
            JobRecord.job_type == "query",
            message_id_column() == str(message_id),
            JobRecord.status.in_(("queued", "running")),
        )
        .order_by(JobRecord.created_at.desc())
        .limit(1)
    )
