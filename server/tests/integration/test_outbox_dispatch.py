from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

import aio_pika
import pytest
from aio_pika import ExchangeType
from sqlalchemy import Table, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.infrastructure.db.models import OutboxEvent
from app.infrastructure.db.outbox import (
    DefinitivePublishError,
    dispatch_outbox_batch,
    enqueue_outbox_event,
    find_failed_outbox_event,
    list_failed_outbox_events,
    recover_failed_outbox_event,
)
from app.infrastructure.messaging.outbox_dispatcher import OutboxDispatcher
from app.infrastructure.messaging.rabbitmq_publisher import RabbitMQPublisher
from tests.support.postgres_schema import postgres_schema_session_factory


@pytest.fixture
async def outbox_database() -> AsyncIterator[async_sessionmaker]:
    async with postgres_schema_session_factory(
        purpose="outbox integration tests",
        prefix="outbox_dispatch",
        tables=[cast(Table, OutboxEvent.__table__)],
    ) as session_factory:
        yield session_factory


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


async def _recovery_cli(schema: str, *args: str) -> tuple[int, str]:
    env = os.environ | {
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_PORT": os.getenv("TEST_POSTGRES_PORT", "15432"),
        "POSTGRES_USER": os.getenv("TEST_POSTGRES_USER", "evidentrag_test"),
        "POSTGRES_PASSWORD": os.getenv("TEST_POSTGRES_PASSWORD", "evidentrag_test"),
        "POSTGRES_DB": os.environ["TEST_POSTGRES_DB"],
        "OTEL_ENABLED": "false",
    }
    runner = (
        "import os, sys; "
        "from sqlalchemy.ext.asyncio import create_async_engine; "
        "from app.infrastructure.db import outbox_recovery; "
        "from app.infrastructure.db.session import build_database_url; "
        "outbox_recovery.create_engine = lambda db: create_async_engine("
        "build_database_url(db), "
        f"connect_args={{'server_settings': {{'search_path': {schema!r}}}}}); "
        "sys.argv = ['app.infrastructure.db.outbox_recovery', *sys.argv[1:]]; "
        "outbox_recovery.main()"
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        runner,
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
    async with outbox_database() as session:
        schema = str(
            (await session.execute(text("SELECT current_schema()"))).scalar_one()
        )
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
    code, output = await _recovery_cli(schema, "list", "--limit", "100")
    assert code == 0
    assert str(target) not in output
    assert "secret" not in output
    code, output = await _recovery_cli(schema, "list", "--event-id", str(target))
    assert code == 0
    assert "secret" not in output
    item = json.loads(output)
    assert item["event_id"] == str(target)
    code, output = await _recovery_cli(
        schema, "recover", str(target), item["failed_at"], str(item["retry_count"])
    )
    assert code == 0
    assert "not dispatched" in output.lower()
    assert "dispatcher" in output.lower()
    code, output = await _recovery_cli(
        schema, "recover", str(target), item["failed_at"], str(item["retry_count"])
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
        assert await find_failed_outbox_event(session, event_id=uuid4()) is None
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
        assert await find_failed_outbox_event(session, event_id=event_id) is None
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
        assert await find_failed_outbox_event(session, event_id=event_id) is None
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
        later_failure = await find_failed_outbox_event(session, event_id=event_id)
        assert later_failure is not None
        assert later_failure.event_id == event_id
        assert later_failure.retry_count == 2
        assert later_failure.failed_at >= failure.failed_at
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


@pytest.mark.integration
async def test_outbox_dispatcher_publishes_confirmed_event_and_marks_it_dispatched(
    outbox_database: async_sessionmaker, rabbitmq_test_url: str
) -> None:
    connection = await aio_pika.connect_robust(rabbitmq_test_url)
    channel = await connection.channel()
    exchange = await channel.declare_exchange(
        f"dispatcher-itest-{uuid4().hex}", ExchangeType.TOPIC, durable=True
    )
    queue = await channel.declare_queue(f"dispatcher-itest-{uuid4().hex}", durable=True)
    await queue.bind(exchange, "query.submitted")
    publisher = RabbitMQPublisher(exchange=exchange.name, url=rabbitmq_test_url)
    await publisher.start()
    try:
        event_id = await _insert_event(outbox_database)
        dispatcher = OutboxDispatcher(
            session_factory=outbox_database, publisher=publisher
        )

        delivered = await dispatcher.dispatch_once()

        assert delivered == 1
        message = await queue.get(timeout=5, fail=True)
        assert message.message_id == str(event_id)
        await message.ack()
        assert (await _event(outbox_database, event_id)).dispatched_at is not None
    finally:
        await publisher.close()
        await queue.delete()
        await exchange.delete()
        await connection.close()


@pytest.mark.integration
async def test_outbox_dispatcher_leaves_rejected_event_undispatched(
    outbox_database: async_sessionmaker, rabbitmq_test_url: str
) -> None:
    connection = await aio_pika.connect_robust(rabbitmq_test_url)
    channel = await connection.channel()
    exchange = await channel.declare_exchange(
        f"dispatcher-itest-{uuid4().hex}", ExchangeType.TOPIC, durable=True
    )
    publisher = RabbitMQPublisher(exchange=exchange.name, url=rabbitmq_test_url)
    await publisher.start()
    try:
        event_id = await _insert_event(outbox_database)
        dispatcher = OutboxDispatcher(
            session_factory=outbox_database, publisher=publisher
        )

        delivered = await dispatcher.dispatch_once()

        assert delivered == 0
        event = await _event(outbox_database, event_id)
        assert event.dispatched_at is None
        assert event.retry_count == 1
    finally:
        await publisher.close()
        await exchange.delete()
        await connection.close()


@pytest.mark.integration
async def test_dispatch_outbox_batch_delivers_multiple_due_events_up_to_batch_size(
    outbox_database: async_sessionmaker,
) -> None:
    event_ids = [await _insert_event(outbox_database) for _ in range(3)]
    publisher = RecordingPublisher()

    first_batch = await dispatch_outbox_batch(outbox_database, publisher, batch_size=2)
    second_batch = await dispatch_outbox_batch(outbox_database, publisher, batch_size=5)

    assert first_batch == 2
    assert second_batch == 1
    assert {UUID(message_id) for _, message_id, _ in publisher.published} == set(
        event_ids
    )
    for event_id in event_ids:
        assert (await _event(outbox_database, event_id)).dispatched_at is not None
