from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4, uuid5

import aio_pika
import httpx
import pytest
from aio_pika import ExchangeType
from faststream.rabbit import RabbitMessage
from redis.asyncio import Redis
from sqlalchemy import Table, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from starlette.requests import Request

from app.api.dependencies import get_owner_id
from app.api.routes.threads import get_message_events
from app.core.config import get_settings
from app.infrastructure.db.job_lifecycle import (
    JobLease,
    StaleJobAttemptError,
    cancel_job,
    claim_job,
    complete_job,
    create_job,
)
from app.infrastructure.db.models import (
    Answer,
    JobRecord,
    Message,
    OutboxEvent,
    Segment,
    Thread,
)
from app.infrastructure.messaging.contracts import build_job_delivery_envelope
from app.infrastructure.messaging.message_events import message_events_channel
from app.infrastructure.messaging.outbox_dispatcher import (
    OutboxDispatcher,
    reconcile_jobs,
)
from app.infrastructure.messaging.rabbitmq_consumer import (
    RabbitMQConsumerHandlers,
    RabbitMQConsumerSettings,
    create_rabbitmq_consumers,
)
from app.infrastructure.messaging.rabbitmq_publisher import RabbitMQPublisher
from app.main import create_app
from app.worker import run_document_ingestion, run_message_pipeline
from tests.support.crash_consumer_process import crash_consumer_process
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
            cast(Table, Answer.__table__),
            cast(Table, Segment.__table__),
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
    context: dict[str, Any] | None = None,
) -> RabbitMQConsumerHandlers:
    return RabbitMQConsumerHandlers(
        context=context or {},
        session_factory=session_factory,
        durable=durable,
        query_worker=worker,
        ingestion_worker=worker,
    )


class _RecordingRedis:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []

    async def publish(self, channel: str, message: str) -> None:
        self.published.append((channel, message))


async def _create_assistant_message(
    session_factory: async_sessionmaker, *, status: str = "pending"
) -> UUID:
    async with session_factory() as session:
        thread = Thread(owner_id="owner", title="thread", summary="")
        session.add(thread)
        await session.flush()
        assistant = Message(
            thread_id=thread.id,
            position=0,
            role="assistant",
            content_text="",
            status=status,
        )
        session.add(assistant)
        await session.flush()
        message_id = assistant.id
        await session.commit()
    return message_id


