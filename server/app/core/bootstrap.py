from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from traceback import format_exception
from types import TracebackType
from typing import Self

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.core.config import Settings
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
