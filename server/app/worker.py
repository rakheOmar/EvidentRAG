from __future__ import annotations

import asyncio
import logging
import os
import signal
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from itertools import batched
from time import perf_counter
from typing import TYPE_CHECKING, Any

from opentelemetry import context as otel_context
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind
from sqlalchemy import select

from app.application.documents.lifecycle import document_is_retrievable
from app.application.ingestion.pipeline import (
    DocumentAttemptActiveError,
    DocumentIngestionPipeline,
)
from app.application.query_pipeline.arag_router import AragRouter
from app.application.query_pipeline.query_pipeline import (
    NonRetryablePipelineError,
    QueryPipeline,
)
from app.core.bootstrap import (
    close_runtime,
    create_runtime,
    load_model_catalog,
    startup_configuration_fields,
    teardown_resources,
    wide_event_scope,
)
from app.core.config import Settings, get_settings
from app.core.logging import (
    configure_logging,
    reset_request_id,
    reset_wide_event,
    set_request_id,
    set_wide_event,
)
from app.core.telemetry import configure_telemetry, record_degradation
from app.infrastructure.db.job_lifecycle import (
    JobLease,
    StaleJobAttemptError,
    renew_job_lease,
)
from app.infrastructure.db.models import Document, Source
from app.infrastructure.messaging.outbox_dispatcher import reconcile_jobs
from app.infrastructure.messaging.rabbitmq_consumer import (
    RabbitMQConsumerHandlers,
    RabbitMQConsumerSettings,
    create_rabbitmq_consumers,
)
from app.infrastructure.storage.local import LocalDocumentStorage

if TYPE_CHECKING:
    from app.infrastructure.qdrant.client import QdrantStore

settings: Settings | None = None

logger = logging.getLogger(__name__)


def _worker_workload() -> str:
    workload = os.environ.get("WORKER_WORKLOAD", "all")
    if workload not in {"all", "query", "ingestion"}:
        raise ValueError(f"Unsupported WORKER_WORKLOAD: {workload}")
    return workload


def _owns_scheduled_maintenance() -> bool:
    return _worker_workload() != "ingestion"


def _worker_prefetch_count(workload: str) -> int:
    if workload not in {"query", "ingestion"}:
        raise ValueError(f"Unsupported prefetch workload: {workload}")
    variable = (
        "INGESTION_WORKER_PREFETCH_COUNT"
        if workload == "ingestion"
        else "QUERY_WORKER_PREFETCH_COUNT"
    )
    default = "1" if workload == "ingestion" else "4"
    try:
        count = int(os.environ.get(variable, default))
    except ValueError as exc:
        raise ValueError(f"{variable} must be an integer") from exc
    if not 1 <= count <= 256:
        raise ValueError(f"{variable} must be between 1 and 256")
    return count


def _resolve_settings(ctx: Mapping[str, Any] | None = None) -> Settings:
    if settings is not None:
        return settings
    if ctx is not None and ctx.get("settings") is not None:
        return ctx["settings"]
    return get_settings()


async def startup(ctx: dict) -> None:
    workload = _worker_workload()
    resolved_settings = _resolve_settings(ctx)
    configure_logging(resolved_settings)
    telemetry = None
    runtime = None

    try:
        with wide_event_scope(
            "worker_startup",
            logger,
            initial_fields={
                "configuration": startup_configuration_fields(resolved_settings)
            },
            bind_context=True,
        ) as wide_event:
            telemetry = configure_telemetry(None, resolved_settings)
            ctx["telemetry"] = telemetry
            runtime = await create_runtime(resolved_settings, telemetry)
            if workload != "ingestion":
                ctx["arag_router"] = AragRouter(llm_client=runtime.llm_client)
                await load_model_catalog(runtime.llm_client, wide_event)
            await runtime.qdrant_store.ensure_collection()

            ctx["runtime"] = runtime
            ctx["settings"] = resolved_settings
            ctx["document_storage"] = LocalDocumentStorage(
                resolved_settings.ingestion.storage_path
            )

            broker = create_rabbitmq_consumers(
                RabbitMQConsumerSettings(
                    url=resolved_settings.messaging.rabbitmq_url,
                    exchange=resolved_settings.messaging.exchange,
                    dead_letter_exchange=(
                        resolved_settings.messaging.dead_letter_exchange
                    ),
                    workload=workload,
                    query_prefetch_count=_worker_prefetch_count("query"),
                    ingestion_prefetch_count=_worker_prefetch_count("ingestion"),
                ),
                RabbitMQConsumerHandlers.from_worker_context(ctx),
            )
            try:
                await broker.start()
            except BaseException:
                try:
                    await broker.stop()
                except Exception:
                    logger.exception("rabbitmq_consumer_stop_failed")
                raise
            ctx["rabbitmq_broker"] = broker
    except BaseException as exc:
        await teardown_resources(
            runtime=runtime,
            telemetry=telemetry,
            primary=exc,
            close_runtime_fn=close_runtime,
        )
        raise


