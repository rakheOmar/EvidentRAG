from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, Table, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import DatabaseSettings
from app.infrastructure.db.job_lifecycle import (
    claim_job,
    complete_job,
    create_job,
    reconcile_expired_leases,
    renew_job_lease,
)
from app.infrastructure.db.models import OutboxEvent
from app.infrastructure.db.session import build_database_url
from tests.support.settings import is_disposable_database


@pytest.fixture
async def job_database() -> AsyncIterator[async_sessionmaker]:
    database_name = os.getenv("TEST_POSTGRES_DB", "")
    if not is_disposable_database(database_name):
        pytest.skip(
            "set TEST_POSTGRES_DB to a disposable database to run PostgreSQL integration tests"
        )
    if os.getenv("TEST_POSTGRES_HOST", "127.0.0.1") != "127.0.0.1":
        pytest.fail("job lifecycle tests only permit PostgreSQL at 127.0.0.1")
    if os.getenv("TEST_POSTGRES_PORT", "15432") != "15432":
        pytest.fail("job lifecycle tests only permit PostgreSQL port 15432")

    schema = f"job_lifecycle_{uuid4().hex}"
    settings = DatabaseSettings(
        host="127.0.0.1",
        port=int(os.getenv("TEST_POSTGRES_PORT", "15432")),
        user=os.getenv("TEST_POSTGRES_USER", "evidentrag_test"),
        password=os.getenv("TEST_POSTGRES_PASSWORD", "evidentrag_test"),
        db=database_name,
    )
    admin_engine = create_async_engine(build_database_url(settings))
    async with admin_engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        build_database_url(settings),
        connect_args={"server_settings": {"search_path": schema}},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    CREATE TABLE job_records (
                        id uuid PRIMARY KEY,
                        job_type text NOT NULL,
                        owner_id text,
                        payload jsonb NOT NULL,
                        status text NOT NULL,
                        attempts integer NOT NULL,
                        max_attempts integer NOT NULL,
                        available_at timestamptz NOT NULL DEFAULT now(),
                        lease_token uuid,
                        lease_until timestamptz,
                        last_error text,
                        created_at timestamptz NOT NULL DEFAULT now()
                    )
                    """
                )
            )
            metadata = MetaData()
            outbox_table = cast(Table, OutboxEvent.__table__).to_metadata(
                metadata, schema=schema
            )
            await connection.run_sync(lambda conn: outbox_table.create(conn))
        yield factory
    finally:
        await engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin_engine.dispose()


@pytest.mark.integration
async def test_job_and_outbox_are_atomic_in_caller_transaction(
    job_database: async_sessionmaker,
) -> None:
    job_id, event_id = uuid4(), uuid4()
    async with job_database() as session:
        await create_job(
            session,
            job_id=job_id,
            event_id=event_id,
            job_type="query",
            payload={"message_id": str(uuid4())},
        )
        await session.rollback()

    async with job_database() as session:
        assert await session.get(OutboxEvent, event_id) is None
        assert (
            await session.execute(
                text("SELECT count(*) FROM job_records WHERE id = :id"), {"id": job_id}
            )
        ).scalar_one() == 0


@pytest.mark.integration
async def test_parallel_duplicate_claims_only_grant_one_active_lease(
    job_database: async_sessionmaker,
) -> None:
    job_id = uuid4()
    async with job_database() as session:
        await create_job(
            session,
            job_id=job_id,
            job_type="query",
            payload={"message_id": str(uuid4())},
        )
        await session.commit()

    async def claim():
        async with job_database() as session:
            lease = await claim_job(session, job_id=job_id)
            await session.commit()
            return lease

    claims = await asyncio.gather(claim(), claim())
    assert sum(lease is not None for lease in claims) == 1


@pytest.mark.integration
async def test_expired_lease_is_reclaimed_and_old_token_is_fenced(
    job_database: async_sessionmaker,
) -> None:
    job_id = uuid4()
    async with job_database() as session:
        await create_job(
            session,
            job_id=job_id,
            job_type="query",
            payload={"message_id": str(uuid4())},
        )
        await session.commit()
    async with job_database() as session:
        first = await claim_job(session, job_id=job_id, lease_seconds=1)
        assert first is not None
        await session.commit()
        await session.execute(
            text(
                "UPDATE job_records SET lease_until = now() - interval '1 second' WHERE id = :id"
            ),
            {"id": job_id},
        )
        await session.commit()
    async with job_database() as session:
        assert await reconcile_expired_leases(session, limit=1) == 1
        # The reconciler schedules a backed-off retry; make it due now so this
        # test can focus on fencing the stale token.
        await session.execute(
            text(
                "UPDATE job_records SET available_at = now() - interval '1 second' WHERE id = :id"
            ),
            {"id": job_id},
        )
        second = await claim_job(session, job_id=job_id, lease_seconds=30)
        assert second is not None
        assert second.token != first.token
        await session.commit()
        assert await complete_job(session, lease=first) is False
        assert await complete_job(session, lease=second) is True
        await session.commit()


@pytest.mark.integration
async def test_renew_job_lease_extends_active_lease_and_rejects_stale_or_non_running(
    job_database: async_sessionmaker,
) -> None:
    job_id = uuid4()
    async with job_database() as session:
        await create_job(
            session,
            job_id=job_id,
            job_type="query",
            payload={"message_id": str(uuid4())},
        )
        await session.commit()

    async with job_database() as session:
        lease = await claim_job(session, job_id=job_id, lease_seconds=10)
        assert lease is not None
        await session.commit()

        assert await renew_job_lease(session, lease=lease, lease_seconds=120) is True
        await session.commit()

        renewed_until = (
            await session.execute(
                text("SELECT lease_until FROM job_records WHERE id = :id"),
                {"id": job_id},
            )
        ).scalar_one()
        assert renewed_until > lease.lease_until

        stale_lease = type(lease)(
            job_id=lease.job_id,
            token=uuid4(),
            attempt=lease.attempt,
            lease_until=lease.lease_until,
            lease_seconds=lease.lease_seconds,
        )
        assert (
            await renew_job_lease(session, lease=stale_lease, lease_seconds=300)
            is False
        )
        await session.commit()

        unchanged_until = (
            await session.execute(
                text("SELECT lease_until FROM job_records WHERE id = :id"),
                {"id": job_id},
            )
        ).scalar_one()
        assert unchanged_until == renewed_until

        assert await complete_job(session, lease=lease) is True
        await session.commit()
        assert await renew_job_lease(session, lease=lease, lease_seconds=300) is False
        await session.commit()

        row = (
            (
                await session.execute(
                    text("SELECT status, lease_until FROM job_records WHERE id = :id"),
                    {"id": job_id},
                )
            )
            .mappings()
            .one()
        )
        assert row["status"] == "completed"
        assert row["lease_until"] is None
