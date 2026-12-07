from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid5

from faststream import AckPolicy
from faststream.rabbit import RabbitBroker, RabbitExchange, RabbitMessage, RabbitQueue
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.query_pipeline.query_pipeline import NonRetryablePipelineError
from app.infrastructure.db.job_lifecycle import (
    JobLease,
    StaleJobAttemptError,
    claim_job,
    complete_job,
    fail_job,
    reconcile_job,
)
from app.infrastructure.db.job_payloads import job_id_from_payload
from app.infrastructure.db.models import JobRecord
from app.infrastructure.db.outbox import enqueue_outbox_event_once
from app.infrastructure.messaging.contracts import (
    JOB_DELIVERY_CONTRACTS,
    parse_job_delivery_payload,
)
from app.infrastructure.messaging.outbox_dispatcher import terminate_failed_job_message

Worker = Callable[..., Awaitable[None]]


@dataclass(frozen=True)
class RabbitMQConsumerSettings:
    url: str
    exchange: str
    dead_letter_exchange: str
    query_queue: str = "queries"
    ingestion_queue: str = "ingestion"
    query_routing_key: str = JOB_DELIVERY_CONTRACTS["query"].event_type
    ingestion_routing_key: str = JOB_DELIVERY_CONTRACTS["ingestion"].event_type
    query_dead_letter_routing_key: str = "query.failed"
    ingestion_dead_letter_routing_key: str = "ingestion.failed"


