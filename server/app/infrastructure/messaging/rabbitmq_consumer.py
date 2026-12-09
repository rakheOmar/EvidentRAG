from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid5

from faststream import AckPolicy
from faststream.rabbit import (
    Channel,
    RabbitBroker,
    RabbitExchange,
    RabbitMessage,
    RabbitQueue,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.query_pipeline.presentation import build_done_sse_event
from app.application.query_pipeline.query_pipeline import (
    CLIENT_ERROR_MESSAGE,
    NonRetryablePipelineError,
)
from app.core.telemetry import record_degradation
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
from app.infrastructure.messaging.message_events import message_events_channel
from app.infrastructure.messaging.outbox_dispatcher import terminate_failed_job_message

Worker = Callable[..., Awaitable[None]]


@dataclass(frozen=True)
class RabbitMQConsumerSettings:
    """Consumer settings; prefetch limits unacknowledged deliveries per subscriber.

    It bounds broker-side outstanding deliveries, not provider-call concurrency or
    total capacity across worker replicas.
    """

    url: str
    exchange: str
    dead_letter_exchange: str
    query_queue: str = "queries"
    ingestion_queue: str = "ingestion"
    query_routing_key: str = JOB_DELIVERY_CONTRACTS["query"].event_type
    ingestion_routing_key: str = JOB_DELIVERY_CONTRACTS["ingestion"].event_type
    query_dead_letter_routing_key: str = "query.failed"
    ingestion_dead_letter_routing_key: str = "ingestion.failed"
    workload: str = "all"
    query_prefetch_count: int = 4
    ingestion_prefetch_count: int = 1

    def __post_init__(self) -> None:
        if self.workload not in {"all", "query", "ingestion"}:
            raise ValueError(f"Unsupported worker workload: {self.workload}")
        for role, count in (
            ("query", self.query_prefetch_count),
            ("ingestion", self.ingestion_prefetch_count),
        ):
            if not 1 <= count <= 256:
                raise ValueError(
                    f"RabbitMQ {role}_prefetch_count must be between 1 and 256"
                )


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
        durable: bool = True,
        durable_ingestion: bool = True,
        lease_seconds: int = 60,
    ) -> None:
        if (durable or durable_ingestion) and session_factory is None:
            raise RuntimeError("durable dispatch requires a session factory")
        self._context = context
        self._query_worker = query_worker
        self._ingestion_worker = ingestion_worker
        self._lease_seconds = lease_seconds
        self._session_factory = session_factory
        self._durable = durable
        self._durable_ingestion = durable_ingestion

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
            lease_seconds=int(
                getattr(
                    getattr(settings, "ingestion", None),
                    "job_timeout_seconds",
                    900,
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
        if self._durable_ingestion:
            await self._handle_durable_ingestion(payload, message)
            return
        await self._handle(payload, "ingestion", self._ingestion_worker, message)

    async def _handle_durable_ingestion(
        self, payload: Mapping[str, Any], message: RabbitMessage
    ) -> None:
        """Run ingestion under a durable job lease; document fencing remains authoritative."""
        try:
            _, identity, trace_context = parse_job_delivery_payload(
                "ingestion", payload
            )
            job_id = job_id_from_payload(payload)
            if job_id is None:
                raise ValueError("ingestion delivery requires job_id")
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
            await self._defer_unclaimed(job_id, payload, message, job_type="ingestion")
            return
        try:
            await self._ingestion_worker(
                self._context, identity, trace_context, lease=lease
            )
        except StaleJobAttemptError:
            await self._defer_unclaimed(job_id, payload, message, job_type="ingestion")
            return
        except Exception as exc:  # noqa: BLE001 - persist retry/terminal state
            applied = await self._finish_durable(
                session_factory, lease=lease, error=str(exc)
            )
            if not applied:
                await self._defer_unclaimed(
                    job_id, payload, message, job_type="ingestion"
                )
                return
            await message.ack()
            return
        if not await self._finish_durable(session_factory, lease=lease):
            await self._defer_unclaimed(job_id, payload, message, job_type="ingestion")
            return
        await message.ack()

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
                payload=payload,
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
                payload=payload,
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
        payload: Mapping[str, Any] | None = None,
        error: str | None = None,
        retryable: bool = True,
    ) -> bool:
        """Apply the terminal job write, reporting whether the lease still owns it.

        A failed job also terminates its assistant message so the turn cannot
        stay ``pending`` or ``running`` forever, and publishes the terminal SSE
        event when the message was still live.
        """
        terminated: tuple[UUID, UUID] | None = None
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
                if applied and payload is not None:
                    job = await session.get(JobRecord, lease.job_id)
                    if job is not None and job.status == "failed":
                        terminated = await terminate_failed_job_message(
                            session, payload
                        )
            await session.commit()
        if terminated is not None:
            await self._publish_failed_message(*terminated)
        return applied

    async def _defer_unclaimed(
        self,
        job_id: UUID,
        payload: Mapping[str, Any],
        message: RabbitMessage,
        *,
        job_type: str = "query",
    ) -> None:
        session_factory = self._require_session_factory()
        terminated: tuple[UUID, UUID] | None = None
        async with session_factory() as session:
            recovered = await reconcile_job(session, job_id=job_id)
            job = await session.get(JobRecord, job_id)
            if job is not None and job.status == "failed":
                terminated = await terminate_failed_job_message(session, job.payload)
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
                    event_type=JOB_DELIVERY_CONTRACTS[job_type].event_type,
                    aggregate_type="job",
                    aggregate_id=job_id,
                    payload=dict(payload),
                    available_at=retry_at,
                )
            await session.commit()
        if terminated is not None:
            await self._publish_failed_message(*terminated)
        await message.ack()

    async def _publish_failed_message(self, thread_id: UUID, message_id: UUID) -> None:
        """Publish the terminal SSE event for a message failed by the job lifecycle."""
        runtime = self._context.get("runtime")
        redis = getattr(runtime, "redis", None)
        if redis is None:
            return
        try:
            await redis.publish(
                message_events_channel(message_id),
                build_done_sse_event(
                    thread_id=thread_id,
                    message_id=message_id,
                    error=True,
                    error_message=CLIENT_ERROR_MESSAGE,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - event publishing is best effort
            record_degradation(
                "message_event_publish",
                message_id=str(message_id),
                published_event="done",
                error_type=type(exc).__name__,
            )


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

    if settings.workload not in {"all", "query", "ingestion"}:
        raise ValueError(f"Unsupported worker workload: {settings.workload}")
    if settings.workload in {"all", "query"}:
        broker.subscriber(
            query_queue,
            exchange=exchange,
            ack_policy=AckPolicy.MANUAL,
            channel=Channel(prefetch_count=settings.query_prefetch_count),
        )(handlers.handle_query)
    if settings.workload in {"all", "ingestion"}:
        broker.subscriber(
            ingestion_queue,
            exchange=exchange,
            ack_policy=AckPolicy.MANUAL,
            channel=Channel(prefetch_count=settings.ingestion_prefetch_count),
        )(handlers.handle_ingestion)
    return broker
