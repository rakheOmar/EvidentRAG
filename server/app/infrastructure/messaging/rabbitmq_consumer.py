from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from faststream import AckPolicy
from faststream.rabbit import RabbitBroker, RabbitExchange, RabbitMessage, RabbitQueue

Worker = Callable[..., Awaitable[None]]


@dataclass(frozen=True)
class RabbitMQConsumerSettings:
    url: str
    exchange: str
    dead_letter_exchange: str
    query_queue: str = "queries"
    ingestion_queue: str = "ingestion"
    query_routing_key: str = "query.submitted"
    ingestion_routing_key: str = "document.ingestion_requested"
    query_dead_letter_routing_key: str = "query.failed"
    ingestion_dead_letter_routing_key: str = "ingestion.failed"


class RabbitMQConsumerHandlers:
    """Dispatch broker payloads to the existing worker entry points.

    A successful worker return is acknowledged. Any invalid or failed delivery
    is rejected without requeue to prevent an immediate hot loop. Queues must
    have the configured dead-letter exchange and failed-queue bindings
    provisioned operationally; this module does not define retry policy.
    """

    def __init__(
        self,
        *,
        context: dict[str, Any],
        query_worker: Worker,
        ingestion_worker: Worker,
    ) -> None:
        self._context = context
        self._query_worker = query_worker
        self._ingestion_worker = ingestion_worker

    @classmethod
    def from_worker_context(cls, context: dict[str, Any]) -> RabbitMQConsumerHandlers:
        """Bind the established ARQ worker entry points without changing ARQ."""
        from app.worker import run_document_ingestion, run_message_pipeline

        return cls(
            context=context,
            query_worker=run_message_pipeline,
            ingestion_worker=run_document_ingestion,
        )

    async def handle_query(
        self, payload: Mapping[str, Any], message: RabbitMessage
    ) -> None:
        await self._handle(payload, "message_id", self._query_worker, message)

    async def handle_ingestion(
        self, payload: Mapping[str, Any], message: RabbitMessage
    ) -> None:
        await self._handle(payload, "document_id", self._ingestion_worker, message)

    async def _handle(
        self,
        payload: Mapping[str, Any],
        identity_key: str,
        worker: Worker,
        message: RabbitMessage,
    ) -> None:
        try:
            identity = payload.get(identity_key)
            if not isinstance(identity, str) or not identity:
                raise ValueError(f"RabbitMQ payload requires {identity_key}")
            trace_context = _trace_context_from_payload(payload)
            await worker(self._context, identity, trace_context)
        except Exception:
            await message.reject(requeue=False)
            raise
        await message.ack()


def _trace_context_from_payload(
    payload: Mapping[str, Any],
) -> dict[str, str] | None:
    trace_context = payload.get("trace_context")
    if trace_context is None:
        return None
    if not isinstance(trace_context, Mapping) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in trace_context.items()
    ):
        raise ValueError("RabbitMQ payload trace_context must map strings to strings")
    return dict(trace_context)


def create_rabbitmq_consumers(
    settings: RabbitMQConsumerSettings,
    handlers: RabbitMQConsumerHandlers,
) -> RabbitBroker:
    """Create, but do not start, isolated query and ingestion subscribers.

    Failed deliveries are rejected without requeue. Provision the configured
    dead-letter exchange and its failed-queue bindings before starting these
    consumers.
    """
    broker = RabbitBroker(settings.url)
    exchange = RabbitExchange(settings.exchange, durable=True)
    query_queue = RabbitQueue(
        settings.query_queue,
        durable=True,
        arguments={
            "x-dead-letter-exchange": settings.dead_letter_exchange,
            "x-dead-letter-routing-key": settings.query_dead_letter_routing_key,
        },
        routing_key=settings.query_routing_key,
    )
    ingestion_queue = RabbitQueue(
        settings.ingestion_queue,
        durable=True,
        arguments={
            "x-dead-letter-exchange": settings.dead_letter_exchange,
            "x-dead-letter-routing-key": settings.ingestion_dead_letter_routing_key,
        },
        routing_key=settings.ingestion_routing_key,
    )

    broker.subscriber(query_queue, exchange=exchange, ack_policy=AckPolicy.MANUAL)(
        handlers.handle_query
    )
    broker.subscriber(ingestion_queue, exchange=exchange, ack_policy=AckPolicy.MANUAL)(
        handlers.handle_ingestion
    )
    return broker
