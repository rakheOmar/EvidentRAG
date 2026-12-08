from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ClauseElement

from app.infrastructure.db.job_lifecycle import (
    JobLease,
    claim_job,
    create_job,
    fail_job,
    reconcile_exhausted_leases,
    reconcile_expired_leases,
    renew_job_lease,
)
from app.infrastructure.db.models import OutboxEvent
from app.infrastructure.db.outbox import MAX_STORED_ERROR_LENGTH


class _MappingView:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def first(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _ScalarView:
    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def all(self) -> list[Any]:
        return self._values


class Result:
    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        scalar_values: list[Any] | None = None,
        rowcount: int = 1,
    ) -> None:
        self._rows = rows or []
        self._scalar_values = (
            scalar_values
            if scalar_values is not None
            else [row["id"] for row in self._rows if "id" in row]
        )
        self.rowcount = rowcount

    def mappings(self) -> _MappingView:
        return _MappingView(self._rows)

    def scalars(self) -> _ScalarView:
        return _ScalarView(self._scalar_values)


class LifecycleSession:
    def __init__(
        self,
        results: list[Result] | None = None,
        *,
        rowcount: int = 1,
    ) -> None:
        self._results = iter(results or [])
        self._default_rowcount = rowcount
        self.statements: list[str] = []
        self.parameters: list[dict[str, Any]] = []
        self.added: list[Any] = []

    def add(self, instance: object) -> None:
        self.added.append(instance)

    async def execute(
        self, statement: ClauseElement, params: dict[str, Any] | None = None
    ) -> Result:
        compiled = statement.compile(dialect=postgresql.dialect())
        self.statements.append(compiled.string)
        self.parameters.append(dict(compiled.params or {}) | (params or {}))
        return next(self._results, Result(rowcount=self._default_rowcount))


@pytest.mark.asyncio
async def test_create_job_and_outbox_share_caller_transaction_and_stable_ids() -> None:
    session = LifecycleSession()
    job_id, event_id = uuid4(), uuid4()

    created = await create_job(
        cast(AsyncSession, session),
        job_id=job_id,
        event_id=event_id,
        job_type="query",
        owner_id="owner-1",
        payload={"message_id": str(job_id), "trace_context": {"traceparent": "00-1"}},
    )

    assert created == job_id
    assert len(session.added) == 1
    outbox_event = cast(OutboxEvent, session.added[0])
    assert outbox_event.id == event_id
    assert outbox_event.aggregate_id == job_id
    assert outbox_event.event_type == "query.submitted"
    assert outbox_event.payload == {
        "job_id": str(job_id),
        "job_type": "query",
        "message_id": str(job_id),
        "trace_context": {"traceparent": "00-1"},
    }
    assert "INSERT INTO job_records" in session.statements[0]
    assert "available_at, created_at" in session.statements[0]
    assert (
        "VALUES (%(id)s::UUID, %(job_type)s, %(owner_id)s, %(payload)s::JSONB, %(status)s, "
        "%(attempts)s, %(max_attempts)s, now(), now())"
    ) in session.statements[0]
    assert "available_at" not in session.parameters[0]
    assert "created_at" not in session.parameters[0]
    assert session.parameters[0]["id"] == job_id
    assert session.parameters[0]["owner_id"] == "owner-1"


@pytest.mark.asyncio
async def test_current_lease_can_fail_terminally_with_truncated_diagnostic() -> None:
    lease = JobLease(
        uuid4(), uuid4(), 3, datetime(2026, 12, 6, tzinfo=UTC), lease_seconds=60
    )
    session = LifecycleSession(
        [
            Result(
                [
                    {
                        "id": lease.job_id,
                        "job_type": "query",
                        "payload": {"message_id": str(uuid4())},
                        "attempts": 3,
                        "available_at": datetime(2026, 12, 6, tzinfo=UTC),
                        "status": "failed",
                    }
                ]
            )
        ]
    )
    oversized_error = "x" * (MAX_STORED_ERROR_LENGTH + 250)

    failed = await fail_job(
        cast(AsyncSession, session),
        lease=lease,
        error=oversized_error,
        retryable=False,
    )

    assert failed is True
    assert session.added == []
    params = session.parameters[0]
    assert params["retryable"] is False
    assert params["last_error"] == "x" * MAX_STORED_ERROR_LENGTH


@pytest.mark.asyncio
async def test_renew_job_lease_returns_rowcount_and_fences_via_db_clock() -> None:
    lease = JobLease(
        uuid4(), uuid4(), 1, datetime(2026, 12, 6, tzinfo=UTC), lease_seconds=60
    )
    session = LifecycleSession([Result(rowcount=1), Result(rowcount=0)])

    assert (
        await renew_job_lease(
            cast(AsyncSession, session), lease=lease, lease_seconds=90
        )
        is True
    )
    assert (
        await renew_job_lease(
            cast(AsyncSession, session), lease=lease, lease_seconds=90
        )
        is False
    )

    sql = session.statements[0]
    assert "lease_until=(now() +" in sql
    assert "job_records.lease_token =" in sql
    assert "job_records.lease_until > now()" in sql
    params = session.parameters[0]
    assert lease.job_id in params.values()
    assert lease.token in params.values()
    assert "running" in params.values()
    assert 90 in params.values()


@pytest.mark.asyncio
async def test_job_lifecycle_validates_inputs() -> None:
    session = cast(AsyncSession, LifecycleSession())
    lease = JobLease(
        uuid4(), uuid4(), 1, datetime(2026, 12, 6, tzinfo=UTC), lease_seconds=60
    )

    with pytest.raises(ValueError, match="job_type"):
        await create_job(session, job_type="", payload={})
    with pytest.raises(ValueError, match="max_attempts"):
        await create_job(session, job_type="query", payload={}, max_attempts=0)
    with pytest.raises(ValueError, match="lease_seconds"):
        await claim_job(session, job_id=uuid4(), lease_seconds=0)
    with pytest.raises(ValueError, match="lease_seconds"):
        await renew_job_lease(session, lease=lease, lease_seconds=0)
    with pytest.raises(ValueError, match="base_backoff_seconds"):
        await fail_job(
            session, lease=lease, error="err", retryable=True, base_backoff_seconds=0
        )
    with pytest.raises(ValueError, match="max_backoff_seconds"):
        await fail_job(
            session,
            lease=lease,
            error="err",
            retryable=True,
            base_backoff_seconds=10,
            max_backoff_seconds=5,
        )
    with pytest.raises(ValueError, match="limit"):
        await reconcile_exhausted_leases(session, limit=0)
    with pytest.raises(ValueError, match="limit"):
        await reconcile_expired_leases(session, limit=0)
