from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import TextClause

from app.infrastructure.db.job_lifecycle import (
    JobLease,
    claim_job,
    complete_job,
    create_job,
    fail_job,
    job_records,
    reconcile_exhausted_leases,
    renew_job_lease,
)
from app.infrastructure.db.models import Base


class Result:
    def __init__(self, row: dict | None = None, rowcount: int = 1) -> None:
        self.row = row
        self.rowcount = rowcount

    def mappings(self) -> Result:
        return self

    def first(self) -> dict | None:
        return self.row

    def scalars(self) -> Result:
        return self

    def all(self) -> list[int]:
        return [1, 2]


class LifecycleSession:
    def __init__(self, rows: list[dict] | None = None, rowcount: int = 1) -> None:
        self.rows = iter(rows or [])
        self.rowcount = rowcount
        self.statements: list[str] = []
        self.executed: list[object] = []
        self.parameters: list[dict | None] = []
        self.added: list[Any] = []

    def add(self, instance: object) -> None:
        self.added.append(instance)

    async def execute(self, statement: object, params: dict | None = None) -> Result:
        self.executed.append(statement)
        self.statements.append(str(statement))
        self.parameters.append(params)
        if "RETURNING" in str(statement):
            return Result(next(self.rows, None))
        return Result(rowcount=self.rowcount)


def _lease_row(job_id: UUID, token: UUID, attempt: int = 1) -> dict:
    return {
        "id": job_id,
        "lease_token": token,
        "attempts": attempt,
        "lease_until": datetime(2026, 12, 6, tzinfo=UTC),
    }


@pytest.mark.asyncio
async def test_create_job_and_outbox_share_caller_transaction_and_stable_ids() -> None:
    session = LifecycleSession()
    job_id, event_id = uuid4(), uuid4()

    created = await create_job(
        cast(AsyncSession, session),
        job_id=job_id,
        event_id=event_id,
        job_type="query",
        payload={"message_id": str(job_id)},
    )

    assert created == job_id
    assert len(session.added) == 1
    assert session.added[0].id == event_id
    assert session.added[0].aggregate_id == job_id
    assert session.parameters[0] is not None
    assert session.parameters[0]["job_id"] == job_id
    assert "INSERT INTO job_records" in session.statements[0]
    insert = cast(TextClause, session.executed[0])
    assert isinstance(insert._bindparams["payload"].type, JSONB)
    assert job_records.metadata is Base.metadata


@pytest.mark.asyncio
async def test_duplicate_delivery_can_claim_only_once_until_lease_expires() -> None:
    job_id, token = uuid4(), uuid4()
    session = LifecycleSession([_lease_row(job_id, token)])

    lease = await claim_job(cast(AsyncSession, session), job_id=job_id)

    assert lease == JobLease(
        job_id=job_id,
        token=token,
        attempt=1,
        lease_until=datetime(2026, 12, 6, tzinfo=UTC),
    )
    assert "attempts >= max_attempts" in session.statements[0]
    statement = session.statements[1]
    assert "status = 'queued'" in statement
    assert "available_at <= now()" in statement
    assert "status = 'queued'" in statement
    assert "lease_until <= now()" not in statement
    assert "attempts = attempts + 1" in statement
    assert session.parameters[1] is not None
    assert session.parameters[1]["job_id"] == job_id


@pytest.mark.asyncio
async def test_stale_lease_cannot_renew_or_complete_job() -> None:
    lease = JobLease(uuid4(), uuid4(), 1, datetime(2026, 12, 6, tzinfo=UTC))
    session = LifecycleSession(rowcount=0)

    renewed = await renew_job_lease(
        cast(AsyncSession, session), lease=lease, lease_seconds=30
    )
    completed = await complete_job(cast(AsyncSession, session), lease=lease)

    assert renewed is False
    assert completed is False
    assert all("lease_token = :lease_token" in sql for sql in session.statements)
    assert all("lease_until > now()" in sql for sql in session.statements)


@pytest.mark.asyncio
async def test_current_lease_can_fail_terminally_with_diagnostic() -> None:
    lease = JobLease(uuid4(), uuid4(), 3, datetime(2026, 12, 6, tzinfo=UTC))
    session = LifecycleSession()

    failed = await fail_job(
        cast(AsyncSession, session),
        lease=lease,
        error="invalid input",
        retryable=False,
    )

    assert failed is True
    assert "WHEN :retryable AND attempts < max_attempts" in session.statements[0]
    assert session.parameters[0] is not None
    assert session.parameters[0]["retryable"] is False
    assert session.parameters[0]["error"] == "invalid input"
    assert "lease_token = :lease_token" in session.statements[0]
    assert "lease_until > now()" in session.statements[0]


@pytest.mark.asyncio
async def test_retryable_failure_schedules_bounded_backoff() -> None:
    lease = JobLease(uuid4(), uuid4(), 1, datetime(2026, 12, 6, tzinfo=UTC))
    session = LifecycleSession()

    failed = await fail_job(
        cast(AsyncSession, session),
        lease=lease,
        error="provider unavailable",
        retryable=True,
        base_backoff_seconds=10,
        max_backoff_seconds=90,
    )

    assert failed is True
    statement = session.statements[0]
    assert "status = CASE" in statement
    assert "THEN 'queued'" in statement
    assert "ELSE 'failed'" in statement
    assert "available_at = CASE" in statement
    assert "power(2.0, GREATEST(attempts - 1, 0))" in statement
    assert "(0.5 + random() * 0.5)" in statement
    assert session.parameters[0] is not None
    assert session.parameters[0]["retryable"] is True
    assert session.parameters[0]["base_backoff_seconds"] == 10
    assert session.parameters[0]["max_backoff_seconds"] == 90


@pytest.mark.asyncio
async def test_reconciler_finalizes_expired_exhausted_leases_without_redelivery() -> (
    None
):
    session = LifecycleSession()

    reconciled = await reconcile_exhausted_leases(cast(AsyncSession, session), limit=25)

    assert reconciled == 2
    statement = session.statements[0]
    assert "status = 'running'" in statement
    assert "lease_until <= now()" in statement
    assert "attempts >= max_attempts" in statement
    assert "FOR UPDATE SKIP LOCKED" in statement
    assert session.parameters[0] is not None
    assert session.parameters[0]["limit"] == 25
