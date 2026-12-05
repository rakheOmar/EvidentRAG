from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from google.genai.errors import ClientError

from app.seed.seed_demo_data import (
    EXPECTED_THREAD_SCHEMA_TABLES,
    _embed_batch,
    _validate_seed_schema,
    run_seed_demo_data,
    seed_demo_data,
)
from tests.support.settings import build_runtime_settings


class _FakeResult:
    def __init__(self, value) -> None:
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeSession:
    def __init__(self) -> None:
        self.documents = []
        self.evidence = []
        self.committed = False
        self.rolled_back = False
        self.executed_statements = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def execute(self, statement):
        self.executed_statements.append(statement)
        return _FakeResult(None)

    def add(self, item) -> None:
        self.documents.append(item)

    def add_all(self, items) -> None:
        self.evidence.extend(items)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class _FakeSessionFactory:
    def __init__(self, session: _FakeSession, bind: object | None = None) -> None:
        self._session = session
        self.kw = {"bind": bind} if bind is not None else {}

    def __call__(self) -> _FakeSession:
        return self._session


class _FakeConnection:
    def __init__(self) -> None:
        self.callbacks: list[object] = []

    async def run_sync(self, callback) -> None:
        self.callbacks.append(callback)


class _FakeBeginContext:
    def __init__(self, connection: _FakeConnection) -> None:
        self._connection = connection

    async def __aenter__(self) -> _FakeConnection:
        return self._connection

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _FakeEngine:
    def __init__(self) -> None:
        self.connection = _FakeConnection()
        self.disposed = False

    def begin(self) -> _FakeBeginContext:
        return _FakeBeginContext(self.connection)

    async def dispose(self) -> None:
        self.disposed = True


class _FakeEmbeddingClient:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        return [
            [float(index), float(index) + 0.1] for index, _ in enumerate(texts, start=1)
        ]


class _FailingEmbeddingClient:
    async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("embedding failed")


class _BadChunkEmbeddingClient:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        if any(text == "bad" for text in texts):
            raise ClientError(400, {"error": {"message": "bad chunk"}})
        return [
            [float(index), float(index) + 0.1] for index, _ in enumerate(texts, start=1)
        ]


@pytest.mark.asyncio
async def test_embed_batch_propagates_non_400_google_error() -> None:
    class _UnauthorizedEmbeddingClient:
        async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
            raise ClientError(403, {"error": {"message": "forbidden"}})

    with pytest.raises(ClientError) as exc:
        await _embed_batch(
            _UnauthorizedEmbeddingClient(),  # type: ignore[reportArgumentType]
            ["text"],
            ["locator"],
        )
    assert exc.value.code == 403


class _FakeQdrantStore:
    def __init__(self) -> None:
        self.points: list[Any] | None = None
        self.reset_called = False
        self.closed = False

    async def reset_collection(self) -> None:
        self.reset_called = True

    async def upsert_points(self, points) -> None:
        self.points = points

    async def close(self) -> None:
        self.closed = True


class _SeedEntrypointEngine:
    def __init__(self, lifecycle: list[str]) -> None:
        self.lifecycle = lifecycle
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True
        self.lifecycle.append("engine_disposed")


class _SeedEntrypointRedis:
    def __init__(self, lifecycle: list[str]) -> None:
        self.lifecycle = lifecycle
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True
        self.lifecycle.append("redis_closed")


class _SeedEntrypointQdrant:
    def __init__(self, lifecycle: list[str], settings: object) -> None:
        self.lifecycle = lifecycle
        self.settings = settings
        self.closed = False

    async def close(self) -> None:
        self.closed = True
        self.lifecycle.append("qdrant_closed")


class _SeedEntrypointEmbedding:
    def __init__(self, settings: object, scheduler: object) -> None:
        self.settings = settings
        self.scheduler = scheduler
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_validate_seed_schema_matches_thread_message_model() -> None:
    _validate_seed_schema()


def test_validate_seed_schema_tracks_expected_thread_message_tables() -> None:
    assert EXPECTED_THREAD_SCHEMA_TABLES == {
        "documents",
        "evidence",
        "threads",
        "messages",
        "answers",
        "segments",
        "message_evidence_candidates",
    }


