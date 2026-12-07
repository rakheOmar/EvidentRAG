from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4, uuid5

import pytest
from faststream.rabbit import RabbitMessage
from sqlalchemy import Table, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.infrastructure.db.job_lifecycle import (
    JobLease,
    StaleJobAttemptError,
    cancel_job,
    claim_job,
    create_job,
)
from app.infrastructure.db.models import JobRecord, Message, OutboxEvent, Thread
from app.infrastructure.messaging.contracts import build_job_delivery_envelope
from app.infrastructure.messaging.outbox_dispatcher import reconcile_jobs
from app.infrastructure.messaging.rabbitmq_consumer import RabbitMQConsumerHandlers
from tests.support.postgres_schema import postgres_schema_session_factory


@pytest.fixture
async def job_database() -> AsyncIterator[async_sessionmaker]:
    async with postgres_schema_session_factory(
        purpose="durable consumer integration tests",
        prefix="durable_consumer",
        tables=[
            cast(Table, Thread.__table__),
            cast(Table, Message.__table__),
            cast(Table, JobRecord.__table__),
            cast(Table, OutboxEvent.__table__),
        ],
    ) as session_factory:
        yield session_factory


class RecordingMessage:
    def __init__(self, on_ack: Callable[[], Awaitable[None]] | None = None) -> None:
        self.acked = False
        self.rejected = False
        self._on_ack = on_ack

    async def ack(self) -> None:
        if self._on_ack is not None:
            await self._on_ack()
        self.acked = True

    async def reject(self, *, requeue: bool) -> None:
        self.rejected = True
        self.requeue = requeue


class RecordingWorker:
    def __init__(
        self, on_call: Callable[[JobLease | None], Awaitable[None]] | None = None
    ) -> None:
        self.calls: list[tuple[str, dict[str, str] | None, JobLease | None]] = []
        self._on_call = on_call

    async def __call__(
        self,
        context: dict[str, Any],
        identity: str,
        trace_context: dict[str, str] | None,
        *,
        lease: JobLease | None = None,
    ) -> None:
        self.calls.append((identity, trace_context, lease))
        if self._on_call is not None:
            await self._on_call(lease)


async def _create_query_job(
    session_factory: async_sessionmaker,
    message_id: UUID,
    *,
    max_attempts: int = 3,
) -> UUID:
    async with session_factory() as session:
        job_id = await create_job(
            session,
            job_type="query",
            payload={"message_id": str(message_id)},
            max_attempts=max_attempts,
        )
        await session.commit()
    return job_id


async def _expire_lease(session_factory: async_sessionmaker, job_id: UUID) -> None:
    async with session_factory() as session:
        await session.execute(
            update(JobRecord)
            .where(JobRecord.id == job_id)
            .values(lease_until=func.now() - timedelta(seconds=1))
        )
        await session.commit()


def _handlers(
    session_factory: async_sessionmaker,
    worker: RecordingWorker,
    *,
    durable: bool = True,
) -> RabbitMQConsumerHandlers:
    return RabbitMQConsumerHandlers(
        context={},
        session_factory=session_factory,
        durable=durable,
        query_worker=worker,
        ingestion_worker=worker,
    )


def _raising_worker(error: Exception) -> RecordingWorker:
    async def raise_error(_lease: JobLease | None) -> None:
        raise error

    return RecordingWorker(on_call=raise_error)


def _query_envelope(job_id: UUID, message_id: UUID) -> dict[str, Any]:
    _, envelope = build_job_delivery_envelope(
        job_id=job_id,
        job_type="query",
        payload={"message_id": str(message_id)},
    )
    return envelope


