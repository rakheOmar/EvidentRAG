from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.infrastructure.db.job_lifecycle import JobLease
from app.infrastructure.messaging.rabbitmq_consumer import (
    RabbitMQConsumerHandlers,
    RabbitMQConsumerSettings,
    create_rabbitmq_consumers,
)


async def _run_crash_consumer(
    database_url: str,
    schema: str,
    settings: RabbitMQConsumerSettings,
    consumer_ready: Any,
    worker_started: Any,
) -> None:
    engine = create_async_engine(
        database_url, connect_args={"server_settings": {"search_path": schema}}
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def blocked_worker(
        _context: dict[str, Any],
        _identity: str,
        _trace_context: dict[str, str] | None,
        *,
        lease: JobLease | None = None,
    ) -> None:
        assert lease is not None
        worker_started.set()
        await asyncio.Future()

    async def unused_ingestion_worker(
        _context: dict[str, Any],
        _identity: str,
        _trace_context: dict[str, str] | None,
        *,
        lease: JobLease | None = None,
    ) -> None:
        raise AssertionError(f"unexpected ingestion delivery: {lease}")

    handlers = RabbitMQConsumerHandlers(
        context={},
        session_factory=session_factory,
        durable=True,
        query_worker=blocked_worker,
        ingestion_worker=unused_ingestion_worker,
    )
    consumer = create_rabbitmq_consumers(settings, handlers)
    try:
        await consumer.start()
        consumer_ready.set()
        await asyncio.Event().wait()
    finally:
        await consumer.stop()
        await engine.dispose()


def crash_consumer_process(
    database_url: str,
    schema: str,
    settings: RabbitMQConsumerSettings,
    process_started: Any,
    consumer_ready: Any,
    worker_started: Any,
) -> None:
    process_started.set()
    asyncio.run(
        _run_crash_consumer(
            database_url, schema, settings, consumer_ready, worker_started
        )
    )
