from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from time import perf_counter
from traceback import format_exception
from types import TracebackType
from typing import Self

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.core.config import Settings
from app.core.logging import reset_wide_event, set_wide_event
from app.core.telemetry import TelemetryRuntime
from app.infrastructure.ai.scheduler import AIRequestScheduler
from app.infrastructure.db.session import create_engine, create_session_factory
from app.infrastructure.embeddings.embedding import EmbeddingClient
from app.infrastructure.llm.llm import LLMClient
from app.infrastructure.qdrant.client import QdrantStore
from app.infrastructure.reranker.reranker import RerankClient


class CleanupStack:
    """Run every cleanup, keeping the primary failure and annotating later ones."""

    def __init__(self, primary: BaseException | None = None) -> None:
        self._callbacks: list[Callable[[], Awaitable[None]]] = []
        self._primary = primary
        self.failures: list[BaseException] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        primary = exc if exc is not None else self._primary
        for callback in reversed(self._callbacks):
            try:
                await callback()
            except BaseException as error:  # noqa: BLE001 - cancellation must not skip cleanup
                self.failures.append(error)
                if primary is None:
                    primary = error
                elif primary is not error:
                    primary.add_note(
                        "Additional cleanup failure:\n"
                        + "".join(format_exception(error, chain=False))
                    )
        if exc is None and self._primary is None and primary is not None:
            raise primary

    def callback(self, callback: Callable[[], object]) -> None:
        async def run() -> None:
            callback()

        self._callbacks.append(run)

    def push_async_callback(self, callback: Callable[[], Awaitable[object]]) -> None:
        async def run() -> None:
            await callback()

        self._callbacks.append(run)

    def pop_all(self) -> None:
        self._callbacks.clear()


@dataclass
class Runtime:
    engine: AsyncEngine
    session_factory: async_sessionmaker
    qdrant_store: QdrantStore
    redis: Redis
    scheduler: AIRequestScheduler
    embedding_client: EmbeddingClient
    llm_client: LLMClient
    rerank_client: RerankClient


async def create_runtime(
    settings: Settings, telemetry: TelemetryRuntime | None = None
) -> Runtime:
    async with CleanupStack() as cleanup:
        engine = create_engine(settings.db)
        cleanup.push_async_callback(engine.dispose)
        if telemetry is not None:
            telemetry.instrument_sqlalchemy(engine)
        session_factory = create_session_factory(engine)
        qdrant_store = QdrantStore(settings.qdrant)
        cleanup.push_async_callback(qdrant_store.close)
        redis = Redis.from_url(settings.redis.url)
        cleanup.push_async_callback(redis.aclose)
        scheduler = AIRequestScheduler(redis, settings.rate_limits)
        embedding_client = EmbeddingClient(settings.embeddings, scheduler=scheduler)
        cleanup.callback(embedding_client.close)
        llm_client = LLMClient(settings.llm, scheduler=scheduler)
        cleanup.push_async_callback(llm_client.close)
        rerank_client = RerankClient(settings.reranker, scheduler=scheduler)
        cleanup.push_async_callback(rerank_client.close)
        runtime = Runtime(
            engine=engine,
            session_factory=session_factory,
            qdrant_store=qdrant_store,
            redis=redis,
            scheduler=scheduler,
            embedding_client=embedding_client,
            llm_client=llm_client,
            rerank_client=rerank_client,
        )
        cleanup.pop_all()
        return runtime


async def close_runtime(runtime: Runtime) -> None:
    async with CleanupStack() as cleanup:
        cleanup.push_async_callback(runtime.engine.dispose)
        cleanup.push_async_callback(runtime.qdrant_store.close)
        cleanup.push_async_callback(runtime.redis.aclose)
        cleanup.callback(runtime.embedding_client.close)
        cleanup.push_async_callback(runtime.llm_client.close)
        cleanup.push_async_callback(runtime.rerank_client.close)


def startup_configuration_fields(
    settings: Settings, *, include_evidence_collection: bool = False
) -> dict[str, object]:
    config: dict[str, object] = {
        "otel_enabled": settings.otel.enabled,
        "otel_protocol": settings.otel.exporter_otlp_protocol,
        "generation_model": settings.llm.generation_model,
        "utility_model": settings.llm.utility_model,
        "embedding_model": settings.embeddings.model,
        "reranker_model": settings.reranker.model,
    }
    if include_evidence_collection:
        config["evidence_collection"] = settings.qdrant.evidence_collection
    return config


@contextmanager
def wide_event_scope(
    event_name: str,
    logger: logging.Logger,
    *,
    initial_fields: Mapping[str, object] | None = None,
    bind_context: bool = False,
) -> Iterator[dict[str, object]]:
    started_at = perf_counter()
    wide_event: dict[str, object] = {"event": event_name, **(initial_fields or {})}
    token = set_wide_event(wide_event) if bind_context else None
    try:
        yield wide_event
        wide_event.setdefault("outcome", "success")
    except BaseException as exc:
        wide_event["outcome"] = "error"
        wide_event["error_type"] = type(exc).__name__
        wide_event["error_message"] = str(exc)
        raise
    finally:
        wide_event["duration_ms"] = round((perf_counter() - started_at) * 1000, 2)
        log = logger.error if wide_event.get("outcome") == "error" else logger.info
        try:
            log(event_name, extra={"wide_event": wide_event})
        finally:
            if token is not None:
                reset_wide_event(token)


async def load_model_catalog(
    llm_client: LLMClient,
    wide_event: dict[str, object],
    *,
    set_empty_on_error: bool = False,
) -> list[dict[str, object]]:
    set_model_catalog = getattr(llm_client, "set_model_catalog", None)
    try:
        model_catalog = await llm_client.list_models()
    except Exception as exc:  # noqa: BLE001 - startup tolerates unavailable model catalog
        wide_event["model_catalog"] = {
            "outcome": "degraded",
            "error_type": type(exc).__name__,
            "error_message": str(exc),
        }
        if set_empty_on_error and callable(set_model_catalog):
            set_model_catalog([])
        return []
    if callable(set_model_catalog):
        set_model_catalog(model_catalog)
    return model_catalog


async def teardown_resources(
    *,
    runtime: Runtime | None = None,
    telemetry: TelemetryRuntime | None = None,
    primary: BaseException | None = None,
    close_runtime_fn: Callable[[Runtime], Awaitable[None]] = close_runtime,
    extra_async_cleanups: Sequence[Callable[[], Awaitable[object]]] = (),
    on_runtime_closed: Callable[[], None] | None = None,
    on_telemetry_shutdown: Callable[[], None] | None = None,
) -> CleanupStack:
    async with CleanupStack(primary) as cleanup:
        if telemetry is not None:

            def shutdown_telemetry() -> None:
                telemetry.shutdown()
                if on_telemetry_shutdown is not None:
                    on_telemetry_shutdown()

            cleanup.callback(shutdown_telemetry)
        if runtime is not None:

            async def shutdown_runtime() -> None:
                await close_runtime_fn(runtime)
                if on_runtime_closed is not None:
                    on_runtime_closed()

            cleanup.push_async_callback(shutdown_runtime)
        for callback in extra_async_cleanups:
            cleanup.push_async_callback(callback)
    return cleanup