async def shutdown(ctx: dict) -> None:
    with wide_event_scope("worker_shutdown", logger):
        broker = ctx.pop("rabbitmq_broker", None)
        if broker is not None:
            try:
                await broker.stop()
            except Exception:
                logger.exception("rabbitmq_consumer_stop_failed")
        await teardown_resources(
            runtime=ctx.get("runtime"),
            telemetry=ctx.get("telemetry"),
            close_runtime_fn=close_runtime,
        )


async def run_message_pipeline(
    ctx: dict[str, Any],
    message_id,
    trace_context: Mapping[str, str] | None = None,
    *,
    lease: JobLease | None = None,
) -> None:
    with _job_observability(
        "run_message_pipeline",
        {"message_id": str(message_id)},
        trace_context,
        retryable_failures=True,
    ) as wide_event:
        try:
            runtime = ctx["runtime"]
            pipeline = QueryPipeline(
                session_factory=runtime.session_factory,
                redis=runtime.redis,
                embedding_client=runtime.embedding_client,
                qdrant_store=runtime.qdrant_store,
                rerank_client=runtime.rerank_client,
                llm_client=runtime.llm_client,
                arag_router=ctx.get("arag_router"),
            )
            if lease is None:
                await pipeline.run(message_id)
            else:
                await pipeline.run(message_id, lease=lease)
            wide_event["outcome"] = "success"
        except NonRetryablePipelineError as exc:
            wide_event["outcome"] = "terminal"
            wide_event["error_type"] = type(exc).__name__
            wide_event["error_message"] = str(exc)
            if lease is not None:
                raise