def _done_events(redis: _RecordingRedis, message_id: UUID) -> list[dict[str, Any]]:
    return [
        json.loads(raw)
        for channel, raw in redis.published
        if channel == f"message:{message_id}:events"
    ]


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
async def test_live_rabbitmq_redelivery_recovers_killed_query_lease(
    job_database: async_sessionmaker, rabbitmq_test_url: str
) -> None:
    """A killed consumer redelivers for recovery by a controlled worker."""
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    engine = cast(AsyncEngine, job_database.kw["bind"])
    database_url = engine.url.render_as_string(hide_password=False)
    async with job_database() as session:
        schema = cast(str, await session.scalar(select(func.current_schema())))

    exchange = f"durable-query-crash-{uuid4().hex}"
    settings = RabbitMQConsumerSettings(
        url=rabbitmq_test_url,
        exchange=exchange,
        dead_letter_exchange=f"{exchange}.dead",
        query_queue=f"{exchange}.queries",
        ingestion_queue=f"{exchange}.ingestion",
    )
    process_context = multiprocessing.get_context("spawn")
    process_started = process_context.Event()
    consumer_ready = process_context.Event()
    worker_started = process_context.Event()
    process = process_context.Process(
        target=crash_consumer_process,
        args=(
            database_url,
            schema,
            settings,
            process_started,
            consumer_ready,
            worker_started,
        ),
    )
    publisher = RabbitMQPublisher(exchange=exchange, url=rabbitmq_test_url)
    redelivery_connection: aio_pika.abc.AbstractRobustConnection | None = None
    recovery_consumer = None
    raw_message: aio_pika.abc.AbstractIncomingMessage | None = None
    try:
        await publisher.start()
        process.start()
        assert await asyncio.to_thread(process_started.wait, 60), (
            "subprocess did not enter its target within 60 seconds "
            f"(exit code: {process.exitcode})"
        )
        assert await asyncio.to_thread(consumer_ready.wait, 15), (
            "subprocess consumer did not finish starting"
        )
        await publisher.publish(
            event_type=settings.query_routing_key,
            message_id=str(uuid4()),
            payload=_query_envelope(job_id, message_id),
        )
        assert await asyncio.to_thread(worker_started.wait, 15), (
            "subprocess worker did not start processing the broker delivery"
        )
        async with job_database() as session:
            interrupted_job = await session.get(JobRecord, job_id)
            assert interrupted_job is not None
            assert interrupted_job.status == "running"
            assert interrupted_job.lease_token is not None
            assert interrupted_job.lease_until is not None
            interrupted_lease = JobLease(
                job_id=job_id,
                token=interrupted_job.lease_token,
                attempt=interrupted_job.attempts,
                lease_until=interrupted_job.lease_until,
                lease_seconds=60,
                max_attempts=interrupted_job.max_attempts,
            )
        process.terminate()
        await asyncio.to_thread(process.join, 10)
        assert not process.is_alive()

        redelivery_connection = await aio_pika.connect_robust(rabbitmq_test_url)
        channel = await redelivery_connection.channel()
        queue = await channel.declare_queue(
            settings.query_queue,
            durable=True,
            arguments={
                "x-dead-letter-exchange": settings.dead_letter_exchange,
                "x-dead-letter-routing-key": settings.query_dead_letter_routing_key,
            },
        )
        async with queue.iterator() as iterator:
            raw_message = await asyncio.wait_for(iterator.__anext__(), timeout=15)
        assert raw_message.redelivered
        assert json.loads(raw_message.body)["job_id"] == str(job_id)
        await raw_message.nack(requeue=True)
        raw_message = None

        # Expire only this disposable-schema lease, preserving the recovery path
        # while avoiding a real lease-duration wait in this integration test.
        await _expire_lease(job_database, job_id)
        recovered_attempt = asyncio.Event()

        async def complete_recovered_attempt(lease: JobLease | None) -> None:
            assert lease is not None
            recovered_attempt.set()

        recovery_worker = RecordingWorker(on_call=complete_recovered_attempt)
        recovery_consumer = create_rabbitmq_consumers(
            settings, _handlers(job_database, recovery_worker)
        )
        await recovery_consumer.start()

        recovered_state: tuple[str, str | None] | None = None
        for _ in range(200):
            async with job_database() as session:
                job = await session.get(JobRecord, job_id)
                recovered_state = (
                    (job.status, job.lease_token) if job is not None else None
                )
            if recovered_state == ("queued", None):
                break
            await asyncio.sleep(0.05)
        assert recovered_state == ("queued", None)
        assert recovery_worker.calls == []
        async with job_database() as session:
            retry_event = await session.get(OutboxEvent, uuid5(job_id, "retry:1"))
            assert not await complete_job(session, lease=interrupted_lease)
        assert retry_event is not None

        # The initial delivery was published directly to create the crash
        # window. Mark its outbox row sent, then dispatch only the generated
        # retry event through the real outbox publisher and broker.
        async with job_database() as session:
            await session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == job_id)
                .values(dispatched_at=func.now())
            )
            await session.execute(
                update(JobRecord)
                .where(JobRecord.id == job_id)
                .values(available_at=func.now())
            )
            await session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == retry_event.id)
                .values(available_at=func.now())
            )
            await session.commit()
        dispatcher = OutboxDispatcher(
            session_factory=job_database,
            publisher=publisher,
            batch_size=1,
        )
        assert await dispatcher.dispatch_once() == 1
        await asyncio.wait_for(recovered_attempt.wait(), timeout=10)

        completed_state: tuple[str, int] | None = None
        for _ in range(200):
            async with job_database() as session:
                job = await session.get(JobRecord, job_id)
                completed_state = (
                    (job.status, job.attempts) if job is not None else None
                )
            if completed_state == ("completed", 2):
                break
            await asyncio.sleep(0.05)
        assert completed_state == ("completed", 2)
        assert len(recovery_worker.calls) == 1
    finally:
        if process.pid is not None:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
            if process.is_alive():
                process.kill()
                await asyncio.to_thread(process.join, 10)
        try:
            if raw_message is not None and not raw_message.processed:
                await raw_message.nack(requeue=True)
        finally:
            try:
                if recovery_consumer is not None:
                    await recovery_consumer.stop()
            finally:
                try:
                    await publisher.close()
                finally:
                    try:
                        connection = await aio_pika.connect_robust(rabbitmq_test_url)
                        try:
                            channel = await connection.channel()
                            for queue_name, routing_key in (
                                (
                                    settings.query_queue,
                                    settings.query_dead_letter_routing_key,
                                ),
                                (
                                    settings.ingestion_queue,
                                    settings.ingestion_dead_letter_routing_key,
                                ),
                            ):
                                queue = await channel.declare_queue(
                                    queue_name,
                                    durable=True,
                                    arguments={
                                        "x-dead-letter-exchange": settings.dead_letter_exchange,
                                        "x-dead-letter-routing-key": routing_key,
                                    },
                                )
                                await queue.delete()
                            for exchange_name in (
                                settings.exchange,
                                settings.dead_letter_exchange,
                            ):
                                exchange_resource = await channel.declare_exchange(
                                    exchange_name, ExchangeType.DIRECT, durable=True
                                )
                                await exchange_resource.delete()
                        finally:
                            await connection.close()
                    finally:
                        if redelivery_connection is not None:
                            await redelivery_connection.close()


