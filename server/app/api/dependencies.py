from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from typing import Annotated, Protocol, cast

from fastapi import Depends, HTTPException, Request, status
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.telemetry import TelemetryRuntime
from app.infrastructure.db.models import LocalSession
from app.infrastructure.embeddings.embedding import EmbeddingClient
from app.infrastructure.llm.context_manager import ContextManager
from app.infrastructure.llm.llm import LLMClient
from app.infrastructure.qdrant.client import QdrantStore
from app.infrastructure.reranker.reranker import RerankClient
from app.infrastructure.storage.local import LocalDocumentStorage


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
    document_storage: LocalDocumentStorage
    telemetry: TelemetryRuntime | None


def session_token_hash(token: str, secret: str) -> str:
    return hmac.new(secret.encode(), token.encode(), hashlib.sha256).hexdigest()


def require_allowed_origin(request: Request, settings: Settings) -> None:
    origin = request.headers.get("origin")
    if origin is None or origin not in settings.auth.allowed_origins:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Origin is not allowed"
        )


async def get_owner_id(request: Request, session_factory: SessionFactoryDep) -> str:
    """Resolve the owner only from a live, server-side authenticated session."""
    settings = get_app_state(request).settings
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        require_allowed_origin(request, settings)
    token = request.cookies.get("evidentrag_session")
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required"
        )
    token_hash = session_token_hash(token, settings.auth.session_secret)
    async with session_factory() as session:
        local_session = await session.scalar(
            select(LocalSession).where(
                LocalSession.token_hash == token_hash,
                LocalSession.expires_at > datetime.now(UTC),
            )
        )
        if local_session is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )
        return str(local_session.user_id)


def get_app_state(request: Request) -> AppState:
    return cast(AppState, request.app.state)


def get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    return get_app_state(request).session_factory


def get_qdrant_store(request: Request) -> QdrantStore:
    return get_app_state(request).qdrant_store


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
DocumentStorageDep = Annotated[LocalDocumentStorage, Depends(get_document_storage)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
RedisDep = Annotated[Redis, Depends(get_redis)]
EmbeddingClientDep = Annotated[EmbeddingClient | None, Depends(get_embedding_client)]
ContextManagerDep = Annotated[ContextManager | None, Depends(get_context_manager)]