@pytest.mark.asyncio
async def test_seed_demo_data_loads_demo_document(tmp_path: Path) -> None:
    seed_dir = tmp_path / "demo-corpus"
    seed_dir.mkdir()
    artifact_path = seed_dir / "attention-is-all-you-need.json"
    artifact_path.write_text(
        json.dumps(
            {
                "document": {
                    "title": "Attention Is All You Need",
                    "slug": "attention-is-all-you-need",
                    "source_path": "corpus/attention-is-all-you-need.pdf",
                    "source_type": "pdf",
                    "content_hash": "doc-hash",
                    "page_count": 15,
                    "metadata": {},
                },
                "evidence": [
                    {
                        "locator": "attention-is-all-you-need-p1-c0",
                        "content": "Transformers rely on attention.",
                        "content_hash": "chunk-1",
                        "context_header": "Passage from Attention Is All You Need, page 1.",
                        "page": 1,
                        "chunk_index": 0,
                        "token_count": 4,
                        "metadata": {},
                    },
                    {
                        "locator": "attention-is-all-you-need-p2-c1",
                        "content": "The decoder attends to encoder outputs.",
                        "content_hash": "chunk-2",
                        "context_header": "Passage from Attention Is All You Need, page 2.",
                        "page": 2,
                        "chunk_index": 1,
                        "token_count": 6,
                        "metadata": {},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    session = _FakeSession()
    engine = _FakeEngine()
    session_factory = _FakeSessionFactory(session, bind=engine)
    embedding_client = _FakeEmbeddingClient()
    qdrant_store = _FakeQdrantStore()

    seeded_count = await seed_demo_data(
        session_factory=session_factory,  # type: ignore[reportArgumentType]
        qdrant_store=qdrant_store,  # type: ignore[reportArgumentType]
        embedding_client=embedding_client,  # type: ignore[reportArgumentType]
        seed_dir=seed_dir,
    )

    assert seeded_count == 1
    assert qdrant_store.reset_called is True
    assert len(engine.connection.callbacks) == 2
    assert session.committed is True
    assert session.rolled_back is False
    assert len(session.documents) == 2  # Source plus its Document Version
    assert len(session.evidence) == 2
    assert qdrant_store.points is not None
    assert len(qdrant_store.points) == 2
    assert embedding_client.calls == [
        [
            "Transformers rely on attention.",
            "The decoder attends to encoder outputs.",
        ]
    ]

    document = session.documents[1]
    assert document.title == "Attention Is All You Need"
    assert document.slug == "attention-is-all-you-need"
    assert document.source_path == "corpus/attention-is-all-you-need.pdf"

    first_evidence = session.evidence[0]
    second_evidence = session.evidence[1]
    assert first_evidence.document_id == document.id
    assert second_evidence.document_id == document.id

    assert len(qdrant_store.points) == 2
    first_point = qdrant_store.points[0]
    assert uuid.UUID(str(first_point.id)) == first_evidence.id
    assert "sparse" in first_point.vector
    assert first_point.vector["dense"] == [1.0, 1.1]
    assert hasattr(first_point.vector["sparse"], "indices")
    assert hasattr(first_point.vector["sparse"], "values")
    assert first_point.payload == {
        "evidence_id": str(first_evidence.id),
        "document_id": str(document.id),
        "document_title": "Attention Is All You Need",
        "document_slug": "attention-is-all-you-need",
        "locator": "attention-is-all-you-need-p1-c0",
        "page": 1,
        "chunk_index": 0,
        "context_header": "Passage from Attention Is All You Need, page 1.",
        "source_id": str(document.source_id),
        "owner_id": "demo-owner",
        "eligible": True,
    }


@pytest.mark.asyncio
async def test_seed_demo_data_rebuilds_sql_schema_before_reseeding(
    tmp_path: Path,
) -> None:
    seed_dir = tmp_path / "demo-corpus"
    seed_dir.mkdir()
    (seed_dir / "attention-is-all-you-need.json").write_text(
        json.dumps(
            {
                "document": {
                    "title": "Attention Is All You Need",
                    "slug": "attention-is-all-you-need",
                    "source_path": "corpus/attention-is-all-you-need.pdf",
                    "source_type": "pdf",
                    "content_hash": "doc-hash",
                    "page_count": 15,
                    "metadata": {},
                },
                "evidence": [
                    {
                        "locator": "attention-is-all-you-need-p1-c0",
                        "content": "Transformers rely on attention.",
                        "content_hash": "chunk-1",
                        "context_header": "Passage from Attention Is All You Need, page 1.",
                        "page": 1,
                        "chunk_index": 0,
                        "token_count": 4,
                        "metadata": {},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    session = _FakeSession()
    engine = _FakeEngine()
    session_factory = _FakeSessionFactory(session, bind=engine)
    embedding_client = _FakeEmbeddingClient()
    qdrant_store = _FakeQdrantStore()

    seeded_count = await seed_demo_data(
        session_factory=session_factory,  # type: ignore[reportArgumentType]
        qdrant_store=qdrant_store,  # type: ignore[reportArgumentType]
        embedding_client=embedding_client,  # type: ignore[reportArgumentType]
        seed_dir=seed_dir,
    )

    assert seeded_count == 1
    assert session.executed_statements == []
    assert len(engine.connection.callbacks) == 2
    assert qdrant_store.reset_called is True
    assert len(session.documents) == 2  # Source plus its Document Version
    assert len(session.evidence) == 1
    assert embedding_client.calls == [["Transformers rely on attention."]]
    assert qdrant_store.points is not None


@pytest.mark.asyncio
async def test_seed_demo_data_rolls_back_when_embedding_fails(tmp_path: Path) -> None:
    seed_dir = tmp_path / "demo-corpus"
    seed_dir.mkdir()
    (seed_dir / "attention-is-all-you-need.json").write_text(
        json.dumps(
            {
                "document": {
                    "title": "Attention Is All You Need",
                    "slug": "attention-is-all-you-need",
                    "source_path": "corpus/attention-is-all-you-need.pdf",
                    "source_type": "pdf",
                    "content_hash": "doc-hash",
                    "page_count": 15,
                    "metadata": {},
                },
                "evidence": [
                    {
                        "locator": "attention-is-all-you-need-p1-c0",
                        "content": "Transformers rely on attention.",
                        "content_hash": "chunk-1",
                        "context_header": "Passage from Attention Is All You Need, page 1.",
                        "page": 1,
                        "chunk_index": 0,
                        "token_count": 4,
                        "metadata": {},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    session = _FakeSession()
    engine = _FakeEngine()
    session_factory = _FakeSessionFactory(session, bind=engine)
    qdrant_store = _FakeQdrantStore()

    with pytest.raises(RuntimeError, match="embedding failed"):
        await seed_demo_data(
            session_factory=session_factory,  # type: ignore[reportArgumentType]
            qdrant_store=qdrant_store,  # type: ignore[reportArgumentType]
            embedding_client=_FailingEmbeddingClient(),  # type: ignore[reportArgumentType]
            seed_dir=seed_dir,
        )

    assert session.committed is False
    assert session.rolled_back is True
    assert qdrant_store.points is None
    assert qdrant_store.reset_called is True
    assert session.executed_statements == []
    assert len(engine.connection.callbacks) == 2


@pytest.mark.asyncio
async def test_seed_demo_data_batches_embedding_requests(
    tmp_path: Path, monkeypatch
) -> None:
    seed_dir = tmp_path / "demo-corpus"
    seed_dir.mkdir()
    (seed_dir / "attention-is-all-you-need.json").write_text(
        json.dumps(
            {
                "document": {
                    "title": "Attention Is All You Need",
                    "slug": "attention-is-all-you-need",
                    "source_path": "corpus/attention-is-all-you-need.pdf",
                    "source_type": "pdf",
                    "content_hash": "doc-hash",
                    "page_count": 15,
                    "metadata": {},
                },
                "evidence": [
                    {
                        "locator": "attention-is-all-you-need-p1-c0",
                        "content": "first",
                        "content_hash": "chunk-1",
                        "context_header": "Passage from Attention Is All You Need, page 1.",
                        "page": 1,
                        "chunk_index": 0,
                        "token_count": 1,
                        "metadata": {},
                    },
                    {
                        "locator": "attention-is-all-you-need-p1-c1",
                        "content": "second",
                        "content_hash": "chunk-2",
                        "context_header": "Passage from Attention Is All You Need, page 1.",
                        "page": 1,
                        "chunk_index": 1,
                        "token_count": 1,
                        "metadata": {},
                    },
                    {
                        "locator": "attention-is-all-you-need-p1-c2",
                        "content": "third",
                        "content_hash": "chunk-3",
                        "context_header": "Passage from Attention Is All You Need, page 1.",
                        "page": 1,
                        "chunk_index": 2,
                        "token_count": 1,
                        "metadata": {},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("app.seed.seed_demo_data.EMBEDDING_BATCH_SIZE", 2)

    session = _FakeSession()
    engine = _FakeEngine()
    session_factory = _FakeSessionFactory(session, bind=engine)
    embedding_client = _FakeEmbeddingClient()
    qdrant_store = _FakeQdrantStore()

    seeded_count = await seed_demo_data(
        session_factory=session_factory,  # type: ignore[reportArgumentType]
        qdrant_store=qdrant_store,  # type: ignore[reportArgumentType]
        embedding_client=embedding_client,  # type: ignore[reportArgumentType]
        seed_dir=seed_dir,
    )

    assert seeded_count == 1
    assert embedding_client.calls == [["first", "second"], ["third"]]
    assert qdrant_store.points is not None
    assert len(qdrant_store.points) == 3
    for point in qdrant_store.points:
        assert "dense" in point.vector
        assert "sparse" in point.vector
        assert hasattr(point.vector["sparse"], "indices")
        assert hasattr(point.vector["sparse"], "values")
    assert [point.vector["dense"] for point in qdrant_store.points] == [
        [1.0, 1.1],
        [2.0, 2.1],
        [1.0, 1.1],
    ]


@pytest.mark.asyncio
async def test_seed_demo_data_skips_bad_evidence_chunk_on_400(
    tmp_path: Path, monkeypatch
) -> None:
    seed_dir = tmp_path / "demo-corpus"
    seed_dir.mkdir()
    (seed_dir / "attention-is-all-you-need.json").write_text(
        json.dumps(
            {
                "document": {
                    "title": "Attention Is All You Need",
                    "slug": "attention-is-all-you-need",
                    "source_path": "corpus/attention-is-all-you-need.pdf",
                    "source_type": "pdf",
                    "content_hash": "doc-hash",
                    "page_count": 15,
                    "metadata": {},
                },
                "evidence": [
                    {
                        "locator": "attention-is-all-you-need-p1-c0",
                        "content": "good-1",
                        "content_hash": "chunk-1",
                        "context_header": "Passage from Attention Is All You Need, page 1.",
                        "page": 1,
                        "chunk_index": 0,
                        "token_count": 1,
                        "metadata": {},
                    },
                    {
                        "locator": "attention-is-all-you-need-p1-c1",
                        "content": "bad",
                        "content_hash": "chunk-2",
                        "context_header": "Passage from Attention Is All You Need, page 1.",
                        "page": 1,
                        "chunk_index": 1,
                        "token_count": 1,
                        "metadata": {},
                    },
                    {
                        "locator": "attention-is-all-you-need-p1-c2",
                        "content": "good-2",
                        "content_hash": "chunk-3",
                        "context_header": "Passage from Attention Is All You Need, page 1.",
                        "page": 1,
                        "chunk_index": 2,
                        "token_count": 1,
                        "metadata": {},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("app.seed.seed_demo_data.EMBEDDING_BATCH_SIZE", 3)

    session = _FakeSession()
    engine = _FakeEngine()
    session_factory = _FakeSessionFactory(session, bind=engine)
    embedding_client = _BadChunkEmbeddingClient()
    qdrant_store = _FakeQdrantStore()

    seeded_count = await seed_demo_data(
        session_factory=session_factory,  # type: ignore[reportArgumentType]
        qdrant_store=qdrant_store,  # type: ignore[reportArgumentType]
        embedding_client=embedding_client,  # type: ignore[reportArgumentType]
        seed_dir=seed_dir,
    )

    assert seeded_count == 1
    assert embedding_client.calls == [
        ["good-1", "bad", "good-2"],
        ["good-1"],
        ["bad", "good-2"],
        ["bad"],
        ["good-2"],
    ]
    assert [row.locator for row in session.evidence] == [
        "attention-is-all-you-need-p1-c0",
        "attention-is-all-you-need-p1-c2",
    ]
    assert qdrant_store.points is not None
    assert len(qdrant_store.points) == 2


@pytest.mark.asyncio
async def test_run_seed_demo_data_uses_runtime_dependencies(
    monkeypatch, tmp_path: Path
) -> None:
    seed_dir = tmp_path / "demo-corpus"
    settings = build_runtime_settings()
    lifecycle: list[str] = []
    engine = _SeedEntrypointEngine(lifecycle)
    session_factory = object()
    redis = _SeedEntrypointRedis(lifecycle)
    qdrant_store = _SeedEntrypointQdrant(lifecycle, settings.qdrant)
    embedding_client: _SeedEntrypointEmbedding | None = None
    captured: dict[str, Any] = {}

    monkeypatch.setattr("app.seed.seed_demo_data.get_settings", lambda: settings)
    monkeypatch.setattr(
        "app.seed.seed_demo_data.configure_logging",
        lambda actual_settings: captured.setdefault("logged_settings", actual_settings),
    )

    def create_seed_engine(actual_settings: object) -> _SeedEntrypointEngine:
        captured["db_settings"] = actual_settings
        return engine

    def create_seed_session_factory(actual_engine: object) -> object:
        captured["session_engine"] = actual_engine
        return session_factory

    def create_seed_qdrant(actual_settings: object) -> _SeedEntrypointQdrant:
        captured["qdrant_settings"] = actual_settings
        return qdrant_store

    def create_seed_redis(actual_url: str) -> _SeedEntrypointRedis:
        captured["redis_url"] = actual_url
        return redis

    monkeypatch.setattr("app.seed.seed_demo_data.create_engine", create_seed_engine)
    monkeypatch.setattr(
        "app.seed.seed_demo_data.create_session_factory",
        create_seed_session_factory,
    )
    monkeypatch.setattr("app.seed.seed_demo_data.QdrantStore", create_seed_qdrant)

    def create_embedding_client(
        actual_settings: object, *, scheduler: object
    ) -> _SeedEntrypointEmbedding:
        nonlocal embedding_client
        embedding_client = _SeedEntrypointEmbedding(actual_settings, scheduler)
        return embedding_client

    monkeypatch.setattr(
        "app.seed.seed_demo_data.EmbeddingClient", create_embedding_client
    )
    monkeypatch.setattr("app.seed.seed_demo_data.Redis.from_url", create_seed_redis)

    async def fake_seed_demo_data(**kwargs):
        captured["seed_kwargs"] = kwargs
        return 4

    monkeypatch.setattr("app.seed.seed_demo_data.seed_demo_data", fake_seed_demo_data)

    seeded_count = await run_seed_demo_data(seed_dir=seed_dir)

    assert seeded_count == 4
    assert captured["logged_settings"] is settings
    assert captured["db_settings"] is settings.db
    assert captured["session_engine"] is engine
    assert captured["qdrant_settings"] is settings.qdrant
    assert captured["redis_url"] == settings.redis.url
    assert qdrant_store.settings is settings.qdrant
    assert embedding_client is not None
    assert embedding_client.settings is settings.embeddings
    assert embedding_client.scheduler is not None
    assert embedding_client.closed is True
    assert captured["seed_kwargs"] == {
        "session_factory": session_factory,
        "qdrant_store": qdrant_store,
        "embedding_client": embedding_client,
        "seed_dir": seed_dir,
    }
    assert qdrant_store.closed is True
    assert redis.closed is True
    assert engine.disposed is True
    assert lifecycle == [
        "redis_closed",
        "qdrant_closed",
        "engine_disposed",
    ]
