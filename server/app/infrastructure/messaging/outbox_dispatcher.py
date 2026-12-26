from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.query_pipeline.presentation import build_done_sse_event
from app.application.query_pipeline.query_pipeline import CLIENT_ERROR_MESSAGE
from app.core.telemetry import record_degradation
from app.infrastructure.db.job_lifecycle import (
    LeaseRecovery,
    reconcile_exhausted_leases,
    reconcile_expired_leases,
)
from app.infrastructure.db.job_payloads import message_id_from_payload
from app.infrastructure.db.models import Document, JobRecord, Message, Source
from app.infrastructure.db.outbox import OutboxPublisher, dispatch_outbox_batch
from app.infrastructure.messaging.message_events import message_events_channel
from app.infrastructure.messaging.rabbitmq_publisher import RabbitMQPublisher

logger = logging.getLogger(__name__)

OUTBOX_DISPATCH_POLL_SECONDS = 1.0
_RECOVERY_COMPLETE_AT = datetime(9999, 12, 31, tzinfo=UTC)
_INGESTION_RECOVERY_BATCH_SIZE = 100


@dataclass(frozen=True)
class LeaseReconciliation(LeaseRecovery):
    """Leases recovered from the database and terminal messages they released."""

    terminated_messages: int = 0


async def terminate_failed_job_message(
    session: AsyncSession, payload: Mapping[str, Any]
) -> tuple[UUID, UUID] | None:
    """Fail a finalized job's assistant message, returning (thread, message)."""
    message_uuid = message_id_from_payload(payload)
    if message_uuid is None:
        return None

    message = await session.scalar(
        select(Message).where(Message.id == message_uuid).with_for_update()
    )
    if (
        message is None
        or message.role != "assistant"
        or message.status not in {"pending", "running"}
    ):
        return None

    message.status = "failed"
    message.error_message = CLIENT_ERROR_MESSAGE
    message.updated_at = datetime.now(UTC)
    return message.thread_id, message.id


async def reconcile_jobs(
    session_factory: async_sessionmaker[AsyncSession], *, redis: Redis | None = None
) -> LeaseReconciliation:
    """Recover expired job leases and terminate messages of exhausted attempts."""
    terminated: list[tuple[UUID, UUID]] = []
    async with session_factory() as session:
        finalized = await reconcile_exhausted_leases(session)
        requeued = await reconcile_expired_leases(session)
        for job in finalized:
            target = await terminate_failed_job_message(session, job.payload)
            if target is not None:
                terminated.append(target)
        await _reconcile_exhausted_ingestion_documents(session)
        await session.commit()

    if redis is not None:
        for thread_id, message_id in terminated:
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

    return LeaseReconciliation(
        finalized=len(finalized),
        requeued=requeued,
        terminated_messages=len(terminated),
    )


async def _reconcile_exhausted_ingestion_documents(session: AsyncSession) -> None:
    """Recover expired documents for exhausted jobs, including jobs failed earlier.

    ``available_at`` is repurposed as a next-check time only for terminal jobs;
    it has no claim semantics after ``status`` leaves ``queued``. This both
    schedules a follow-up at a live document lease's expiry and keeps each pass
    bounded/fair when many failed jobs are awaiting document convergence.
    """
    jobs = (
        await session.scalars(
            select(JobRecord)
            .where(
                JobRecord.job_type == "ingestion",
                JobRecord.status == "failed",
                JobRecord.attempts >= JobRecord.max_attempts,
                JobRecord.available_at <= func.now(),
            )
            .order_by(JobRecord.available_at, JobRecord.id)
            .limit(_INGESTION_RECOVERY_BATCH_SIZE)
            .with_for_update(skip_locked=True)
        )
    ).all()
    for job in jobs:
        try:
            document_id = UUID(str(job.payload["document_id"]))
        except (KeyError, TypeError, ValueError):
            job.available_at = _RECOVERY_COMPLETE_AT
            continue

        document = await session.get(Document, document_id)
        if document is None:
            job.available_at = _RECOVERY_COMPLETE_AT
            continue

        # Pipeline claims serialize on the Source row before touching a
        # Document. Use the same lock order, then refresh under the document
        # lock so a newer attempt cannot be failed using a stale lease snapshot.
        await session.scalar(
            select(Source).where(Source.id == document.source_id).with_for_update()
        )
        document = await session.scalar(
            select(Document)
            .where(Document.id == document_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if document is None:
            job.available_at = _RECOVERY_COMPLETE_AT
            continue

        if document.status not in {"processing", "publishing"}:
            job.available_at = _RECOVERY_COMPLETE_AT
            continue

        now = datetime.now(UTC)
        if (
            document.lease_token is not None
            and document.lease_until is not None
            and document.lease_until > now
        ):
            # A newer or still-live document attempt owns the fence. Revisit
            # only when that lease expires, rather than losing recovery when
            # the durable job has already become terminal.
            job.available_at = document.lease_until
            continue

        document.status = "failed"
        document.error_message = "Ingestion lease expired after the final attempt."
        document.ingestion_progress = 100
        document.lease_token = None
        document.lease_until = None
        # Do not touch is_current: the prior ready version remains authoritative.
        job.available_at = _RECOVERY_COMPLETE_AT


class OutboxDispatcher:
    """Publish committed outbox events with confirmed delivery."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        publisher: OutboxPublisher,
        batch_size: int = 50,
        lease_seconds: int = 60,
    ) -> None:
        self._session_factory = session_factory
        self._publisher = publisher
        self._batch_size = batch_size
        self._lease_seconds = lease_seconds

    async def dispatch_once(self) -> int:
        return await dispatch_outbox_batch(
            self._session_factory,
            self._publisher,
            batch_size=self._batch_size,
            lease_seconds=self._lease_seconds,
        )


class OutboxDispatch:
    """Run confirmed outbox publishing in the background of the API process."""

    def __init__(
        self,
        *,
        dispatcher: OutboxDispatcher,
        publisher: RabbitMQPublisher,
        session_factory: async_sessionmaker[AsyncSession],
        redis: Redis,
        poll_seconds: float = OUTBOX_DISPATCH_POLL_SECONDS,
    ) -> None:
        self._dispatcher = dispatcher
        self._publisher = publisher
        self._session_factory = session_factory
        self._redis = redis
        self._poll_seconds = poll_seconds
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._available = False

    @property
    def available(self) -> bool:
        """Whether the dispatch loop has reached the broker since its last failure."""
        return self._available

    async def start(self) -> None:
        await self._publisher.start()
        self._available = True
        self._task = asyncio.create_task(self._run(), name="outbox-dispatch")

    def wake(self) -> None:
        """Coalesce local commits while keeping polling for retries and other replicas."""
        self._wake.set()

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        next_poll = loop.time()
        while True:
            self._wake.clear()
            try:
                await self._dispatcher.dispatch_once()
                if loop.time() >= next_poll:
                    await reconcile_jobs(self._session_factory, redis=self._redis)
                    next_poll = loop.time() + self._poll_seconds
            except Exception:
                self._available = False
                logger.exception("outbox_dispatch_failed")
                await asyncio.sleep(self._poll_seconds)
                continue
            self._available = True
            with suppress(TimeoutError):
                async with asyncio.timeout_at(next_poll):
                    await self._wake.wait()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._publisher.close()
