from __future__ import annotations

from typing import Any, cast
from uuid import uuid4

import pytest
from faststream import AckPolicy
from faststream.rabbit import RabbitMessage, RabbitQueue
from sqlalchemy.ext.asyncio import async_sessionmaker


class Message:
    def __init__(self) -> None:
        self.acked = False
        self.rejected: bool | None = None

    async def ack(self) -> None:
        self.acked = True

    async def reject(self, *, requeue: bool = False) -> None:
        self.rejected = requeue


_session_factory = async_sessionmaker()


def _prepare_durable_handlers(monkeypatch, handlers) -> None:
    from app.infrastructure.messaging import rabbitmq_consumer as module

    async def claim_job(*args, **kwargs):
        return object()

    async def finish(*args, **kwargs):
        return True

    monkeypatch.setattr(module, "claim_job", claim_job)
    monkeypatch.setattr(handlers, "_finish_durable", finish)


@pytest.mark.asyncio
async def test_consumer_binds_worker_entry_points_from_durable_runtime(
    monkeypatch,
) -> None:
    import sys

    import app.worker  # noqa: F401 - load module for patching
    from app.infrastructure.messaging import rabbitmq_consumer as consumer_module

    worker_module = sys.modules["app.worker"]
    calls: list[tuple[str, str]] = []

    async def query_worker(ctx, identity, trace_context=None, *, lease=None) -> None:
        calls.append(("query", identity))

    async def ingestion_worker(
        ctx, identity, trace_context=None, *, lease=None
    ) -> None:
        calls.append(("ingestion", identity))

    monkeypatch.setattr(worker_module, "run_message_pipeline", query_worker)
    monkeypatch.setattr(worker_module, "run_document_ingestion", ingestion_worker)
    monkeypatch.setattr(consumer_module, "claim_job", _claim_job)
    handlers = consumer_module.RabbitMQConsumerHandlers.from_worker_context(
        {"runtime": type("Runtime", (), {"session_factory": _session_factory})()}
    )
    _prepare_durable_handlers(monkeypatch, handlers)

    await handlers.handle_query(
        {"message_id": "query-id", "job_id": str(uuid4()), "job_type": "query"},
        cast(RabbitMessage, Message()),
    )
    await handlers.handle_ingestion(
        {
            "document_id": "document-id",
            "job_id": str(uuid4()),
            "job_type": "ingestion",
        },
        cast(RabbitMessage, Message()),
    )

    assert calls == [("query", "query-id"), ("ingestion", "document-id")]


async def _claim_job(*args, **kwargs):
    return object()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "identity"),
    [("query", "query-id"), ("ingestion", "document-id")],
)
async def test_consumer_runs_matching_worker_before_ack(
    kind: str, identity: str, monkeypatch
) -> None:
    from app.infrastructure.messaging.rabbitmq_consumer import RabbitMQConsumerHandlers

    calls: list[tuple[str, Any]] = []

    async def query_worker(ctx, job_id, trace_context=None, *, lease=None) -> None:
        calls.append(("query", (ctx, job_id, trace_context)))

    async def ingestion_worker(ctx, job_id, trace_context=None, *, lease=None) -> None:
        calls.append(("ingestion", (ctx, job_id, trace_context)))

    handlers = RabbitMQConsumerHandlers(
        context={"runtime": "test"},
        session_factory=_session_factory,
        query_worker=query_worker,
        ingestion_worker=ingestion_worker,
    )
    _prepare_durable_handlers(monkeypatch, handlers)
    message = Message()
    job_type = "query" if kind == "query" else "ingestion"
    identity_key = "message_id" if kind == "query" else "document_id"
    payload = {
        identity_key: identity,
        "job_id": str(uuid4()),
        "job_type": job_type,
    }

    await getattr(handlers, f"handle_{kind}")(payload, cast(RabbitMessage, message))

    assert calls == [(kind, ({"runtime": "test"}, identity, None))]
    assert message.acked is True
    assert message.rejected is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "identity_key", "identity"),
    [
        ("query", "message_id", "query-id"),
        ("ingestion", "document_id", "document-id"),
    ],
)
async def test_consumer_preserves_trace_context_from_envelope(
    kind: str, identity_key: str, identity: str, monkeypatch
) -> None:
    from app.infrastructure.messaging.rabbitmq_consumer import RabbitMQConsumerHandlers

    calls: list[tuple[Any, ...]] = []
    trace_context = {
        "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        "x-request-id": "request-123",
    }

    async def query_worker(
        ctx, job_id, received_trace_context=None, *, lease=None
    ) -> None:
        calls.append((ctx, job_id, received_trace_context))

    async def ingestion_worker(
        ctx, job_id, received_trace_context=None, *, lease=None
    ) -> None:
        calls.append((ctx, job_id, received_trace_context))

    handlers = RabbitMQConsumerHandlers(
        context={"runtime": "test"},
        session_factory=_session_factory,
        query_worker=query_worker,
        ingestion_worker=ingestion_worker,
    )
    _prepare_durable_handlers(monkeypatch, handlers)
    message = Message()

    await getattr(handlers, f"handle_{kind}")(
        {
            identity_key: identity,
            "job_id": str(uuid4()),
            "job_type": kind,
            "trace_context": trace_context,
        },
        cast(RabbitMessage, message),
    )

    assert calls == [({"runtime": "test"}, identity, trace_context)]
    assert message.acked is True
    assert message.rejected is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trace_context",
    [{"traceparent": 42}, "not-a-mapping", {1: "not-a-string-key"}],
)
async def test_consumer_rejects_malformed_trace_context_without_running_worker(
    trace_context: Any, monkeypatch
) -> None:
    from app.infrastructure.messaging.rabbitmq_consumer import RabbitMQConsumerHandlers

    async def worker(*args, **kwargs) -> None:
        pytest.fail("worker must not run for malformed trace context")

    handlers = RabbitMQConsumerHandlers(
        context={},
        session_factory=_session_factory,
        query_worker=worker,
        ingestion_worker=worker,
    )
    _prepare_durable_handlers(monkeypatch, handlers)
    message = Message()

    with pytest.raises(ValueError, match="trace_context"):
        await handlers.handle_query(
            {
                "message_id": "query-id",
                "job_id": str(uuid4()),
                "job_type": "query",
                "trace_context": trace_context,
            },
            cast(RabbitMessage, message),
        )

    assert message.acked is False
    assert message.rejected is False


