import asyncio
from types import SimpleNamespace
from typing import cast

import httpx
import pytest

from app.core import bootstrap
from app.core.config import LLMSettings, RerankerSettings, Settings
from app.infrastructure.llm.llm import LLMClient
from app.infrastructure.reranker.reranker import RerankClient


@pytest.mark.parametrize(
    ("client_type", "settings"),
    [
        (LLMClient, LLMSettings("http://localhost", None, "generation", "utility")),
        (RerankClient, RerankerSettings("http://localhost", None, "model")),
    ],
)
async def test_http_client_ownership(client_type, settings):
    owned = client_type(settings)
    internal = owned._client
    await owned.close()
    assert internal.is_closed

    external = httpx.AsyncClient()
    try:
        injected = client_type(settings, client=external)
        await injected.close()
        assert not external.is_closed
    finally:
        await external.aclose()


@pytest.mark.parametrize("primary", [RuntimeError("startup"), asyncio.CancelledError()])
async def test_rerank_construction_failure_closes_llm_and_preserves_primary(
    monkeypatch, primary
):
    events = []

    async def close(name):
        events.append(name)
        if name == "llm":
            raise RuntimeError("llm cleanup")

    engine = SimpleNamespace(dispose=lambda: close("engine"))
    qdrant = SimpleNamespace(close=lambda: close("qdrant"))
    redis = SimpleNamespace(aclose=lambda: close("redis"))
    embedding = SimpleNamespace(close=lambda: events.append("embedding"))
    llm = SimpleNamespace(close=lambda: close("llm"))
    settings = SimpleNamespace(
        db=None,
        qdrant=None,
        redis=SimpleNamespace(url="redis://test"),
        rate_limits=None,
        embeddings=None,
        llm=None,
        reranker=None,
    )
    monkeypatch.setattr(bootstrap, "create_engine", lambda _: engine)
    monkeypatch.setattr(bootstrap, "create_session_factory", lambda _: None)
    monkeypatch.setattr(bootstrap, "QdrantStore", lambda _: qdrant)
    monkeypatch.setattr(bootstrap.Redis, "from_url", lambda _: redis)
    monkeypatch.setattr(bootstrap, "AIRequestScheduler", lambda *_: None)
    monkeypatch.setattr(bootstrap, "EmbeddingClient", lambda *_, **__: embedding)
    monkeypatch.setattr(bootstrap, "LLMClient", lambda *_, **__: llm)

    def fail(*_, **__):
        raise primary

    monkeypatch.setattr(bootstrap, "RerankClient", fail)
    with pytest.raises(type(primary)) as caught:
        await bootstrap.create_runtime(cast(Settings, settings))
    assert caught.value is primary
    assert "llm cleanup" in "\n".join(primary.__notes__)
    assert events == ["llm", "embedding", "redis", "qdrant", "engine"]


async def test_runtime_cleanup_reverse_order_after_client_failure():
    events = []

    async def close(name):
        events.append(name)
        if name == "rerank":
            raise asyncio.CancelledError("cancelled")

    runtime = SimpleNamespace(
        rerank_client=SimpleNamespace(close=lambda: close("rerank")),
        llm_client=SimpleNamespace(close=lambda: close("llm")),
        embedding_client=SimpleNamespace(close=lambda: events.append("embedding")),
        redis=SimpleNamespace(aclose=lambda: close("redis")),
        qdrant_store=SimpleNamespace(close=lambda: close("qdrant")),
        engine=SimpleNamespace(dispose=lambda: close("engine")),
    )
    with pytest.raises(asyncio.CancelledError):
        await bootstrap.close_runtime(cast(bootstrap.Runtime, runtime))
    assert events == ["rerank", "llm", "embedding", "redis", "qdrant", "engine"]