@pytest.mark.integration
async def test_live_rabbitmq_worker_terminalizes_durable_query_failure(
    job_database: async_sessionmaker, rabbitmq_test_url: str
) -> None:
    """Exercise real RabbitMQ delivery through durable query terminalization."""
    # A missing user-turn link is an intentionally invalid query that makes the
    # real pipeline fail before it contacts retrieval or model providers.
    message_id = await _create_assistant_message(job_database, status="pending")
    job_id = await _create_query_job(job_database, message_id)
    redis = Redis.from_url(os.environ["REDIS_URL"])
    runtime = SimpleNamespace(
        session_factory=job_database,
        redis=redis,
        embedding_client=None,
        qdrant_store=None,
        rerank_client=None,
        llm_client=None,
    )
    exchange = f"durable-query-worker-{uuid4().hex}"
    settings = RabbitMQConsumerSettings(
        url=rabbitmq_test_url,
        exchange=exchange,
        dead_letter_exchange=f"{exchange}.dead",
        query_queue=f"{exchange}.queries",
        ingestion_queue=f"{exchange}.ingestion",
    )
    consumer = create_rabbitmq_consumers(
        settings,
        RabbitMQConsumerHandlers(
            context={"runtime": runtime},
            session_factory=job_database,
            durable=True,
            query_worker=run_message_pipeline,
            ingestion_worker=run_document_ingestion,
        ),
    )
    publisher = RabbitMQPublisher(exchange=exchange, url=rabbitmq_test_url)
    connection: aio_pika.abc.AbstractRobustConnection | None = None
    try:
        await consumer.start()
        await publisher.start()
        await publisher.publish(
            event_type=settings.query_routing_key,
            message_id=str(uuid4()),
            payload=_query_envelope(job_id, message_id),
        )

        async def terminal_state() -> tuple[str, str]:
            async with job_database() as session:
                job = await session.get(JobRecord, job_id)
                message = await session.get(Message, message_id)
                assert job is not None and message is not None
                return job.status, message.status

        state = await terminal_state()
        for _ in range(100):
            state = await terminal_state()
            if state == ("failed", "failed"):
                break
            await asyncio.sleep(0.05)
        assert state == ("failed", "failed")
    finally:
        try:
            await publisher.close()
        finally:
            try:
                await consumer.stop()
            finally:
                try:
                    connection = await aio_pika.connect_robust(rabbitmq_test_url)
                    channel = await connection.channel()
                    for queue_name in (settings.query_queue, settings.ingestion_queue):
                        queue = await channel.declare_queue(
                            queue_name,
                            durable=True,
                            arguments={
                                "x-dead-letter-exchange": settings.dead_letter_exchange,
                                "x-dead-letter-routing-key": (
                                    settings.query_dead_letter_routing_key
                                    if queue_name == settings.query_queue
                                    else settings.ingestion_dead_letter_routing_key
                                ),
                            },
                        )
                        await queue.delete()
                    for exchange_name in (
                        settings.exchange,
                        settings.dead_letter_exchange,
                    ):
                        exchange_resource = await channel.declare_exchange(
                            exchange_name, ExchangeType.DIRECT, durable=True
                        )
                        await exchange_resource.delete()
                finally:
                    if connection is not None:
                        await connection.close()
                    await redis.aclose()


