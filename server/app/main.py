from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.errors import (
    http_exception_handler,
    unhandled_exception_handler,
    validation_exception_handler,
)
from app.api.middleware.access_logging import RequestObservabilityMiddleware
from app.api.routes.auth import router as auth_router
from app.api.routes.documents import router as documents_router
from app.api.routes.health import router as health_router
from app.api.routes.models import router as models_router
from app.api.routes.sentence_traces import router as sentence_traces_router
from app.api.routes.threads import router as threads_router
from app.core.bootstrap import (
    Runtime,
    close_runtime,
    create_runtime,
    load_model_catalog,
    startup_configuration_fields,
    teardown_resources,
    wide_event_scope,
)
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.telemetry import configure_telemetry
from app.frontend import mount_frontend
from app.infrastructure.db.migrations import upgrade_database
from app.infrastructure.messaging.outbox_dispatcher import (
    OutboxDispatch,
    OutboxDispatcher,
)
from app.infrastructure.messaging.rabbitmq_publisher import RabbitMQPublisher
from app.infrastructure.storage.local import LocalDocumentStorage
from app.seed.seed_demo_data import seed_demo_data

settings: Settings | None = None

logger = logging.getLogger(__name__)
OUTBOX_DISPATCH_RETRY_SECONDS = 1.0


async def start_outbox_dispatch(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    redis: Redis,
) -> OutboxDispatch | None:
    publisher = RabbitMQPublisher(
        exchange=settings.messaging.exchange,
        url=settings.messaging.rabbitmq_url,
    )
    dispatch = OutboxDispatch(
        dispatcher=OutboxDispatcher(
            session_factory=session_factory, publisher=publisher
        ),
        publisher=publisher,
        session_factory=session_factory,
        redis=redis,
    )
    try:
        await dispatch.start()
    except asyncio.CancelledError:
        try:
            await publisher.close()
        except Exception:
            logger.exception("outbox_publisher_close_failed_during_cancellation")
        raise
    except Exception:  # noqa: BLE001
        try:
            await publisher.close()
        finally:
            raise
    return dispatch


_LIFESPAN_STATE_KEYS = (
    "settings",
    "engine",
    "session_factory",
    "qdrant_store",
    "embedding_client",
    "llm_client",
    "context_manager",
    "model_catalog",
    "rerank_client",
    "redis",
    "outbox_dispatch",
    "document_storage",
    "telemetry",
)


def _resolve_settings(
    app: FastAPI, default_settings: Settings | None = None
) -> Settings:
    return (
        settings
        or getattr(app.state, "settings", None)
        or default_settings
        or get_settings()
    )


def _clear_lifespan_state(app: FastAPI) -> None:
    for key in _LIFESPAN_STATE_KEYS:
        if hasattr(app.state, key):
            delattr(app.state, key)


