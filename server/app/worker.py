from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import TYPE_CHECKING, Any, ClassVar

from arq import func
from arq.connections import RedisSettings
from arq.cron import cron
from opentelemetry import context as otel_context
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind
from sqlalchemy import select

from app.application.documents.lifecycle import document_is_retrievable
from app.application.ingestion.pipeline import DocumentIngestionPipeline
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
from app.infrastructure.db.job_lifecycle import JobLease
from app.infrastructure.db.models import Document, Source
from app.infrastructure.messaging.outbox_dispatcher import reconcile_jobs
from app.infrastructure.messaging.rabbitmq_consumer import (
    RabbitMQConsumerHandlers,
    RabbitMQConsumerSettings,
    create_rabbitmq_consumers,
)
from app.infrastructure.storage.local import LocalDocumentStorage

settings: Settings | None = None

logger = logging.getLogger(__name__)


def _resolve_settings(ctx: Mapping[str, Any] | None = None) -> Settings:
    if settings is not None:
        return settings
    if ctx is not None and ctx.get("settings") is not None:
        return ctx["settings"]
    return get_settings()


async def startup(ctx: dict) -> None:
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
            arag_router = AragRouter(llm_client=runtime.llm_client)

            await load_model_catalog(runtime.llm_client, wide_event)
            await runtime.qdrant_store.ensure_collection()

            ctx["runtime"] = runtime
            ctx["settings"] = resolved_settings
            ctx["arag_router"] = arag_router
            ctx["document_storage"] = LocalDocumentStorage(
                resolved_settings.ingestion.storage_path
            )

            if resolved_settings.messaging.durable_query_dispatch:
                broker = create_rabbitmq_consumers(
                    RabbitMQConsumerSettings(
                        url=resolved_settings.messaging.rabbitmq_url,
                        exchange=resolved_settings.messaging.exchange,
                        dead_letter_exchange=(
                            resolved_settings.messaging.dead_letter_exchange
                        ),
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
        await pipeline.run(document_id)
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
            sources = await session.scalars(
                select(Source).where(
                    Source.deleted_at.is_not(None), Source.deleted_at <= cutoff
                )
            )
            for source in sources:
                source_clean = True
                documents = list(
                    await session.scalars(
                        select(Document).where(Document.source_id == source.id)
                    )
                )
                for document in documents:
                    deleted_documents += 1
                    try:
                        await runtime.qdrant_store.delete_document_points(
                            str(document.id)
                        )
                    except Exception as exc:  # noqa: BLE001 - cleanup continues after source failure
                        source_clean = False
                        record_degradation(
                            "deleted_document_index_cleanup",
                            document_id=str(document.id),
                            error_type=type(exc).__name__,
                        )
                        continue
                    if document.storage_key:
                        storage.delete(document.storage_key)
                    storage.delete_tree(f"assets/{document.id}")
                    await session.delete(document)
                if source_clean:
                    deleted_sources += 1
                    await session.delete(source)
            await session.commit()
        wide_event["deleted_sources"] = deleted_sources
        wide_event["deleted_documents"] = deleted_documents
        wide_event["outcome"] = "success"


async def reconcile_job_leases(ctx: dict) -> None:
    if not ctx["settings"].messaging.durable_query_dispatch:
        return
    with _job_observability("job_lease_reconciliation", {}, None) as event:
        await reconcile_jobs(ctx["runtime"].session_factory, redis=ctx["runtime"].redis)
        event["outcome"] = "success"


async def reconcile_document_eligibility(ctx: dict) -> None:
    with _job_observability("document_eligibility_reconciliation", {}, None) as event:
        reconciled = 0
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
        for document, source in rows:
            eligible = document_is_retrievable(document, source)
            try:
                await runtime.qdrant_store.set_document_eligibility(
                    str(document.id), eligible
                )
                reconciled += 1
            except Exception as exc:  # noqa: BLE001 - reconcile remaining documents after failure
                failures += 1
                record_degradation(
                    "document_eligibility_reconciliation",
                    document_id=str(document.id),
                    error_type=type(exc).__name__,
                )
        event["reconciled_documents"] = reconciled
        event["failed_documents"] = failures
        event["outcome"] = "degraded" if failures else "success"


def create_worker_settings(app_settings: Settings | None = None) -> type:
    resolved_settings = app_settings or settings or get_settings()
    configured_cron_jobs = [
        cron(cleanup_deleted_documents, hour=3, minute=0, unique=True),
        cron(reconcile_document_eligibility, minute=0, unique=True),
    ]
    if resolved_settings.messaging.durable_query_dispatch:
        configured_cron_jobs.append(cron(reconcile_job_leases, unique=True))

    class WorkerSettings:
        functions: ClassVar[list] = [
            run_message_pipeline,
            func(
                run_document_ingestion,
                max_tries=resolved_settings.ingestion.retry_attempts,
                timeout=resolved_settings.ingestion.job_timeout_seconds,
            ),
        ]
        cron_jobs: ClassVar[list] = configured_cron_jobs
        on_startup = staticmethod(startup)
        on_shutdown = staticmethod(shutdown)
        redis_settings = RedisSettings.from_dsn(resolved_settings.redis.url)

    return WorkerSettings


if TYPE_CHECKING:

    class WorkerSettings:
        functions: ClassVar[list]
        cron_jobs: ClassVar[list]
        on_startup: Any
        on_shutdown: Any
        redis_settings: RedisSettings


def __getattr__(name: str) -> Any:
    if name == "WorkerSettings":
        return create_worker_settings()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
