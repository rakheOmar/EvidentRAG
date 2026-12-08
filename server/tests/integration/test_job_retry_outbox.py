from __future__ import annotations

import os
from collections.abc import AsyncIterator
from uuid import uuid4, uuid5

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import DatabaseSettings
from app.infrastructure.db.job_lifecycle import (
    claim_job,
    create_job,
    fail_job,
    reconcile_expired_leases,
)
from app.infrastructure.db.session import build_database_url
from tests.support.settings import is_disposable_database


@pytest.fixture
async def retry_outbox_database() -> AsyncIterator[async_sessionmaker]:
    database_name = os.getenv("TEST_POSTGRES_DB", "")
    if not is_disposable_database(database_name):
        pytest.skip(
            "set TEST_POSTGRES_DB to a disposable database to run PostgreSQL integration tests"
        )
    schema = f"job_retry_outbox_{uuid4().hex}"
    settings = DatabaseSettings(
        host=os.getenv("TEST_POSTGRES_HOST", "127.0.0.1"),
        port=int(os.getenv("TEST_POSTGRES_PORT", "15432")),
        user=os.getenv("TEST_POSTGRES_USER", "evidentrag_test"),
        password=os.getenv("TEST_POSTGRES_PASSWORD", "evidentrag_test"),
        db=database_name,
    )
    admin = create_async_engine(build_database_url(settings))
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        build_database_url(settings),
        connect_args={"server_settings": {"search_path": schema}},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("""
                CREATE TABLE job_records (
                    id uuid PRIMARY KEY, job_type text NOT NULL, payload jsonb NOT NULL,
                    owner_id text,
                    status text NOT NULL, attempts integer NOT NULL,
                    max_attempts integer NOT NULL, available_at timestamptz NOT NULL DEFAULT now(),
                    lease_token uuid, lease_until timestamptz, last_error text,
                    created_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            )
            await conn.execute(
                text("""
                CREATE TABLE outbox_events (
                    id uuid PRIMARY KEY, event_type text NOT NULL,
                    aggregate_type text NOT NULL, aggregate_id uuid NOT NULL,
                    payload jsonb NOT NULL, attempts integer NOT NULL DEFAULT 0,
                    retry_count integer NOT NULL DEFAULT 0,
                    available_at timestamptz NOT NULL DEFAULT now(),
                    dispatched_at timestamptz, lease_token uuid, lease_until timestamptz,
                    failed_at timestamptz, last_error text,
                    created_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            )
        yield factory
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


@pytest.mark.integration
async def test_ingestion_job_emits_consumer_contract_with_trace(
    retry_outbox_database: async_sessionmaker,
) -> None:
    job_id = uuid4()
    document_id = str(uuid4())
    async with retry_outbox_database() as session:
        await create_job(
            session,
            job_id=job_id,
            job_type="ingestion",
            payload={
                "document_id": document_id,
                "trace_context": {"traceparent": "00-ingestion"},
            },
        )
        await session.commit()

    async with retry_outbox_database() as session:
        event = (
            (
                await session.execute(
                    text("""
                    SELECT event_type, payload
                    FROM outbox_events WHERE aggregate_id=:id
                """),
                    {"id": job_id},
                )
            )
            .mappings()
            .one()
        )
        assert event["event_type"] == "document.ingestion_requested"
        assert event["payload"]["document_id"] == document_id
        assert event["payload"]["trace_context"] == {"traceparent": "00-ingestion"}


@pytest.mark.integration
async def test_retry_transition_records_due_stable_delivery_atomically(
    retry_outbox_database: async_sessionmaker,
) -> None:
    job_id = uuid4()
    async with retry_outbox_database() as session:
        await session.execute(
            text("""
            INSERT INTO job_records (id, job_type, payload, status, attempts, max_attempts)
            VALUES (
                :id, 'query',
                jsonb_build_object(
                    'message_id', CAST(:message_id AS text),
                    'trace_context', jsonb_build_object('traceparent', '00-test')
                ),
                'queued', 0, 3
            )
        """),
            {"id": job_id, "message_id": str(uuid4())},
        )
        lease = await claim_job(session, job_id=job_id)
        assert lease is not None
        assert await fail_job(
            session,
            lease=lease,
            error="temporary",
            retryable=True,
            base_backoff_seconds=30,
            max_backoff_seconds=30,
        )
        await session.commit()

    async with retry_outbox_database() as session:
        event = (
            (
                await session.execute(
                    text("""
            SELECT event.id, event.event_type, event.payload, event.available_at,
                   job.available_at AS job_available
            FROM outbox_events event JOIN job_records job ON job.id = event.aggregate_id
            WHERE job.id = :id
        """),
                    {"id": job_id},
                )
            )
            .mappings()
            .one()
        )
        assert event["id"] == uuid5(job_id, "retry:1")
        assert event["event_type"] == "query.submitted"
        assert event["payload"]["message_id"]
        assert event["payload"]["trace_context"] == {"traceparent": "00-test"}
        assert event["available_at"] == event["job_available"]
        assert (
            event["available_at"]
            > (await session.execute(text("SELECT now()"))).scalar_one()
        )
        await session.rollback()

    async with retry_outbox_database() as session:
        lease_token = uuid4()
        await session.execute(
            text("""
            UPDATE job_records SET status='running', attempts=2, lease_token=:token,
                lease_until=now() - interval '1 second', available_at=now()
            WHERE id=:id
        """),
            {"id": job_id, "token": lease_token},
        )
        # Expired running attempts cannot be claimed directly; reconciliation
        # returns them to queued with a newly scheduled delivery intent.
        assert await claim_job(session, job_id=job_id) is None
        assert await reconcile_expired_leases(session, limit=1) == 1
        await session.commit()

    async with retry_outbox_database() as session:
        events = (
            (
                await session.execute(
                    text("""
                    SELECT id, event_type, payload, available_at
                    FROM outbox_events WHERE aggregate_id=:id
                    ORDER BY created_at, id
                """),
                    {"id": job_id},
                )
            )
            .mappings()
            .all()
        )
        assert len(events) == 2
        assert events[1]["id"] == uuid5(job_id, "retry:2")
        assert events[1]["event_type"] == "query.submitted"
        assert events[1]["payload"]["trace_context"] == {"traceparent": "00-test"}
        job_available = (
            await session.execute(
                text("SELECT available_at FROM job_records WHERE id=:id"),
                {"id": job_id},
            )
        ).scalar_one()
        assert events[1]["available_at"] == job_available
