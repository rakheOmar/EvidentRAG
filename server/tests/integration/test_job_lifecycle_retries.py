from __future__ import annotations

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
    fail_job,
    reconcile_exhausted_leases,
)
from app.infrastructure.db.models import OutboxEvent
from app.infrastructure.db.session import build_database_url
from tests.support.settings import is_disposable_database


@pytest.fixture
async def retry_database() -> AsyncIterator[async_sessionmaker]:
    database_name = os.getenv("TEST_POSTGRES_DB", "")
    if not is_disposable_database(database_name):
        pytest.skip(
            "set TEST_POSTGRES_DB to a disposable database to run PostgreSQL integration tests"
        )
    if os.getenv("TEST_POSTGRES_HOST", "127.0.0.1") != "127.0.0.1":
        pytest.fail("job lifecycle tests only permit PostgreSQL at 127.0.0.1")
    if os.getenv("TEST_POSTGRES_PORT", "15432") != "15432":
        pytest.fail("job lifecycle tests only permit PostgreSQL port 15432")

    schema = f"job_retry_lifecycle_{uuid4().hex}"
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
async def test_retryable_failure_delays_claim_and_exhaustion_becomes_terminal(
    retry_database: async_sessionmaker,
) -> None:
    job_id = uuid4()
    async with retry_database() as session:
        await session.execute(
            text(
                """
                INSERT INTO job_records
                    (id, job_type, payload, status, attempts, max_attempts)
                VALUES (
                    :id, 'query',
                    jsonb_build_object('message_id', CAST(:message_id AS text)),
                    'queued', 0, 2
                )
                """
            ),
            {"id": job_id, "message_id": str(uuid4())},
        )
        first = await claim_job(session, job_id=job_id)
        assert first is not None
        assert await fail_job(
            session,
            lease=first,
            error="temporary upstream failure",
            retryable=True,
            base_backoff_seconds=30,
            max_backoff_seconds=60,
        )
        await session.commit()

    async with retry_database() as session:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT status, available_at > now() AS delayed, last_error "
                        "FROM job_records WHERE id = :id"
                    ),
                    {"id": job_id},
                )
            )
            .mappings()
            .one()
        )
        assert row["status"] == "queued"
        assert row["delayed"] is True
        assert row["last_error"] == "temporary upstream failure"
        delay = (
            await session.execute(
                text(
                    "SELECT extract(epoch FROM available_at - now()) "
                    "FROM job_records WHERE id = :id"
                ),
                {"id": job_id},
            )
        ).scalar_one()
        assert 10 <= delay < 30
        assert await claim_job(session, job_id=job_id) is None
        await session.execute(
            text(
                "UPDATE job_records SET available_at = now() - interval '1 second' "
                "WHERE id = :id"
            ),
            {"id": job_id},
        )
        second = await claim_job(session, job_id=job_id)
        assert second is not None and second.attempt == 2
        assert await fail_job(
            session, lease=second, error="still unavailable", retryable=True
        )
        await session.commit()

    async with retry_database() as session:
        row = (
            (
                await session.execute(
                    text("SELECT status, lease_token FROM job_records WHERE id = :id"),
                    {"id": job_id},
                )
            )
            .mappings()
            .one()
        )
        assert row["status"] == "failed"
        assert row["lease_token"] is None


@pytest.mark.integration
async def test_reconciler_finalizes_expired_exhausted_lease_without_claim(
    retry_database: async_sessionmaker,
) -> None:
    job_id, token = uuid4(), uuid4()
    async with retry_database() as session:
        await session.execute(
            text(
                """
                INSERT INTO job_records
                    (id, job_type, payload, status, attempts, max_attempts,
                     lease_token, lease_until, last_error)
                VALUES (
                    :id, 'query', '{}'::jsonb, 'running', 3, 3,
                    :token, now() - interval '1 second', NULL
                )
                """
            ),
            {"id": job_id, "token": token},
        )
        assert len(await reconcile_exhausted_leases(session, limit=1)) == 1
        await session.commit()

    async with retry_database() as session:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT status, lease_token, lease_until, last_error "
                        "FROM job_records WHERE id = :id"
                    ),
                    {"id": job_id},
                )
            )
            .mappings()
            .one()
        )
        assert row["status"] == "failed"
        assert row["lease_token"] is None
        assert row["lease_until"] is None
        assert row["last_error"] == "lease expired after final attempt"