@pytest.mark.asyncio
async def test_consumer_acknowledges_recorded_failure_without_requeue(
    monkeypatch,
) -> None:
    from app.infrastructure.messaging.rabbitmq_consumer import RabbitMQConsumerHandlers

    async def fail(*args, **kwargs) -> None:
        raise RuntimeError("pipeline failed")

    handlers = RabbitMQConsumerHandlers(
        context={},
        session_factory=_session_factory,
        query_worker=fail,
        ingestion_worker=fail,
    )
    _prepare_durable_handlers(monkeypatch, handlers)
    message = Message()

    await handlers.handle_query(
        {
            "message_id": "query-id",
            "job_id": str(uuid4()),
            "job_type": "query",
        },
        cast(RabbitMessage, message),
    )

    assert message.acked is True
    assert message.rejected is None


@pytest.mark.asyncio
async def test_consumer_rejects_malformed_payload_without_running_worker(
    monkeypatch,
) -> None:
    from app.infrastructure.messaging.rabbitmq_consumer import RabbitMQConsumerHandlers

    async def worker(*args, **kwargs) -> None:
        pytest.fail("worker must not run for malformed payload")

    handlers = RabbitMQConsumerHandlers(
        context={},
        session_factory=_session_factory,
        query_worker=worker,
        ingestion_worker=worker,
    )
    _prepare_durable_handlers(monkeypatch, handlers)
    message = Message()

    with pytest.raises(ValueError, match="message_id"):
        await handlers.handle_query({}, cast(RabbitMessage, message))

    assert message.acked is False
    assert message.rejected is False


def test_consumer_factory_binds_distinct_durable_queues_with_manual_ack(
    monkeypatch,
) -> None:
    from app.infrastructure.messaging import rabbitmq_consumer as consumer_module

    registrations: list[tuple[RabbitQueue, AckPolicy, object]] = []

    class Broker:
        def __init__(self, url: str) -> None:
            assert url == "amqp://broker"

        def subscriber(self, queue, *, exchange, ack_policy, channel):
            def register(handler):
                registrations.append((queue, ack_policy, handler))

            return register

    async def worker(*args) -> None:
        pass

    monkeypatch.setattr(consumer_module, "RabbitBroker", Broker)
    handlers = consumer_module.RabbitMQConsumerHandlers(
        context={},
        session_factory=_session_factory,
        query_worker=worker,
        ingestion_worker=worker,
    )

    consumer_module.create_rabbitmq_consumers(
        consumer_module.RabbitMQConsumerSettings(
            url="amqp://broker",
            exchange="jobs",
            dead_letter_exchange="jobs.dead",
        ),
        handlers,
    )

    assert len(registrations) == 2
    assert [entry[0].name for entry in registrations] == ["queries", "ingestion"]
    assert [entry[0].routing_key for entry in registrations] == [
        "query.submitted",
        "document.ingestion_requested",
    ]
    assert all(entry[0].durable for entry in registrations)
    assert [entry[0].arguments for entry in registrations] == [
        {
            "x-queue-type": "classic",
            "x-dead-letter-exchange": "jobs.dead",
            "x-dead-letter-routing-key": "query.failed",
        },
        {
            "x-queue-type": "classic",
            "x-dead-letter-exchange": "jobs.dead",
            "x-dead-letter-routing-key": "ingestion.failed",
        },
    ]
    assert all(entry[1] is consumer_module.AckPolicy.MANUAL for entry in registrations)


def test_consumer_defaults_and_contracts_align_with_job_delivery_spec() -> None:
    from uuid import uuid4

    from app.infrastructure.messaging.contracts import (
        JOB_DELIVERY_CONTRACTS,
        build_job_delivery_envelope,
        parse_job_delivery_payload,
    )
    from app.infrastructure.messaging.rabbitmq_consumer import RabbitMQConsumerSettings

    settings = RabbitMQConsumerSettings(
        url="amqp://broker",
        exchange="jobs",
        dead_letter_exchange="jobs.dead",
    )
    assert settings.query_routing_key == JOB_DELIVERY_CONTRACTS["query"].event_type
    assert (
        settings.ingestion_routing_key == JOB_DELIVERY_CONTRACTS["ingestion"].event_type
    )

    job_id = uuid4()
    event_type, envelope = build_job_delivery_envelope(
        job_id=job_id,
        job_type="ingestion",
        payload={"document_id": "doc-1", "trace_context": {"traceparent": "00-1"}},
    )
    assert event_type == "document.ingestion_requested"
    assert parse_job_delivery_payload("ingestion", envelope) == (
        "document.ingestion_requested",
        "doc-1",
        {"traceparent": "00-1"},
    )

    with pytest.raises(ValueError, match="unsupported job_type"):
        build_job_delivery_envelope(job_id=job_id, job_type="unknown", payload={})