async def run_document_ingestion(
    ctx: dict[str, Any],
    document_id,
    trace_context: Mapping[str, str] | None = None,
    *,
    lease: JobLease | None = None,
) -> None:
    document_id = str(document_id)
    with _job_observability(
        "run_document_ingestion",
        {"document_id": document_id},
        trace_context,
        retryable_failures=True,
    ) as wide_event:
        runtime = ctx["runtime"]
        resolved_settings = _resolve_settings(ctx)
        pipeline = DocumentIngestionPipeline(
            session_factory=runtime.session_factory,
            embedding_client=runtime.embedding_client,
            llm_client=runtime.llm_client,
            qdrant_store=runtime.qdrant_store,
            storage=ctx["document_storage"],
            processing_lease_seconds=resolved_settings.ingestion.job_timeout_seconds,
        )
        if lease is None:
            await pipeline.run(document_id)
        else:

            async def renew() -> None:
                interval = max(1, lease.lease_seconds // 3)
                while True:
                    await asyncio.sleep(interval)
                    async with runtime.session_factory() as session:
                        active = await renew_job_lease(
                            session, lease=lease, lease_seconds=lease.lease_seconds
                        )
                        await session.commit()
                    if not active:
                        raise StaleJobAttemptError("ingestion job lease was lost")

            renewal = asyncio.create_task(renew())
            ingestion = asyncio.create_task(
                pipeline.run(document_id, defer_if_active=True)
            )
            primary_error: BaseException | None = None
            try:
                done, _ = await asyncio.wait(
                    {renewal, ingestion}, return_when=asyncio.FIRST_COMPLETED
                )
                if renewal in done:
                    renewal.result()
                try:
                    await ingestion
                except DocumentAttemptActiveError as exc:
                    raise StaleJobAttemptError(
                        "document is still owned by an active ingestion attempt"
                    ) from exc
            except BaseException as exc:
                primary_error = exc
                if not ingestion.done():
                    ingestion.cancel()
                # The pipeline performs token-fenced cleanup on cancellation.
                # Await it before returning so no local stage task is orphaned.
                with suppress(BaseException):
                    await ingestion
                raise
            finally:
                if not renewal.done():
                    renewal.cancel()
                try:
                    await renewal
                except asyncio.CancelledError:
                    pass
                except BaseException:
                    if primary_error is None:
                        raise
        wide_event["outcome"] = "success"


@contextmanager
def _job_observability(
    job_name: str,
    identity: dict[str, object],
    trace_context: Mapping[str, str] | None,
    *,
    retryable_failures: bool = False,
) -> Iterator[dict[str, object]]:
    started_at = perf_counter()
    wide_event: dict[str, object] = {"event": job_name, **identity}
    request_id = (trace_context or {}).get("x-request-id")
    if request_id:
        wide_event["request_id"] = request_id

    request_token = set_request_id(request_id)
    wide_event_token = set_wide_event(wide_event)
    parent_context = propagate.extract(trace_context or {})
    context_token = otel_context.attach(parent_context)

    try:
        tracer = trace.get_tracer(__name__)
        span_attributes: dict[str, bool | int | float | str] = {
            "messaging.system": "redis",
            "messaging.operation.name": job_name,
            "messaging.operation.type": "process",
        }
        message_id = identity.get("message_id") or identity.get("document_id")
        if message_id is not None:
            span_attributes["messaging.message.id"] = str(message_id)
        with tracer.start_as_current_span(
            job_name,
            kind=SpanKind.CONSUMER,
            attributes=span_attributes,
        ):
            try:
                yield wide_event
            except Exception as exc:
                wide_event["outcome"] = (
                    "retryable_error" if retryable_failures else "error"
                )
                wide_event["error_type"] = type(exc).__name__
                wide_event["error_message"] = str(exc)
                raise
            finally:
                wide_event["duration_ms"] = round(
                    (perf_counter() - started_at) * 1000, 2
                )
                log = (
                    logger.error
                    if wide_event.get("outcome") in {"error", "retryable_error"}
                    else logger.info
                )
                log(job_name, extra={"wide_event": wide_event})
    finally:
        otel_context.detach(context_token)
        reset_wide_event(wide_event_token)
        reset_request_id(request_token)


async def cleanup_deleted_documents(ctx: dict) -> None:
    resolved_settings = _resolve_settings(ctx)
    retention_days = resolved_settings.ingestion.audit_retention_days
    with _job_observability(
        "deleted_document_cleanup",
        {"retention_days": retention_days},
        None,
    ) as wide_event:
        deleted_sources = 0
        deleted_documents = 0
        cutoff = datetime.now(UTC) - timedelta(days=retention_days)
        runtime = ctx["runtime"]
        storage = ctx["document_storage"]
        async with runtime.session_factory() as session:
            sources = list(
                await session.scalars(
                    select(Source).where(
                        Source.deleted_at.is_not(None), Source.deleted_at <= cutoff
                    )
                )
            )

            failed_sources = set()
            pending = []

            async def clean_batch() -> None:
                nonlocal deleted_documents
                results = await asyncio.gather(
                    *(
                        runtime.qdrant_store.delete_document_points(str(doc.id))
                        for _, doc in pending
                    ),
                    return_exceptions=True,
                )
                for (source, document), result in zip(pending, results, strict=True):
                    deleted_documents += 1
                    if isinstance(result, BaseException):
                        if not isinstance(result, Exception):
                            raise result
                        failed_sources.add(source.id)
                        record_degradation(
                            "deleted_document_index_cleanup",
                            document_id=str(document.id),
                            error_type=type(result).__name__,
                        )
                        continue
                    if document.storage_key:
                        storage.delete(document.storage_key)
                    storage.delete_tree(f"assets/{document.id}")
                    await session.delete(document)
                pending.clear()

            for source in sources:
                documents = await session.scalars(
                    select(Document).where(Document.source_id == source.id)
                )
                for document in documents:
                    pending.append((source, document))
                    if len(pending) == 32:
                        await clean_batch()
            if pending:
                await clean_batch()
            for source in sources:
                if source.id not in failed_sources:
                    deleted_sources += 1
                    await session.delete(source)
            await session.commit()
        wide_event["deleted_sources"] = deleted_sources
        wide_event["deleted_documents"] = deleted_documents
        wide_event["outcome"] = "success"


async def reconcile_job_leases(ctx: dict) -> None:
    with _job_observability("job_lease_reconciliation", {}, None) as event:
        await reconcile_jobs(ctx["runtime"].session_factory, redis=ctx["runtime"].redis)
        event["outcome"] = "success"


async def _reconcile_eligibility_batch(
    store: QdrantStore, ids: list[str], eligible: bool
) -> int:
    """Return the number of documents still failing after individual retries."""
    try:
        await store.set_documents_eligibility(ids, eligible)
        return 0
    except Exception as exc:  # noqa: BLE001 - retry the idempotent write per document
        record_degradation(
            "document_eligibility_batch",
            batch_size=len(ids),
            error_type=type(exc).__name__,
        )

    failures = 0
    for document_id in ids:
        try:
            await store.set_document_eligibility(document_id, eligible)
        except Exception as exc:  # noqa: BLE001 - continue reconciliation
            failures += 1
            record_degradation(
                "document_eligibility_reconciliation",
                document_id=document_id,
                error_type=type(exc).__name__,
            )
    return failures


async def reconcile_document_eligibility(ctx: dict) -> None:
    with _job_observability("document_eligibility_reconciliation", {}, None) as event:
        failures = 0
        runtime = ctx["runtime"]
        async with runtime.session_factory() as session:
            rows = list(
                await session.execute(
                    select(Document, Source).join(
                        Source, Source.id == Document.source_id
                    )
                )
            )
        for batch in batched(rows, 128):
            groups: dict[bool, list[str]] = {False: [], True: []}
            for document, source in batch:
                eligible = document_is_retrievable(document, source)
                groups[eligible].append(str(document.id))
            for eligible, ids in groups.items():
                if ids:
                    failures += await _reconcile_eligibility_batch(
                        runtime.qdrant_store, ids, eligible
                    )
        event["reconciled_documents"] = len(rows) - failures
        event["failed_documents"] = failures
        event["outcome"] = "degraded" if failures else "success"


def _install_shutdown_signal_handlers(
    loop: asyncio.AbstractEventLoop, stop_event: asyncio.Event
) -> Any:
    """Install SIGTERM/SIGINT handlers, falling back on Windows signal APIs."""
    registrations: list[tuple[str, signal.Signals, Any]] = []

    def request_shutdown(*_args: Any) -> None:
        loop.call_soon_threadsafe(stop_event.set)

    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(signum, stop_event.set)
                registrations.append(("loop", signum, None))
            except (NotImplementedError, RuntimeError):
                previous = signal.signal(signum, request_shutdown)
                registrations.append(("signal", signum, previous))
    except BaseException:
        _restore_shutdown_signal_handlers(loop, registrations)
        raise

    def restore() -> None:
        _restore_shutdown_signal_handlers(loop, registrations)

    return restore


def _restore_shutdown_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    registrations: list[tuple[str, signal.Signals, Any]],
) -> None:
    for kind, signum, previous in reversed(registrations):
        try:
            if kind == "loop":
                loop.remove_signal_handler(signum)
            else:
                signal.signal(signum, previous)
        except (NotImplementedError, RuntimeError, ValueError):
            logger.warning(
                "worker_signal_handler_restore_failed", extra={"signal": signum.name}
            )