@pytest.mark.integration
async def test_query_consumer_claims_job_before_running_worker(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    observed: dict[str, Any] = {}

    async def inspect(lease: JobLease | None) -> None:
        async with job_database() as session:
            job = await session.get(JobRecord, job_id)
            assert job is not None
            observed["status"] = job.status
            observed["attempts"] = job.attempts
        observed["lease"] = lease

    worker = RecordingWorker(on_call=inspect)

    await _handlers(job_database, worker).handle_query(
        _query_envelope(job_id, message_id),
        cast(RabbitMessage, RecordingMessage()),
    )

    assert observed["status"] == "running"
    assert observed["attempts"] == 1
    assert observed["lease"] is not None
    assert observed["lease"].job_id == job_id
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
    assert job is not None
    assert job.status == "completed"


@pytest.mark.integration
async def test_query_consumer_acks_only_after_terminal_state_is_durable(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    ack_observed: dict[str, Any] = {}

    async def on_ack() -> None:
        async with job_database() as session:
            job = await session.get(JobRecord, job_id)
            assert job is not None
            ack_observed["status"] = job.status

    message = RecordingMessage(on_ack=on_ack)

    await _handlers(job_database, RecordingWorker()).handle_query(
        _query_envelope(job_id, message_id), cast(RabbitMessage, message)
    )

    assert message.acked
    assert ack_observed["status"] == "completed"


@pytest.mark.integration
async def test_query_consumer_defers_delivery_while_lease_is_held(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    async with job_database() as session:
        lease = await claim_job(session, job_id=job_id)
        await session.commit()
    assert lease is not None
    worker = RecordingWorker()
    message = RecordingMessage()

    await _handlers(job_database, worker).handle_query(
        _query_envelope(job_id, message_id), cast(RabbitMessage, message)
    )

    assert worker.calls == []
    assert message.acked
    async with job_database() as session:
        events = list(
            (
                await session.scalars(
                    select(OutboxEvent).order_by(OutboxEvent.available_at)
                )
            ).all()
        )
    deferred = [event for event in events if event.payload.get("job_id") == str(job_id)]
    assert len(deferred) == 2
    retry_event = deferred[-1]
    assert retry_event.event_type == "query.submitted"
    assert retry_event.available_at >= lease.lease_until
    assert retry_event.dispatched_at is None


@pytest.mark.integration
async def test_query_consumer_acks_cancelled_delivery_without_deferring(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    async with job_database() as session:
        lease = await claim_job(session, job_id=job_id)
        await session.commit()
    assert lease is not None
    async with job_database() as session:
        assert await cancel_job(session, job_id=job_id)
        await session.commit()
    async with job_database() as session:
        outbox_before = set((await session.scalars(select(OutboxEvent.id))).all())

    worker = RecordingWorker()
    message = RecordingMessage()
    await _handlers(job_database, worker).handle_query(
        _query_envelope(job_id, message_id), cast(RabbitMessage, message)
    )

    assert worker.calls == []
    assert message.acked
    async with job_database() as session:
        outbox_after = set((await session.scalars(select(OutboxEvent.id))).all())
    assert outbox_after == outbox_before


@pytest.mark.integration
async def test_stale_attempt_defers_delivery_for_a_still_running_job(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    leases: list[JobLease] = []

    async def supersede(lease: JobLease | None) -> None:
        assert lease is not None
        leases.append(lease)
        raise StaleJobAttemptError("superseded")

    message = RecordingMessage()
    await _handlers(job_database, RecordingWorker(on_call=supersede)).handle_query(
        _query_envelope(job_id, message_id), cast(RabbitMessage, message)
    )

    assert message.acked
    assert len(leases) == 1
    lease = leases[0]
    async with job_database() as session:
        event = await session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.id == uuid5(job_id, f"claim-defer:{lease.token}")
            )
        )
        job = await session.get(JobRecord, job_id)
    assert event is not None
    assert event.available_at >= lease.lease_until
    assert job is not None
    assert job.status == "running"


@pytest.mark.integration
async def test_stale_attempt_reconciles_an_expired_lease(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)

    async def expire_then_raise(lease: JobLease | None) -> None:
        assert lease is not None
        await _expire_lease(job_database, job_id)
        raise StaleJobAttemptError("lease expired")

    message = RecordingMessage()
    await _handlers(
        job_database, RecordingWorker(on_call=expire_then_raise)
    ).handle_query(_query_envelope(job_id, message_id), cast(RabbitMessage, message))

    assert message.acked
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
    assert job is not None
    assert job.status == "queued"


@pytest.mark.integration
async def test_final_attempt_failure_terminates_the_running_message(
    job_database: async_sessionmaker,
) -> None:
    async with job_database() as session:
        thread = Thread(owner_id="owner", title="thread", summary="")
        session.add(thread)
        await session.flush()
        assistant = Message(
            thread_id=thread.id,
            position=0,
            role="assistant",
            content_text="",
            status="running",
        )
        session.add(assistant)
        await session.flush()
        message_id = assistant.id
        await session.commit()

    job_id = await _create_query_job(job_database, message_id, max_attempts=1)
    async with job_database() as session:
        lease = await claim_job(session, job_id=job_id)
        await session.commit()
    assert lease is not None
    await _expire_lease(job_database, job_id)

    delivery = RecordingMessage()
    await _handlers(job_database, RecordingWorker()).handle_query(
        _query_envelope(job_id, message_id), cast(RabbitMessage, delivery)
    )

    assert delivery.acked
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
        stored = await session.get(Message, message_id)
    assert job is not None
    assert job.status == "failed"
    assert stored is not None
    assert stored.status == "failed"
    assert stored.error_message is not None


@pytest.mark.integration
async def test_duplicate_delivery_defers_once_for_the_same_lease(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    async with job_database() as session:
        lease = await claim_job(session, job_id=job_id)
        await session.commit()
    assert lease is not None
    handlers = _handlers(job_database, RecordingWorker())
    envelope = _query_envelope(job_id, message_id)

    await handlers.handle_query(envelope, cast(RabbitMessage, RecordingMessage()))
    await handlers.handle_query(envelope, cast(RabbitMessage, RecordingMessage()))

    async with job_database() as session:
        events = list((await session.scalars(select(OutboxEvent))).all())
    deferred = [
        event
        for event in events
        if event.id == uuid5(job_id, f"claim-defer:{lease.token}")
    ]
    assert len(deferred) == 1


@pytest.mark.integration
async def test_query_consumer_uses_legacy_path_when_durable_mode_is_disabled(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    worker = RecordingWorker()
    message = RecordingMessage()

    await _handlers(job_database, worker, durable=False).handle_query(
        _query_envelope(uuid4(), message_id), cast(RabbitMessage, message)
    )

    assert len(worker.calls) == 1
    assert worker.calls[0][2] is None
    assert message.acked


@pytest.mark.integration
async def test_query_consumer_marks_non_retryable_failure_terminal(
    job_database: async_sessionmaker,
) -> None:
    from app.application.query_pipeline.query_pipeline import NonRetryablePipelineError

    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    message = RecordingMessage()

    await _handlers(
        job_database, _raising_worker(NonRetryablePipelineError("bad query"))
    ).handle_query(_query_envelope(job_id, message_id), cast(RabbitMessage, message))

    assert message.acked
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
    assert job is not None
    assert job.status == "failed"
    assert job.last_error is not None
    assert "bad query" in job.last_error


@pytest.mark.integration
async def test_query_consumer_requeues_retryable_failure_with_backoff(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    message = RecordingMessage()

    await _handlers(
        job_database, _raising_worker(RuntimeError("model unavailable"))
    ).handle_query(_query_envelope(job_id, message_id), cast(RabbitMessage, message))

    assert message.acked
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
        retry_events = list(
            (
                await session.scalars(
                    select(OutboxEvent).where(
                        OutboxEvent.event_type == "query.submitted"
                    )
                )
            ).all()
        )
    assert job is not None
    assert job.status == "queued"
    assert job.available_at > datetime.now(UTC)
    assert job.last_error is not None
    assert "model unavailable" in job.last_error
    assert len(retry_events) == 2


@pytest.mark.integration
async def test_query_consumer_reconciles_when_failure_write_does_not_apply(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)

    async def expire_lease_then_raise(lease: JobLease | None) -> None:
        assert lease is not None
        await _expire_lease(job_database, lease.job_id)
        raise RuntimeError("attempt lost its lease")

    message = RecordingMessage()

    await _handlers(
        job_database, RecordingWorker(on_call=expire_lease_then_raise)
    ).handle_query(_query_envelope(job_id, message_id), cast(RabbitMessage, message))

    assert message.acked
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
        retry_event = await session.get(OutboxEvent, uuid5(job_id, "retry:1"))
    assert job is not None
    assert job.status == "queued"
    assert retry_event is not None


@pytest.mark.integration
async def test_query_consumer_recovers_expired_lease_instead_of_deferring(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    async with job_database() as session:
        lease = await claim_job(session, job_id=job_id)
        await session.commit()
    assert lease is not None
    await _expire_lease(job_database, job_id)
    worker = RecordingWorker()
    message = RecordingMessage()

    await _handlers(job_database, worker).handle_query(
        _query_envelope(job_id, message_id), cast(RabbitMessage, message)
    )

    assert worker.calls == []
    assert message.acked
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
        events = list((await session.scalars(select(OutboxEvent))).all())
    assert job is not None
    assert job.status == "queued"
    assert job.lease_token is None
    recovered = [event for event in events if event.id == uuid5(job_id, "retry:1")]
    assert len(recovered) == 1
    deferred = [
        event
        for event in events
        if event.id == uuid5(job_id, f"claim-defer:{lease.token}")
    ]
    assert deferred == []


@pytest.mark.integration
async def test_query_consumer_finalizes_expired_final_attempt(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id, max_attempts=1)
    async with job_database() as session:
        lease = await claim_job(session, job_id=job_id)
        await session.commit()
    assert lease is not None
    await _expire_lease(job_database, job_id)
    message = RecordingMessage()

    await _handlers(job_database, RecordingWorker()).handle_query(
        _query_envelope(job_id, message_id), cast(RabbitMessage, message)
    )

    assert message.acked
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
        events = list((await session.scalars(select(OutboxEvent))).all())
    assert job is not None
    assert job.status == "failed"
    assert job.lease_token is None
    assert len(events) == 1


@pytest.mark.integration
async def test_reconcile_jobs_requeues_expired_lease_for_dispatch(
    job_database: async_sessionmaker,
) -> None:
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    async with job_database() as session:
        lease = await claim_job(session, job_id=job_id)
        await session.commit()
    assert lease is not None
    await _expire_lease(job_database, job_id)

    recovered = await reconcile_jobs(job_database)

    assert recovered.requeued == 1
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
        retry_event = await session.get(OutboxEvent, uuid5(job_id, "retry:1"))
    assert job is not None
    assert job.status == "queued"
    assert retry_event is not None
    assert retry_event.dispatched_at is None


def test_durable_consumer_requires_a_session_factory() -> None:
    with pytest.raises(RuntimeError, match="session factory"):
        RabbitMQConsumerHandlers(
            context={},
            query_worker=RecordingWorker(),
            ingestion_worker=RecordingWorker(),
            durable=True,
        )