@pytest.mark.integration
async def test_live_api_query_completes_through_durable_pipeline(
    job_database: async_sessionmaker,
    rabbitmq_test_url: str,
) -> None:
    """Submit through the API and complete a query through live durable delivery."""

    class ControlledLLM:
        def __init__(self) -> None:
            self.generation_started = asyncio.Event()
            self.release_generation = asyncio.Event()

        async def generate(self, _messages: list[dict[str, str]]) -> str:
            return "A durable query"

        async def generate_stream(
            self, _messages: list[dict[str, str]]
        ) -> AsyncIterator[str]:
            self.generation_started.set()
            await self.release_generation.wait()
            yield '[{"text":"Answer from the controlled provider.","evidence_ids":[]}]'

    class ConversationRouter:
        async def classify(self, _query: str) -> SimpleNamespace:
            return SimpleNamespace(route="conversation", sub_queries=[])

    exchange = f"durable-query-api-{uuid4().hex}"
    consumer_settings = RabbitMQConsumerSettings(
        url=rabbitmq_test_url,
        exchange=exchange,
        dead_letter_exchange=f"{exchange}.dead",
        query_queue=f"{exchange}.queries",
        ingestion_queue=f"{exchange}.ingestion",
    )
    base_settings = get_settings()
    settings = replace(
        base_settings,
        messaging=replace(
            base_settings.messaging,
            rabbitmq_url=rabbitmq_test_url,
            exchange=exchange,
            dead_letter_exchange=consumer_settings.dead_letter_exchange,
        ),
    )
    redis = Redis.from_url(settings.redis.url)
    llm_client = ControlledLLM()
    runtime = SimpleNamespace(
        session_factory=job_database,
        redis=redis,
        embedding_client=None,
        qdrant_store=None,
        rerank_client=None,
        llm_client=llm_client,
    )
    app = create_app(settings)
    app.state.session_factory = job_database
    app.state.redis = redis
    app.state.llm_client = llm_client
    app.state.outbox_dispatch = SimpleNamespace(available=True, wake=lambda: None)
    owner_id = str(uuid4())
    app.dependency_overrides[get_owner_id] = lambda: owner_id

    consumer = create_rabbitmq_consumers(
        consumer_settings,
        RabbitMQConsumerHandlers(
            context={"runtime": runtime, "arag_router": ConversationRouter()},
            session_factory=job_database,
            durable=True,
            query_worker=run_message_pipeline,
            ingestion_worker=run_document_ingestion,
        ),
    )
    publisher = RabbitMQPublisher(exchange=exchange, url=rabbitmq_test_url)
    dispatcher = OutboxDispatcher(
        session_factory=job_database,
        publisher=publisher,
        batch_size=1,
    )
    connection: aio_pika.abc.AbstractRobustConnection | None = None
    stream_iterator: AsyncIterator[Any] | None = None
    first_stream_event_task: asyncio.Task[Any] | None = None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/v1/threads", json={"content": "How does durable delivery work?"}
            )
        assert response.status_code == 201, response.text
        turn = response.json()
        thread_id = UUID(turn["thread"]["id"])
        user_message_id = UUID(turn["user_message"]["id"])
        message_id = UUID(turn["assistant_message"]["id"])

        # Accepted work remains durably represented while traffic is held.
        async with job_database() as session:
            job = await session.scalar(
                select(JobRecord).where(
                    JobRecord.job_type == "query",
                    JobRecord.payload["message_id"].astext == str(message_id),
                )
            )
            event = (
                await session.scalar(
                    select(OutboxEvent).where(OutboxEvent.aggregate_id == job.id)
                )
                if job is not None
                else None
            )
            assert job is not None and job.status == "queued"
            assert event is not None and event.dispatched_at is None
        # Resume the durable producer/consumer path after accounting for work.
        await consumer.start()
        await publisher.start()

        path = f"/api/v1/threads/{thread_id}/messages/{message_id}/events"
        request = Request(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": [],
                "client": ("127.0.0.1", 0),
                "server": ("testserver", 80),
                "app": app,
            }
        )
        streaming_response = await get_message_events(
            thread_id,
            message_id,
            request,
            job_database,
            redis,
            owner_id=owner_id,
        )
        stream = streaming_response.body_iterator.__aiter__()
        stream_iterator = stream

        async def next_stream_event() -> Any:
            return await anext(stream)

        first_stream_event_task = asyncio.create_task(next_stream_event())
        channel = message_events_channel(message_id)
        for _ in range(100):
            subscribers = await redis.pubsub_numsub(channel)
            if subscribers and subscribers[0][1] == 1:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("SSE generator did not subscribe to the message channel")

        assert await dispatcher.dispatch_once() == 1

        await asyncio.wait_for(llm_client.generation_started.wait(), timeout=10)
        assert first_stream_event_task is not None

        def as_text(chunk: Any) -> str:
            if isinstance(chunk, str):
                return chunk
            if isinstance(chunk, memoryview):
                chunk = chunk.tobytes()
            return chunk.decode()

        first_event = await asyncio.wait_for(first_stream_event_task, timeout=10)
        live_events = [as_text(first_event)]
        first_stream_event_task = None
        while not any("event: content_parts" in event for event in live_events):
            event = await asyncio.wait_for(anext(stream), timeout=10)
            text = as_text(event)
            assert "event: done" not in text
            live_events.append(text)
        assert any("event: content_parts" in event for event in live_events)

        llm_client.release_generation.set()
        terminal_events: list[str] = []
        while not any("event: done" in event for event in terminal_events):
            event = await asyncio.wait_for(anext(stream), timeout=10)
            terminal_events.append(as_text(event))
        assert "Answer from the controlled provider." in "".join(terminal_events)
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), timeout=10)

        terminal_state: tuple[str, str] | None = None
        for _ in range(200):
            async with job_database() as session:
                job = await session.scalar(select(JobRecord))
                message = await session.get(Message, message_id)
                terminal_state = (
                    (job.status, message.status)
                    if job is not None and message is not None
                    else None
                )
            if terminal_state == ("completed", "completed"):
                break
            await asyncio.sleep(0.05)
        assert terminal_state == ("completed", "completed")
        async with job_database() as session:
            user_message = await session.get(Message, user_message_id)
            answer = await session.scalar(
                select(Answer).where(Answer.message_id == message_id)
            )
            segment = (
                await session.scalar(
                    select(Segment).where(Segment.answer_id == answer.id)
                )
                if answer is not None
                else None
            )
            job = await session.scalar(select(JobRecord))
            assert user_message is not None
            assert user_message.content_text == "How does durable delivery work?"
            assert answer is not None
            assert answer.full_text == "Answer from the controlled provider."
            assert segment is not None
            assert segment.text == answer.full_text
            assert job is not None and job.attempts == 1

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            events = await client.get(
                f"/api/v1/threads/{thread_id}/messages/{message_id}/events"
            )
        assert events.status_code == 200
        assert "event: done" in events.text
        assert "Answer from the controlled provider." in events.text

        for _ in range(100):
            subscribers = await redis.pubsub_numsub(channel)
            if not subscribers or subscribers[0][1] == 0:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("SSE generator did not unsubscribe after the terminal event")
    finally:
        llm_client.release_generation.set()
        try:
            if first_stream_event_task is not None:
                first_stream_event_task.cancel()
                await asyncio.gather(first_stream_event_task, return_exceptions=True)
        finally:
            try:
                if stream_iterator is not None:
                    close = getattr(stream_iterator, "aclose", None)
                    if close is not None:
                        await close()
            finally:
                try:
                    await publisher.close()
                finally:
                    try:
                        await consumer.stop()
                    finally:
                        try:
                            connection = await aio_pika.connect_robust(
                                rabbitmq_test_url
                            )
                            channel = await connection.channel()
                            for queue_name, routing_key in (
                                (
                                    consumer_settings.query_queue,
                                    consumer_settings.query_dead_letter_routing_key,
                                ),
                                (
                                    consumer_settings.ingestion_queue,
                                    consumer_settings.ingestion_dead_letter_routing_key,
                                ),
                            ):
                                queue = await channel.declare_queue(
                                    queue_name,
                                    durable=True,
                                    arguments={
                                        "x-dead-letter-exchange": consumer_settings.dead_letter_exchange,
                                        "x-dead-letter-routing-key": routing_key,
                                    },
                                )
                                await queue.delete()
                            for exchange_name in (
                                consumer_settings.exchange,
                                consumer_settings.dead_letter_exchange,
                            ):
                                exchange_resource = await channel.declare_exchange(
                                    exchange_name, ExchangeType.DIRECT, durable=True
                                )
                                await exchange_resource.delete()
                        finally:
                            try:
                                if connection is not None:
                                    await connection.close()
                            finally:
                                await redis.aclose()