class RabbitMQConsumerHandlers:
    """Dispatch broker payloads to the durable job lifecycle or ARQ workers.

    In durable mode a delivery claims its job before the worker runs, and the
    job reaches a durable terminal or retry state before the message is
    acknowledged. A delivery that finds another attempt holding an unexpired
    lease is deferred through a new outbox delivery instead of being dropped.
    In legacy mode the worker runs directly and failures are rejected without
    requeue. Queues must have the configured dead-letter exchange and
    failed-queue bindings provisioned operationally.
    """

    def __init__(
        self,
        *,
        context: Mapping[str, Any],
        query_worker: Worker,
        ingestion_worker: Worker,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        durable: bool = False,
        lease_seconds: int = 60,
    ) -> None:
        if durable and session_factory is None:
            raise RuntimeError("durable dispatch requires a session factory")
        self._context = context
        self._query_worker = query_worker
        self._ingestion_worker = ingestion_worker
        self._lease_seconds = lease_seconds
        self._session_factory = session_factory
        self._durable = durable

    @classmethod
    def from_worker_context(
        cls, context: Mapping[str, Any]
    ) -> RabbitMQConsumerHandlers:
        """Bind the worker entry points and the configured dispatch mode."""
        from app.worker import run_document_ingestion, run_message_pipeline

        settings = context.get("settings")
        runtime = context.get("runtime")
        return cls(
            context=context,
            query_worker=run_message_pipeline,
            ingestion_worker=run_document_ingestion,
            session_factory=getattr(runtime, "session_factory", None),
            durable=bool(
                getattr(
                    getattr(settings, "messaging", None),
                    "durable_query_dispatch",
                    False,
                )
            ),
        )

    async def handle_query(
        self, payload: Mapping[str, Any], message: RabbitMessage
    ) -> None:
        if not self._durable:
            await self._handle(payload, "query", self._query_worker, message)
            return
        await self._handle_durable(payload, message)

    async def handle_ingestion(
        self, payload: Mapping[str, Any], message: RabbitMessage
    ) -> None:
        await self._handle(payload, "ingestion", self._ingestion_worker, message)

    async def _handle(
        self,
        payload: Mapping[str, Any],
        job_type: str,
        worker: Worker,
        message: RabbitMessage,
    ) -> None:
        try:
            _, identity, trace_context = parse_job_delivery_payload(job_type, payload)
            await worker(self._context, identity, trace_context)
        except Exception:
            await message.reject(requeue=False)
            raise
        await message.ack()

    def _require_session_factory(self) -> async_sessionmaker[AsyncSession]:
        """Return the session factory guaranteed by durable construction."""
        return cast(async_sessionmaker[AsyncSession], self._session_factory)

    async def _handle_durable(
        self,
        payload: Mapping[str, Any],
        message: RabbitMessage,
    ) -> None:
        """Claim the durable job, run it, and acknowledge only after terminal state."""
        try:
            _, identity, trace_context = parse_job_delivery_payload("query", payload)
            job_id = job_id_from_payload(payload)
            if job_id is None:
                raise ValueError("query delivery requires job_id")
        except Exception:
            await message.reject(requeue=False)
            raise

        session_factory = self._require_session_factory()
        async with session_factory() as session:
            lease = await claim_job(
                session, job_id=job_id, lease_seconds=self._lease_seconds
            )
            await session.commit()
        if lease is None:
            await self._defer_unclaimed(job_id, payload, message)
            return

        try:
            await self._query_worker(
                self._context, identity, trace_context, lease=lease
            )
        except StaleJobAttemptError:
            # The worker lost the lease, but the job may still be running for a
            # newer attempt. Reconcile instead of silently dropping the delivery.
            await self._defer_unclaimed(job_id, payload, message)
            return
        except NonRetryablePipelineError as exc:
            applied = await self._finish_durable(
                session_factory,
                lease=lease,
                error=str(exc),
                retryable=False,
            )
            if not applied:
                await self._defer_unclaimed(job_id, payload, message)
                return
            await message.ack()
            return
        except Exception as exc:  # noqa: BLE001 - the job lifecycle records the failure
            applied = await self._finish_durable(
                session_factory,
                lease=lease,
                error=str(exc),
            )
            if not applied:
                await self._defer_unclaimed(job_id, payload, message)
                return
            await message.ack()
            return

        if not await self._finish_durable(session_factory, lease=lease):
            await self._defer_unclaimed(job_id, payload, message)
            return
        await message.ack()

    async def _finish_durable(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        lease: JobLease,
        error: str | None = None,
        retryable: bool = True,
    ) -> bool:
        """Apply the terminal job write, reporting whether the lease still owns it."""
        async with session_factory() as session:
            if error is None:
                applied = await complete_job(session, lease=lease)
            else:
                applied = await fail_job(
                    session,
                    lease=lease,
                    error=error,
                    retryable=retryable,
                )
            await session.commit()
        return applied

    async def _defer_unclaimed(
        self,
        job_id: UUID,
        payload: Mapping[str, Any],
        message: RabbitMessage,
    ) -> None:
        session_factory = self._require_session_factory()
        async with session_factory() as session:
            recovered = await reconcile_job(session, job_id=job_id)
            job = await session.get(JobRecord, job_id)
            if job is not None and job.status == "failed":
                await terminate_failed_job_message(session, job.payload)
            if (
                not recovered.recovered
                and job is not None
                and job.status
                not in {
                    "completed",
                    "failed",
                    "cancelled",
                }
            ):
                now = datetime.now(UTC)
                retry_at = max(job.lease_until or job.available_at or now, now) + (
                    timedelta(seconds=1)
                )
                await enqueue_outbox_event_once(
                    session,
                    event_id=uuid5(
                        job_id,
                        f"claim-defer:{job.lease_token or job.attempts}",
                    ),
                    event_type=JOB_DELIVERY_CONTRACTS["query"].event_type,
                    aggregate_type="job",
                    aggregate_id=job_id,
                    payload=dict(payload),
                    available_at=retry_at,
                )
            await session.commit()
        await message.ack()


def create_rabbitmq_consumers(
    settings: RabbitMQConsumerSettings,
    handlers: RabbitMQConsumerHandlers,
) -> RabbitBroker:
    """Create, but do not start, isolated query and ingestion subscribers.

    Durable query deliveries reach a retry or failed job state before they are
    acknowledged; in legacy mode a failed delivery is rejected without requeue.
    Provision the configured dead-letter exchange and its failed-queue bindings
    before starting these consumers.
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
