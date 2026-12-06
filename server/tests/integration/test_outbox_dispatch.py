from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Table, delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import DatabaseSettings
from app.infrastructure.db.models import OutboxEvent
from app.infrastructure.db.outbox import (
    DefinitivePublishError,
    dispatch_outbox_batch,
    enqueue_outbox_event,
    list_failed_outbox_events,
    recover_failed_outbox_event,
)
from app.infrastructure.db.session import build_database_url

_created_event_ids: set[UUID] = set()


@pytest.fixture
async def outbox_database() -> AsyncIterator[async_sessionmaker]:
    database_name = os.getenv("TEST_POSTGRES_DB")
    if database_name is None:
        pytest.skip(
            "set TEST_POSTGRES_DB=test_ownership to run PostgreSQL integration tests"
        )
    if database_name != "test_ownership":
        pytest.fail(
            "outbox integration tests only permit TEST_POSTGRES_DB=test_ownership"
        )
    if os.getenv("TEST_POSTGRES_HOST", "127.0.0.1") != "127.0.0.1":
        pytest.fail("outbox integration tests only permit PostgreSQL at 127.0.0.1")
    if os.getenv("TEST_POSTGRES_PORT", "15432") != "15432":
        pytest.fail("outbox integration tests only permit PostgreSQL port 15432")

    settings = DatabaseSettings(
        host="127.0.0.1",
        port=int(os.getenv("TEST_POSTGRES_PORT", "15432")),
        user=os.getenv("TEST_POSTGRES_USER", "evidentrag_test"),
        password=os.getenv("TEST_POSTGRES_PASSWORD", "evidentrag_test"),
        db="test_ownership",
    )
    engine = create_async_engine(build_database_url(settings))
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync_connection: cast(Table, OutboxEvent.__table__).create(
                    sync_connection, checkfirst=True
                )
            )
        yield session_factory
    finally:
        if _created_event_ids:
            async with session_factory() as session:
                await session.execute(
                    delete(OutboxEvent).where(
                        OutboxEvent.id.in_(tuple(_created_event_ids))
                    )
                )
                await session.commit()
            _created_event_ids.clear()
        await engine.dispose()


class RecordingPublisher:
    def __init__(self) -> None:
        self.published: list[tuple[str, str, dict]] = []

    async def publish(self, *, event_type: str, message_id: str, payload: dict) -> None:
        self.published.append((event_type, message_id, payload))


class RejectingPublisher:
    async def publish(self, *, event_type: str, message_id: str, payload: dict) -> None:
        raise DefinitivePublishError("unroutable")


class BlockingPublisher(RecordingPublisher):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def publish(self, *, event_type: str, message_id: str, payload: dict) -> None:
        await super().publish(
            event_type=event_type, message_id=message_id, payload=payload
        )
        self.started.set()
        await self.release.wait()


async def _insert_event(session_factory: async_sessionmaker) -> UUID:
    event_id = uuid4()
    _created_event_ids.add(event_id)
    async with session_factory() as session:
        enqueue_outbox_event(
            session,
            event_id=event_id,
            event_type="query.submitted",
            aggregate_type="message",
            aggregate_id=uuid4(),
            payload={"message_id": str(uuid4()), "traceparent": "00-test-trace"},
        )
        await session.commit()
    return event_id


async def _event(session_factory: async_sessionmaker, event_id: UUID) -> OutboxEvent:
    async with session_factory() as session:
        return (
            await session.execute(select(OutboxEvent).where(OutboxEvent.id == event_id))
        ).scalar_one()


