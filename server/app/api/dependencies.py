from __future__ import annotations

from typing import Annotated, Protocol, cast

from arq.connections import ArqRedis
from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.telemetry import TelemetryRuntime
from app.infrastructure.embeddings.embedding import EmbeddingClient
from app.infrastructure.llm.context_manager import ContextManager
from app.infrastructure.llm.llm import LLMClient
from app.infrastructure.qdrant.client import QdrantStore
from app.infrastructure.reranker.reranker import RerankClient
from app.infrastructure.storage.local import LocalDocumentStorage

DEMO_OWNER_ID = "demo-owner"


class AppState(Protocol):
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    qdrant_store: QdrantStore
    embedding_client: EmbeddingClient | None
    llm_client: LLMClient | None
    context_manager: ContextManager | None
    model_catalog: list[object]
    rerank_client: RerankClient | None
    redis: Redis
    job_queue: ArqRedis | None
    document_storage: LocalDocumentStorage
    telemetry: TelemetryRuntime | None


def get_owner_id() -> str:
    """Resolve the trusted owner identity for API ownership checks."""
    return DEMO_OWNER_ID


def get_app_state(request: Request) -> AppState:
    return cast(AppState, request.app.state)


def get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    return get_app_state(request).session_factory


def get_qdrant_store(request: Request) -> QdrantStore:
    return get_app_state(request).qdrant_store


def get_job_queue(request: Request) -> ArqRedis | None:
    return getattr(request.app.state, "job_queue", None)


def get_document_storage(request: Request) -> LocalDocumentStorage:
    return get_app_state(request).document_storage


def get_settings(request: Request) -> Settings:
    return get_app_state(request).settings


def get_engine(request: Request) -> AsyncEngine:
    return get_app_state(request).engine


def get_redis(request: Request) -> Redis:
    return get_app_state(request).redis


def get_llm_client(request: Request) -> LLMClient | None:
    return getattr(request.app.state, "llm_client", None)


def get_embedding_client(request: Request) -> EmbeddingClient | None:
    return getattr(request.app.state, "embedding_client", None)


def get_context_manager(request: Request) -> ContextManager | None:
    return getattr(request.app.state, "context_manager", None)


AppStateDep = Annotated[AppState, Depends(get_app_state)]
SessionFactoryDep = Annotated[
    async_sessionmaker[AsyncSession], Depends(get_session_factory)
]
QdrantStoreDep = Annotated[QdrantStore, Depends(get_qdrant_store)]
JobQueueDep = Annotated[ArqRedis | None, Depends(get_job_queue)]
DocumentStorageDep = Annotated[LocalDocumentStorage, Depends(get_document_storage)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
RedisDep = Annotated[Redis, Depends(get_redis)]
EmbeddingClientDep = Annotated[EmbeddingClient | None, Depends(get_embedding_client)]
ContextManagerDep = Annotated[ContextManager | None, Depends(get_context_manager)]