@pytest.mark.integration
async def test_live_rabbitmq_retries_transient_query_worker_failure(
    job_database: async_sessionmaker, rabbitmq_test_url: str
) -> None:
    """A transient worker failure is retried through the real outbox and broker."""
    message_id = uuid4()
    job_id = await _create_query_job(job_database, message_id)
    first_attempt = asyncio.Event()
    second_attempt = asyncio.Event()

    async def fail_once(_lease: JobLease | None) -> None:
        if len(worker.calls) == 1:
            first_attempt.set()
            raise RuntimeError("temporary worker interruption")
        second_attempt.set()

    worker = RecordingWorker(on_call=fail_once)
    exchange = f"durable-query-retry-{uuid4().hex}"
    settings = RabbitMQConsumerSettings(
        url=rabbitmq_test_url,
        exchange=exchange,
        dead_letter_exchange=f"{exchange}.dead",
        query_queue=f"{exchange}.queries",
        ingestion_queue=f"{exchange}.ingestion",
    )
    consumer = create_rabbitmq_consumers(settings, _handlers(job_database, worker))
    publisher = RabbitMQPublisher(exchange=exchange, url=rabbitmq_test_url)
    dispatcher = OutboxDispatcher(
        session_factory=job_database,
        publisher=publisher,
        batch_size=1,
    )
    connection: aio_pika.abc.AbstractRobustConnection | None = None
    try:
        await consumer.start()
        await publisher.start()
        assert await dispatcher.dispatch_once() == 1
        await asyncio.wait_for(first_attempt.wait(), timeout=10)

        async def queued_after_failure() -> bool:
            async with job_database() as session:
                job = await session.get(JobRecord, job_id)
                return (
                    job is not None
                    and job.status == "queued"
                    and job.attempts == 1
                    and job.last_error == "temporary worker interruption"
                )

        for _ in range(100):
            if await queued_after_failure():
                break
            await asyncio.sleep(0.05)
        assert await queued_after_failure()

        # Preserve the retry path while removing its production backoff delay
        # from this integration test; the disposable schema keeps this isolated.
        async with job_database() as session:
            await session.execute(
                update(JobRecord)
                .where(JobRecord.id == job_id)
                .values(available_at=func.now())
            )
            result = await session.execute(
                update(OutboxEvent)
                .where(
                    OutboxEvent.aggregate_id == job_id,
                    OutboxEvent.dispatched_at.is_(None),
                )
                .values(available_at=func.now())
            )
            await session.commit()
        assert result.rowcount == 1
        assert await dispatcher.dispatch_once() == 1
        await asyncio.wait_for(second_attempt.wait(), timeout=10)

        state: tuple[str, int] | None = None
        for _ in range(100):
            async with job_database() as session:
                job = await session.get(JobRecord, job_id)
                state = (job.status, job.attempts) if job is not None else None
            if state == ("completed", 2):
                break
            await asyncio.sleep(0.05)
        assert state == ("completed", 2)
        assert len(worker.calls) == 2
    finally:
        try:
            await publisher.close()
        finally:
            try:
                await consumer.stop()
            finally:
                try:
                    connection = await aio_pika.connect_robust(rabbitmq_test_url)
                    channel = await connection.channel()
                    for queue_name in (settings.query_queue, settings.ingestion_queue):
                        queue = await channel.declare_queue(
                            queue_name,
                            durable=True,
                            arguments={
                                "x-dead-letter-exchange": settings.dead_letter_exchange,
                                "x-dead-letter-routing-key": (
                                    settings.query_dead_letter_routing_key
                                    if queue_name == settings.query_queue
                                    else settings.ingestion_dead_letter_routing_key
                                ),
                            },
                        )
                        await queue.delete()
                    for exchange_name in (
                        settings.exchange,
                        settings.dead_letter_exchange,
                    ):
                        exchange_resource = await channel.declare_exchange(
                            exchange_name, ExchangeType.DIRECT, durable=True
                        )
                        await exchange_resource.delete()
                finally:
                    if connection is not None:
                        await connection.close()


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
async def test_redelivery_completes_job_after_message_answer_was_committed(
    job_database: async_sessionmaker,
) -> None:
    """A crash after answer commit must not turn a successful message into failure."""

    thread_id = uuid4()
    user_message_id = uuid4()
    message_id = uuid4()
    answer_text = "Committed before the worker exited."
    async with job_database() as session:
        thread = Thread(id=thread_id, owner_id="owner", title="thread", summary="")
        user_message = Message(
            id=user_message_id,
            thread_id=thread_id,
            position=0,
            role="user",
            content_text="What happened?",
            status="completed",
        )
        assistant = Message(
            id=message_id,
            thread_id=thread_id,
            reply_to_message_id=user_message_id,
            position=1,
            role="assistant",
            content_text="",
            status="completed",
            completed_at=datetime.now(UTC),
        )
        session.add_all(
            [
                thread,
                user_message,
                assistant,
                Answer(message_id=message_id, full_text=answer_text),
            ]
        )
        await session.flush()
        job_id = await create_job(
            session,
            job_type="query",
            payload={"message_id": str(message_id)},
            max_attempts=3,
        )
        first_lease = await claim_job(session, job_id=job_id, lease_seconds=1)
        assert first_lease is not None
        await session.commit()
    await _expire_lease(job_database, job_id)

    class RedisStub:
        async def exists(self, _key: str) -> int:
            return 0

        async def publish(self, _channel: str, _event: str) -> None:
            return None

    class UnexpectedGeneration:
        async def generate(self, _messages: list[dict[str, str]]) -> str:
            raise AssertionError("completed message was sent to answer generation")

        async def generate_stream(
            self, _messages: list[dict[str, str]]
        ) -> AsyncIterator[str]:
            raise AssertionError("completed message was sent to answer generation")
            yield ""

    runtime = SimpleNamespace(
        session_factory=job_database,
        redis=RedisStub(),
        embedding_client=None,
        qdrant_store=None,
        rerank_client=None,
        llm_client=UnexpectedGeneration(),
    )
    handlers = _handlers(
        job_database,
        cast(RecordingWorker, run_message_pipeline),
        context={"runtime": runtime},
    )
    expired_delivery = RecordingMessage()
    await handlers.handle_query(
        _query_envelope(job_id, message_id), cast(RabbitMessage, expired_delivery)
    )
    assert expired_delivery.acked
    # The reconciler persists backoff; advance it so the next delivery is claimable.
    async with job_database() as session:
        await session.execute(
            update(JobRecord)
            .where(JobRecord.id == job_id)
            .values(available_at=func.now() - timedelta(seconds=1))
        )
        await session.commit()
    message = RecordingMessage()
    await handlers.handle_query(
        _query_envelope(job_id, message_id), cast(RabbitMessage, message)
    )

    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
        assistant = await session.get(Message, message_id)
        answer = await session.scalar(
            select(Answer).where(Answer.message_id == message_id)
        )
    assert message.acked
    assert job is not None and job.status == "completed" and job.attempts == 2, (
        job.status if job else None,
        job.last_error if job else None,
        assistant.status if assistant else None,
    )
    assert assistant is not None and assistant.status == "completed"
    assert answer is not None and answer.full_text == answer_text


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
async def test_non_retryable_failure_terminates_pending_message_and_publishes_done(
    job_database: async_sessionmaker,
) -> None:
    from app.application.query_pipeline.query_pipeline import (
        CLIENT_ERROR_MESSAGE,
        NonRetryablePipelineError,
    )

    message_id = await _create_assistant_message(job_database)
    job_id = await _create_query_job(job_database, message_id)
    redis = _RecordingRedis()
    delivery = RecordingMessage()

    await _handlers(
        job_database,
        _raising_worker(NonRetryablePipelineError("bad query")),
        context={"runtime": SimpleNamespace(redis=redis)},
    ).handle_query(_query_envelope(job_id, message_id), cast(RabbitMessage, delivery))

    assert delivery.acked
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
        stored = await session.get(Message, message_id)
    assert job is not None
    assert job.status == "failed"
    assert stored is not None
    assert stored.status == "failed"
    assert stored.error_message == CLIENT_ERROR_MESSAGE
    events = _done_events(redis, message_id)
    assert len(events) == 1
    assert events[0]["event"] == "done"
    assert events[0]["data"]["error"] is True
    assert events[0]["data"]["error_message"] == CLIENT_ERROR_MESSAGE