async def _recovery_cli(*args: str) -> tuple[int, str]:
    env = os.environ | {
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_PORT": os.getenv("TEST_POSTGRES_PORT", "15432"),
        "POSTGRES_USER": os.getenv("TEST_POSTGRES_USER", "evidentrag_test"),
        "POSTGRES_PASSWORD": os.getenv("TEST_POSTGRES_PASSWORD", "evidentrag_test"),
        "POSTGRES_DB": "test_ownership",
        "OTEL_ENABLED": "false",
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.infrastructure.db.outbox_recovery",
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode is not None, stderr.decode()
    return process.returncode, stdout.decode()


@pytest.mark.integration
async def test_cli_inspects_specific_failure_beyond_list_and_redacts_diagnostics(
    outbox_database: async_sessionmaker,
) -> None:
    failed_at = datetime(2020, 1, 1, tzinfo=UTC)
    event_ids = [uuid4() for _ in range(101)]
    _created_event_ids.update(event_ids)
    async with outbox_database() as session:
        for event_id in event_ids:
            event = enqueue_outbox_event(
                session,
                event_id=event_id,
                event_type="query.submitted",
                aggregate_type="message",
                aggregate_id=uuid4(),
                payload={"secret": "payload-secret"},
            )
            event.failed_at = failed_at
            event.attempts = 1
            event.retry_count = 1
            event.last_error = "credential-secret and message-secret"
        await session.commit()

    target = max(event_ids)
    code, output = await _recovery_cli("list", "--limit", "100")
    assert code == 0
    assert str(target) not in output
    assert "secret" not in output
    code, output = await _recovery_cli("list", "--event-id", str(target))
    assert code == 0
    assert "secret" not in output
    item = json.loads(output)
    assert item["event_id"] == str(target)
    code, output = await _recovery_cli(
        "recover", str(target), item["failed_at"], str(item["retry_count"])
    )
    assert code == 0
    assert "not dispatched" in output.lower()
    assert "dispatcher" in output.lower()
    code, output = await _recovery_cli(
        "recover", str(target), item["failed_at"], str(item["retry_count"])
    )
    assert code == 1
    assert "no matching failure" in output.lower()


@pytest.mark.integration
async def test_operator_recovers_only_observed_failure_generation(
    outbox_database: async_sessionmaker,
) -> None:
    event_id = await _insert_event(outbox_database)
    assert (
        await dispatch_outbox_batch(
            outbox_database, RejectingPublisher(), batch_size=1, max_attempts=1
        )
        == 0
    )
    async with outbox_database() as session:
        failures = await list_failed_outbox_events(session, limit=100)
        failure = next(item for item in failures if item.event_id == event_id)
        assert failure.last_error == "DefinitivePublishError: unroutable"
        assert await recover_failed_outbox_event(
            session,
            event_id=event_id,
            failed_at=failure.failed_at,
            retry_count=failure.retry_count,
        )
        await session.commit()

    async with outbox_database() as session:
        assert not await recover_failed_outbox_event(
            session,
            event_id=event_id,
            failed_at=failure.failed_at,
            retry_count=failure.retry_count,
        )
        await session.commit()
    publisher = RecordingPublisher()
    assert await dispatch_outbox_batch(outbox_database, publisher, batch_size=1) == 1
    assert publisher.published[0][1] == str(event_id)
    async with outbox_database() as session:
        assert not await recover_failed_outbox_event(
            session,
            event_id=event_id,
            failed_at=failure.failed_at,
            retry_count=failure.retry_count,
        )


@pytest.mark.integration
async def test_stale_recovery_cannot_reset_a_later_failure(
    outbox_database: async_sessionmaker,
) -> None:
    event_id = await _insert_event(outbox_database)
    await dispatch_outbox_batch(
        outbox_database, RejectingPublisher(), batch_size=1, max_attempts=1
    )
    async with outbox_database() as session:
        failure = next(
            item
            for item in await list_failed_outbox_events(session)
            if item.event_id == event_id
        )
        assert await recover_failed_outbox_event(
            session,
            event_id=event_id,
            failed_at=failure.failed_at,
            retry_count=failure.retry_count,
        )
        await session.commit()
    await dispatch_outbox_batch(
        outbox_database, RejectingPublisher(), batch_size=1, max_attempts=1
    )
    async with outbox_database() as session:
        assert not await recover_failed_outbox_event(
            session,
            event_id=event_id,
            failed_at=failure.failed_at,
            retry_count=failure.retry_count,
        )
        await session.commit()
    publisher = RecordingPublisher()
    assert await dispatch_outbox_batch(outbox_database, publisher, batch_size=1) == 0
    assert not publisher.published


@pytest.mark.integration
async def test_enqueue_rolls_back_with_callers_transaction(
    outbox_database: async_sessionmaker,
) -> None:
    event_id = uuid4()
    async with outbox_database() as session:
        enqueue_outbox_event(
            session,
            event_id=event_id,
            event_type="query.submitted",
            aggregate_type="message",
            aggregate_id=uuid4(),
            payload={"message_id": str(uuid4())},
        )
        await session.rollback()

    async with outbox_database() as session:
        assert await session.get(OutboxEvent, event_id) is None


@pytest.mark.integration
async def test_concurrent_dispatchers_fence_stale_completion_after_lease_expiry(
    outbox_database: async_sessionmaker,
) -> None:
    event_id = await _insert_event(outbox_database)
    publisher_a = BlockingPublisher()
    publisher_b = RecordingPublisher()

    dispatch_a = asyncio.create_task(
        dispatch_outbox_batch(
            outbox_database, publisher_a, batch_size=1, lease_seconds=1
        )
    )
    await asyncio.wait_for(publisher_a.started.wait(), timeout=5)

    # Expire the committed claim while dispatcher A is blocked in broker I/O.
    async with outbox_database() as session:
        await session.execute(
            text(
                "UPDATE outbox_events SET lease_until = now() - interval '1 second' "
                "WHERE id = :id"
            ),
            {"id": event_id},
        )
        await session.commit()

    delivered_b = await dispatch_outbox_batch(
        outbox_database, publisher_b, batch_size=1, lease_seconds=1
    )
    publisher_a.release.set()
    delivered_a = await dispatch_a

    assert delivered_b == 1
    assert delivered_a == 0
    assert len(publisher_a.published) == 1
    assert len(publisher_b.published) == 1
    row = await _event(outbox_database, event_id)
    assert row.dispatched_at is not None
    assert row.lease_token is None
    assert row.lease_until is None


@pytest.mark.integration
async def test_expired_lease_is_reclaimed_and_confirmed_publication_is_persisted(
    outbox_database: async_sessionmaker,
) -> None:
    event_id = await _insert_event(outbox_database)
    async with outbox_database() as session:
        await session.execute(
            text(
                "UPDATE outbox_events SET lease_token = :token, "
                "lease_until = now() - interval '1 second' WHERE id = :id"
            ),
            {"id": event_id, "token": uuid4()},
        )
        await session.commit()

    publisher = RecordingPublisher()
    delivered = await dispatch_outbox_batch(
        outbox_database, publisher, batch_size=1, lease_seconds=1
    )

    assert delivered == 1
    assert publisher.published[0][0] == "query.submitted"
    assert publisher.published[0][1] == str(event_id)
    assert (await _event(outbox_database, event_id)).dispatched_at is not None