@asynccontextmanager
async def lifespan(app: FastAPI, default_settings: Settings | None = None):
    resolved_settings = _resolve_settings(app, default_settings)
    app.title = resolved_settings.app.app_name
    configure_logging(resolved_settings)
    if not any(getattr(route, "path", None) == "/" for route in app.routes):
        mount_frontend(app, resolved_settings)

    if not hasattr(app.state, "telemetry"):
        app.state.telemetry = configure_telemetry(app, resolved_settings)

    outbox_dispatch: OutboxDispatch | None = None
    outbox_dispatch_retry: asyncio.Task[None] | None = None
    runtime: Runtime | None = None
    try:
        with wide_event_scope(
            "app_startup",
            logger,
            initial_fields={
                "seed_demo_data_enabled": resolved_settings.embeddings.seed_demo_data,
                "configuration": startup_configuration_fields(
                    resolved_settings, include_evidence_collection=True
                ),
            },
            bind_context=True,
        ) as startup_event:
            startup_event["telemetry_configured"] = app.state.telemetry is not None

            await asyncio.to_thread(upgrade_database, resolved_settings.db)
            startup_event["database_schema_ready"] = True

            runtime = await create_runtime(resolved_settings, app.state.telemetry)
            model_catalog = await load_model_catalog(
                runtime.llm_client, startup_event, set_empty_on_error=True
            )

            app.state.settings = resolved_settings
            app.state.engine = runtime.engine
            app.state.session_factory = runtime.session_factory
            app.state.qdrant_store = runtime.qdrant_store
            app.state.embedding_client = runtime.embedding_client
            app.state.llm_client = runtime.llm_client
            app.state.context_manager = getattr(
                runtime.llm_client, "context_manager", None
            )
            app.state.model_catalog = model_catalog
            app.state.rerank_client = runtime.rerank_client
            app.state.redis = runtime.redis
            app.state.document_storage = LocalDocumentStorage(
                resolved_settings.ingestion.storage_path
            )
            startup_event["runtime_dependencies_initialized"] = True

            await runtime.qdrant_store.ensure_collection()
            startup_event["qdrant_collection_ready"] = True

            try:
                outbox_dispatch = await start_outbox_dispatch(
                    session_factory=runtime.session_factory,
                    settings=resolved_settings,
                    redis=runtime.redis,
                )
            except Exception:
                logger.exception("outbox_dispatch_unavailable")
                outbox_dispatch = None
            app.state.outbox_dispatch = outbox_dispatch
            startup_event["outbox_dispatch_started"] = outbox_dispatch is not None

            if outbox_dispatch is None:

                async def retry_outbox_dispatch() -> None:
                    nonlocal outbox_dispatch
                    while outbox_dispatch is None:
                        await asyncio.sleep(OUTBOX_DISPATCH_RETRY_SECONDS)
                        try:
                            outbox_dispatch = await start_outbox_dispatch(
                                session_factory=runtime.session_factory,
                                settings=resolved_settings,
                                redis=runtime.redis,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.exception("outbox_dispatch_retry_unavailable")
                        else:
                            app.state.outbox_dispatch = outbox_dispatch

                outbox_dispatch_retry = asyncio.create_task(
                    retry_outbox_dispatch(), name="outbox-dispatch-startup-retry"
                )

            if resolved_settings.embeddings.seed_demo_data:
                seeded_count = await seed_demo_data(
                    session_factory=runtime.session_factory,
                    qdrant_store=runtime.qdrant_store,
                    embedding_client=runtime.embedding_client,
                )
                startup_event["seeded_documents"] = seeded_count

        yield
    finally:
        primary = sys.exception()
        try:
            with wide_event_scope("app_shutdown", logger) as shutdown_event:
                telemetry = getattr(app.state, "telemetry", None)
                extra_cleanups = []
                if outbox_dispatch_retry is not None:

                    async def stop_outbox_dispatch_retry() -> None:
                        outbox_dispatch_retry.cancel()
                        await asyncio.gather(
                            outbox_dispatch_retry, return_exceptions=True
                        )

                    extra_cleanups.append(stop_outbox_dispatch_retry)

                if outbox_dispatch is not None:
                    extra_cleanups.append(outbox_dispatch.stop)

                def mark_runtime_closed() -> None:
                    shutdown_event["redis_closed"] = True
                    shutdown_event["qdrant_closed"] = True
                    shutdown_event["engine_disposed"] = True

                def mark_telemetry_shutdown() -> None:
                    shutdown_event["telemetry_shutdown"] = True

                cleanup = await teardown_resources(
                    runtime=runtime,
                    telemetry=telemetry,
                    primary=primary,
                    close_runtime_fn=close_runtime,
                    extra_async_cleanups=extra_cleanups,
                    on_runtime_closed=mark_runtime_closed,
                    on_telemetry_shutdown=mark_telemetry_shutdown,
                )
                if cleanup.failures:
                    failure = cleanup.failures[0]
                    shutdown_event["outcome"] = "error"
                    shutdown_event["error_type"] = type(failure).__name__
                    shutdown_event["error_message"] = str(failure)
        finally:
            _clear_lifespan_state(app)


class ConfiguredCORSMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.origins: tuple[str, ...] | None = None
        self.cors: CORSMiddleware | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        origins = scope["app"].state.settings.auth.allowed_origins
        if self.cors is None or self.origins != origins:
            self.origins = origins
            self.cors = CORSMiddleware(
                self.app,
                allow_origins=list(origins),
                allow_credentials=True,
                allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                allow_headers=["Content-Type", "X-Request-ID"],
            )
        await self.cors(scope, receive, send)


def create_app(app_settings: Settings | None = None) -> FastAPI:
    title = app_settings.app.app_name if app_settings is not None else "EvidentRAG"

    @asynccontextmanager
    async def _configured_lifespan(application: FastAPI):
        async with lifespan(application, default_settings=app_settings):
            yield

    application = FastAPI(
        title=title,
        lifespan=_configured_lifespan if app_settings is not None else lifespan,
    )
    application.add_exception_handler(HTTPException, http_exception_handler)
    application.add_exception_handler(
        RequestValidationError, validation_exception_handler
    )
    application.add_exception_handler(Exception, unhandled_exception_handler)
    application.add_middleware(ConfiguredCORSMiddleware)
    application.add_middleware(RequestObservabilityMiddleware)
    application.include_router(health_router)
    application.include_router(auth_router)
    application.include_router(documents_router)
    application.include_router(models_router)
    application.include_router(sentence_traces_router)
    application.include_router(threads_router)
    if app_settings is not None:
        configure_logging(app_settings)
        mount_frontend(application, app_settings)
        application.state.settings = app_settings
        application.state.telemetry = configure_telemetry(application, app_settings)
    return application


app = create_app()