async def run_worker_runtime() -> None:
    """Run durable consumers until SIGTERM/SIGINT, then stop them gracefully."""
    from app.infrastructure.messaging.scheduler import run_scheduled_maintenance

    ctx: dict[str, Any] = {}
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    restore_signal_handlers = _install_shutdown_signal_handlers(loop, stop_event)
    scheduler: asyncio.Task[None] | None = None
    stop_waiter: asyncio.Task[bool] | None = None
    started = False
    primary_error: BaseException | None = None
    primary_traceback = None
    try:
        await startup(ctx)
        started = True
        if _owns_scheduled_maintenance():
            scheduler = asyncio.create_task(run_scheduled_maintenance(ctx))
        stop_waiter = asyncio.create_task(stop_event.wait())
        if scheduler is None:
            await stop_waiter
        else:
            done, _ = await asyncio.wait(
                {scheduler, stop_waiter}, return_when=asyncio.FIRST_COMPLETED
            )
            if scheduler in done:
                await scheduler
                raise RuntimeError("scheduled maintenance exited unexpectedly")
    except BaseException as exc:  # noqa: BLE001 - shutdown must run on cancellation too
        primary_error = exc
        primary_traceback = exc.__traceback__
    finally:
        if stop_waiter is not None:
            stop_waiter.cancel()
            with suppress(asyncio.CancelledError):
                await stop_waiter
        if scheduler is not None:
            if not scheduler.done():
                scheduler.cancel()
            try:
                await scheduler
            except asyncio.CancelledError:
                pass
            except BaseException as exc:  # noqa: BLE001 - preserve primary failure
                if primary_error is None:
                    primary_error = exc
                    primary_traceback = exc.__traceback__
                else:
                    primary_error.add_note(f"scheduler cleanup also failed: {exc!r}")
        if started:
            try:
                await shutdown(ctx)
            except BaseException as exc:  # noqa: BLE001 - preserve primary failure
                if primary_error is None:
                    primary_error = exc
                    primary_traceback = exc.__traceback__
                else:
                    primary_error.add_note(f"worker shutdown also failed: {exc!r}")
        try:
            restore_signal_handlers()
        except BaseException as exc:  # noqa: BLE001 - always restore signal handlers
            if primary_error is None:
                primary_error = exc
                primary_traceback = exc.__traceback__
            else:
                primary_error.add_note(
                    f"signal handler restoration also failed: {exc!r}"
                )
    if primary_error is not None:
        raise primary_error.with_traceback(primary_traceback)


def main() -> None:
    asyncio.run(run_worker_runtime())


if __name__ == "__main__":
    main()
