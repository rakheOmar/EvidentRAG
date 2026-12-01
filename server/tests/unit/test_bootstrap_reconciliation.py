import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from app.core import bootstrap
from app.core.config import Settings


@pytest.mark.asyncio
async def test_create_runtime_closes_partial_resources_on_cancellation(monkeypatch):
    engine = SimpleNamespace(dispose=AsyncMock())
    qdrant = SimpleNamespace(close=AsyncMock())
    redis = SimpleNamespace(aclose=AsyncMock())
    embedding = SimpleNamespace(close=Mock())
    settings = SimpleNamespace(
        db=None,
        qdrant=None,
        redis=SimpleNamespace(url="redis://test"),
        rate_limits=None,
        embeddings=None,
        llm=None,
    )
    monkeypatch.setattr(bootstrap, "create_engine", lambda _: engine)
    monkeypatch.setattr(bootstrap, "create_session_factory", lambda _: None)
    monkeypatch.setattr(bootstrap, "QdrantStore", lambda _: qdrant)
    monkeypatch.setattr(bootstrap.Redis, "from_url", lambda _: redis)
    monkeypatch.setattr(bootstrap, "AIRequestScheduler", lambda *_: None)
    monkeypatch.setattr(bootstrap, "EmbeddingClient", lambda *_, **__: embedding)

    def cancel(*_, **__):
        raise asyncio.CancelledError()

    monkeypatch.setattr(bootstrap, "LLMClient", cancel)
    with pytest.raises(asyncio.CancelledError):
        await bootstrap.create_runtime(cast(Settings, settings))
    embedding.close.assert_called_once()
    redis.aclose.assert_awaited_once()
    qdrant.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing", ["rerank", "llm", "embedding", "redis", "qdrant", "engine"]
)
async def test_close_runtime_attempts_all_resources_after_failure(failing):
    error = RuntimeError(f"{failing} failed")
    embedding = SimpleNamespace(
        close=Mock(side_effect=error if failing == "embedding" else None)
    )
    redis = SimpleNamespace(
        aclose=AsyncMock(side_effect=error if failing == "redis" else None)
    )
    qdrant = SimpleNamespace(
        close=AsyncMock(side_effect=error if failing == "qdrant" else None)
    )
    engine = SimpleNamespace(
        dispose=AsyncMock(side_effect=error if failing == "engine" else None)
    )
    runtime = SimpleNamespace(
        rerank_client=SimpleNamespace(
            close=AsyncMock(side_effect=error if failing == "rerank" else None)
        ),
        llm_client=SimpleNamespace(
            close=AsyncMock(side_effect=error if failing == "llm" else None)
        ),
        embedding_client=embedding,
        redis=redis,
        qdrant_store=qdrant,
        engine=engine,
    )

    with pytest.raises(RuntimeError, match=f"{failing} failed"):
        await bootstrap.close_runtime(cast(bootstrap.Runtime, runtime))

    embedding.close.assert_called_once()
    runtime.rerank_client.close.assert_awaited_once()
    runtime.llm_client.close.assert_awaited_once()
    redis.aclose.assert_awaited_once()
    qdrant.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_runtime_continues_after_cancellation():
    embedding = SimpleNamespace(close=Mock())
    redis = SimpleNamespace(aclose=AsyncMock(side_effect=asyncio.CancelledError()))
    qdrant = SimpleNamespace(close=AsyncMock())
    engine = SimpleNamespace(dispose=AsyncMock())
    runtime = SimpleNamespace(
        rerank_client=SimpleNamespace(close=AsyncMock()),
        llm_client=SimpleNamespace(close=AsyncMock()),
        embedding_client=embedding,
        redis=redis,
        qdrant_store=qdrant,
        engine=engine,
    )

    with pytest.raises(asyncio.CancelledError):
        await bootstrap.close_runtime(cast(bootstrap.Runtime, runtime))

    qdrant.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "primary", [RuntimeError("startup failed"), asyncio.CancelledError("cancelled")]
)
async def test_partial_startup_keeps_primary_error_when_cleanup_fails(
    monkeypatch, primary
):
    engine = SimpleNamespace(
        dispose=AsyncMock(side_effect=RuntimeError("engine failed"))
    )
    qdrant = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("qdrant failed")))
    settings = SimpleNamespace(
        db=None, qdrant=None, redis=SimpleNamespace(url="redis://test")
    )
    monkeypatch.setattr(bootstrap, "create_engine", lambda _: engine)
    monkeypatch.setattr(bootstrap, "create_session_factory", lambda _: None)
    monkeypatch.setattr(bootstrap, "QdrantStore", lambda _: qdrant)

    def fail(*_args, **_kwargs):
        raise primary

    monkeypatch.setattr(bootstrap.Redis, "from_url", fail)
    with pytest.raises(type(primary)) as caught:
        await bootstrap.create_runtime(cast(Settings, settings))
    assert caught.value is primary
    notes = "\n".join(primary.__notes__)
    assert "qdrant failed" in notes and "engine failed" in notes
    qdrant.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first", [RuntimeError("embedding failed"), asyncio.CancelledError("cancelled")]
)
async def test_close_runtime_keeps_first_failure_and_reports_later_failures(first):
    runtime = SimpleNamespace(
        rerank_client=SimpleNamespace(close=AsyncMock()),
        llm_client=SimpleNamespace(close=AsyncMock()),
        embedding_client=SimpleNamespace(close=Mock(side_effect=first)),
        redis=SimpleNamespace(
            aclose=AsyncMock(side_effect=RuntimeError("redis failed"))
        ),
        qdrant_store=SimpleNamespace(
            close=AsyncMock(side_effect=RuntimeError("qdrant failed"))
        ),
        engine=SimpleNamespace(dispose=AsyncMock()),
    )
    with pytest.raises(type(first)) as caught:
        await bootstrap.close_runtime(cast(bootstrap.Runtime, runtime))
    assert caught.value is first
    notes = "\n".join(first.__notes__)
    assert "redis failed" in notes and "qdrant failed" in notes
    runtime.engine.dispose.assert_awaited_once()