@pytest.mark.integration
async def test_retryable_failure_keeps_running_message_without_terminal_event(
    job_database: async_sessionmaker,
) -> None:
    message_id = await _create_assistant_message(job_database, status="running")
    job_id = await _create_query_job(job_database, message_id)
    redis = _RecordingRedis()
    delivery = RecordingMessage()

    await _handlers(
        job_database,
        _raising_worker(RuntimeError("model unavailable")),
        context={"runtime": SimpleNamespace(redis=redis)},
    ).handle_query(_query_envelope(job_id, message_id), cast(RabbitMessage, delivery))

    assert delivery.acked
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
        stored = await session.get(Message, message_id)
    assert job is not None
    assert job.status == "queued"
    assert stored is not None
    assert stored.status == "running"
    assert _done_events(redis, message_id) == []


@pytest.mark.integration
async def test_exhausted_retryable_failure_terminates_running_message(
    job_database: async_sessionmaker,
) -> None:
    message_id = await _create_assistant_message(job_database, status="running")
    job_id = await _create_query_job(job_database, message_id, max_attempts=1)
    redis = _RecordingRedis()
    delivery = RecordingMessage()

    await _handlers(
        job_database,
        _raising_worker(RuntimeError("model unavailable")),
        context={"runtime": SimpleNamespace(redis=redis)},
    ).handle_query(_query_envelope(job_id, message_id), cast(RabbitMessage, delivery))

    assert delivery.acked
    async with job_database() as session:
        job = await session.get(JobRecord, job_id)
        stored = await session.get(Message, message_id)
    assert job is not None
    assert job.status == "failed"
    assert stored is not None
    assert stored.status == "failed"
    events = _done_events(redis, message_id)
    assert len(events) == 1
    assert events[0]["data"]["error"] is True


@pytest.mark.integration
async def test_terminal_failure_does_not_overwrite_cancelled_message(
    job_database: async_sessionmaker,
) -> None:
    from app.infrastructure.db.job_lifecycle import cancel_job

    message_id = await _create_assistant_message(job_database, status="cancelled")
    job_id = await _create_query_job(job_database, message_id)
    async with job_database() as session:
        assert await cancel_job(session, job_id=job_id)
        await session.commit()
    redis = _RecordingRedis()
    delivery = RecordingMessage()

    await _handlers(
        job_database,
        RecordingWorker(),
        context={"runtime": SimpleNamespace(redis=redis)},
    ).handle_query(_query_envelope(job_id, message_id), cast(RabbitMessage, delivery))

    assert delivery.acked
    async with job_database() as session:
        stored = await session.get(Message, message_id)
    assert stored is not None
    assert stored.status == "cancelled"
    assert _done_events(redis, message_id) == []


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
