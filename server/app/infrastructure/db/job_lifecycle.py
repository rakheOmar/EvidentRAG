from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid4, uuid5

from sqlalchemy import CheckConstraint, Index, Integer, Text, bindparam, text
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.schema import Column, Table

from app.infrastructure.db.models import Base
from app.infrastructure.db.outbox import enqueue_outbox_event

job_records = Table(
    "job_records",
    Base.metadata,
    Column("id", PG_UUID(as_uuid=True), primary_key=True),
    Column("job_type", Text, nullable=False),
    Column("payload", JSONB, nullable=False),
    Column("status", Text, nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("max_attempts", Integer, nullable=False),
    Column(
        "available_at",
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=text("now()"),
    ),
    Column("lease_token", PG_UUID(as_uuid=True), nullable=True),
    Column("lease_until", TIMESTAMP(timezone=True), nullable=True),
    Column("last_error", Text, nullable=True),
    Column(
        "created_at",
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=text("now()"),
    ),
    CheckConstraint(
        "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
        name="ck_job_records_status",
    ),
    CheckConstraint(
        "attempts >= 0 AND max_attempts > 0 AND attempts <= max_attempts",
        name="ck_job_records_attempts",
    ),
    CheckConstraint(
        "(status = 'running' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) "
        "OR (status <> 'running' AND lease_token IS NULL AND lease_until IS NULL)",
        name="ck_job_records_lease_state",
    ),
)
_JOB_DELIVERY_CONTRACT = {
    "query": ("query.submitted", "message_id"),
    "ingestion": ("document.ingestion_requested", "document_id"),
}
Index(
    "ix_job_records_queued",
    job_records.c.available_at,
    job_records.c.id,
    postgresql_where=text("status = 'queued'"),
)
Index(
    "ix_job_records_expired_lease",
    job_records.c.lease_until,
    postgresql_where=text("status = 'running'"),
)


@dataclass(frozen=True)
class JobLease:
    """A claim generation; mutations require this token and an unexpired lease."""

    job_id: UUID
    token: UUID
    attempt: int
    lease_until: datetime


async def create_job(
    session: AsyncSession,
    *,
    job_type: str,
    payload: dict,
    job_id: UUID | None = None,
    event_id: UUID | None = None,
    max_attempts: int = 3,
) -> UUID:
    """Add job intent and its stable outbox event to the caller's transaction."""
    if not job_type:
        raise ValueError("job_type must not be empty")
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    event_type, delivery_payload = _delivery_contract(job_type, payload)
    stable_job_id = job_id or uuid4()
    await session.execute(
        text(
            """
            INSERT INTO job_records
                (id, job_type, payload, status, attempts, max_attempts)
            VALUES
                (:job_id, :job_type, :payload, 'queued', 0, :max_attempts)
            """
        ).bindparams(bindparam("payload", type_=JSONB)),
        {
            "job_id": stable_job_id,
            "job_type": job_type,
            "payload": payload,
            "max_attempts": max_attempts,
        },
    )
    enqueue_outbox_event(
        session,
        event_id=event_id or stable_job_id,
        event_type=event_type,
        aggregate_type="job",
        aggregate_id=stable_job_id,
        payload={"job_id": str(stable_job_id), "job_type": job_type} | delivery_payload,
    )
    return stable_job_id


async def claim_job(
    session: AsyncSession, *, job_id: UUID, lease_seconds: int = 60
) -> JobLease | None:
    """Atomically claim due queued work; expired attempts require reconciliation."""
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be positive")
    token = uuid4()
    await session.execute(
        text(
            """
            UPDATE job_records
            SET status = 'failed',
                lease_token = NULL,
                lease_until = NULL,
                last_error = COALESCE(last_error, 'lease expired after final attempt')
            WHERE id = :job_id
              AND status = 'running'
              AND lease_until <= now()
              AND attempts >= max_attempts
            """
        ),
        {"job_id": job_id},
    )
    result = await session.execute(
        text(
            """
            UPDATE job_records
            SET status = 'running',
                attempts = attempts + 1,
                lease_token = :lease_token,
                lease_until = now() + (:lease_seconds * interval '1 second')
            WHERE id = :job_id
              AND status = 'queued'
              AND attempts < max_attempts
              AND available_at <= now()
            RETURNING id, lease_token, attempts, lease_until
            """
        ),
        {"job_id": job_id, "lease_token": token, "lease_seconds": lease_seconds},
    )
    row = result.mappings().first()
    if row is None:
        return None
    return JobLease(
        job_id=row["id"],
        token=row["lease_token"],
        attempt=row["attempts"],
        lease_until=row["lease_until"],
    )


async def renew_job_lease(
    session: AsyncSession, *, lease: JobLease, lease_seconds: int = 60
) -> bool:
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be positive")
    result = await session.execute(
        text(
            """
            UPDATE job_records
            SET lease_until = now() + (:lease_seconds * interval '1 second')
            WHERE id = :job_id AND status = 'running'
              AND lease_token = :lease_token AND lease_until > now()
            """
        ),
        _lease_parameters(lease) | {"lease_seconds": lease_seconds},
    )
    return cast(CursorResult[Any], result).rowcount == 1


async def complete_job(session: AsyncSession, *, lease: JobLease) -> bool:
    return await _finish_job(session, lease=lease, status="completed")


async def fail_job(
    session: AsyncSession,
    *,
    lease: JobLease,
    error: str,
    retryable: bool,
    base_backoff_seconds: int = 30,
    max_backoff_seconds: int = 3600,
) -> bool:
    """Release a failed attempt with capped equal-jitter backoff when retryable."""
    if base_backoff_seconds < 1:
        raise ValueError("base_backoff_seconds must be positive")
    if max_backoff_seconds < base_backoff_seconds:
        raise ValueError("max_backoff_seconds must be at least base_backoff_seconds")
    result = await session.execute(
        text(
            """
            UPDATE job_records
            SET status = CASE
                    WHEN :retryable AND attempts < max_attempts THEN 'queued'
                    ELSE 'failed'
                END,
                available_at = CASE
                    WHEN :retryable AND attempts < max_attempts THEN
                        now() + LEAST(
                            CAST(:max_backoff_seconds AS double precision),
                            CAST(:base_backoff_seconds AS double precision)
                                * power(2.0, GREATEST(attempts - 1, 0))
                        ) * (0.5 + random() * 0.5) * interval '1 second'
                    ELSE available_at
                END,
                last_error = :error,
                lease_token = NULL,
                lease_until = NULL
            WHERE id = :job_id AND status = 'running'
              AND lease_token = :lease_token AND lease_until > now()
            RETURNING id, job_type, payload, attempts, available_at, status
            """
        ),
        _lease_parameters(lease)
        | {
            "retryable": retryable,
            "base_backoff_seconds": base_backoff_seconds,
            "max_backoff_seconds": max_backoff_seconds,
            "error": error[:2000],
        },
    )
    row = result.mappings().first()
    if row is None:
        # Preserve compatibility with lightweight session doubles that expose
        # rowcount but do not model RETURNING rows.
        return cast(CursorResult[Any], result).rowcount == 1
    if row["status"] == "queued":
        _enqueue_retry_delivery(session, row)
    return True


async def reconcile_exhausted_leases(session: AsyncSession, *, limit: int = 100) -> int:
    """Finalize expired final attempts; call periodically, independent of broker delivery."""
    if limit < 1:
        raise ValueError("limit must be positive")
    result = await session.execute(
        text(
            """
            WITH exhausted AS (
                SELECT id
                FROM job_records
                WHERE status = 'running'
                  AND lease_until <= now()
                  AND attempts >= max_attempts
                ORDER BY lease_until, id
                FOR UPDATE SKIP LOCKED
                LIMIT :limit
            )
            UPDATE job_records AS job
            SET status = 'failed',
                lease_token = NULL,
                lease_until = NULL,
                last_error = COALESCE(
                    job.last_error, 'lease expired after final attempt'
                )
            FROM exhausted
            WHERE job.id = exhausted.id
            RETURNING job.id
            """
        ),
        {"limit": limit},
    )
    return len(result.scalars().all())


async def reconcile_expired_leases(session: AsyncSession, *, limit: int = 100) -> int:
    """Requeue expired nonfinal attempts and atomically record their delivery intent."""
    if limit < 1:
        raise ValueError("limit must be positive")
    result = await session.execute(
        text(
            """
            WITH expired AS (
                SELECT id
                FROM job_records
                WHERE status = 'running'
                  AND lease_until <= now()
                  AND attempts < max_attempts
                ORDER BY lease_until, id
                FOR UPDATE SKIP LOCKED
                LIMIT :limit
            )
            UPDATE job_records AS job
            SET status = 'queued',
                available_at = now() + LEAST(
                    3600.0, 30.0 * power(2.0, GREATEST(job.attempts - 1, 0))
                ) * (0.5 + random() * 0.5) * interval '1 second',
                lease_token = NULL,
                lease_until = NULL,
                last_error = COALESCE(job.last_error, 'lease expired')
            FROM expired
            WHERE job.id = expired.id
            RETURNING job.id, job.job_type, job.payload, job.attempts, job.available_at
            """
        ),
        {"limit": limit},
    )
    rows = result.mappings().all()
    for row in rows:
        _enqueue_retry_delivery(session, row)
    return len(rows)


def _enqueue_retry_delivery(session: AsyncSession, row: Any) -> None:
    job_id = row["id"]
    event_type, delivery_payload = _delivery_contract(row["job_type"], row["payload"])
    enqueue_outbox_event(
        session,
        event_id=uuid5(job_id, f"retry:{row['attempts']}"),
        event_type=event_type,
        aggregate_type="job",
        aggregate_id=job_id,
        payload={"job_id": str(job_id), "job_type": row["job_type"]} | delivery_payload,
        available_at=row["available_at"],
    )


def _delivery_contract(job_type: str, payload: dict) -> tuple[str, dict]:
    """Validate and retain the consumer-facing identity and trace envelope."""
    try:
        event_type, identity_key = _JOB_DELIVERY_CONTRACT[job_type]
    except KeyError as exc:
        raise ValueError(f"unsupported job_type: {job_type}") from exc
    identity = payload.get(identity_key)
    if not isinstance(identity, str) or not identity:
        raise ValueError(f"{job_type} job payload requires {identity_key}")
    delivery_payload: dict[str, Any] = {identity_key: identity}
    trace_context = payload.get("trace_context")
    if trace_context is not None:
        if not isinstance(trace_context, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in trace_context.items()
        ):
            raise ValueError("trace_context must map strings to strings")
        delivery_payload["trace_context"] = trace_context
    return event_type, delivery_payload


async def cancel_job(session: AsyncSession, *, job_id: UUID) -> bool:
    """Cancel queued or running work; a worker holding an old lease is fenced out."""
    result = await session.execute(
        text(
            """
            UPDATE job_records
            SET status = 'cancelled', lease_token = NULL, lease_until = NULL
            WHERE id = :job_id AND status IN ('queued', 'running')
            """
        ),
        {"job_id": job_id},
    )
    return cast(CursorResult[Any], result).rowcount == 1


async def _finish_job(
    session: AsyncSession,
    *,
    lease: JobLease,
    status: str,
    error: str | None = None,
) -> bool:
    result = await session.execute(
        text(
            """
            UPDATE job_records
            SET status = :status, last_error = :error,
                lease_token = NULL, lease_until = NULL
            WHERE id = :job_id AND status = 'running'
              AND lease_token = :lease_token AND lease_until > now()
            """
        ),
        _lease_parameters(lease) | {"status": status, "error": error},
    )
    return cast(CursorResult[Any], result).rowcount == 1


def _lease_parameters(lease: JobLease) -> dict[str, UUID]:
    return {"job_id": lease.job_id, "lease_token": lease.token}
