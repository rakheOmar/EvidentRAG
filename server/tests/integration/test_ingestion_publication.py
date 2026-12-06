from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from qdrant_client import AsyncQdrantClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.application.ingestion.pipeline as ingestion_pipeline
from app.api.routes.documents import router
from app.application.ingestion.pipeline import DocumentIngestionPipeline, ExtractedChunk
from app.core.config import QdrantSettings
from app.infrastructure.db.models import Base, Document, Evidence
from app.infrastructure.qdrant.client import QdrantStore
from app.infrastructure.storage.local import LocalDocumentStorage

pytestmark = pytest.mark.integration


async def _start_blocked_deletion(
    client, document_id: str, lock_waiting: asyncio.Event
):
    """Start a deletion once it is demonstrably blocked on the Source row lock."""
    lock_waiting.clear()
    deletion = asyncio.create_task(client.delete(f"/api/v1/documents/{document_id}"))
    await asyncio.wait_for(lock_waiting.wait(), timeout=10)
    assert not deletion.done(), "deletion must block on the in-flight Source lock"
    return deletion


@pytest_asyncio.fixture
async def publication_app(tmp_path, monkeypatch, request):
    url = os.getenv("PUBLICATION_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires a fresh isolated PUBLICATION_TEST_DATABASE_URL")
    options = (
        {"pool_size": 1, "max_overflow": 0, "pool_timeout": 0.3}
        if getattr(request, "param", False)
        else {}
    )
    engine = create_async_engine(url, **options)
    source_lock_waiting = asyncio.Event()

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _record_source_lock_attempt(
        conn, cursor, statement, parameters, context, executemany
    ) -> None:
        if "FOR UPDATE" in statement.upper():
            source_lock_waiting.set()

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    evidence_flush_started = asyncio.Event()
    release_evidence_flush = asyncio.Event()
    processing_commit_started = asyncio.Event()
    release_processing_commit = asyncio.Event()
    release_processing_commit.set()
    failure_commit_started = asyncio.Event()
    release_failure_commit = asyncio.Event()
    release_failure_commit.set()

    class PausableSession(AsyncSession):
        async def flush(self, objects=None):
            if any(isinstance(item, Evidence) for item in self.new):
                evidence_flush_started.set()
                await release_evidence_flush.wait()
            await super().flush(objects)

        async def commit(self):
            if any(
                isinstance(item, Document) and item.status == "processing"
                for item in self.dirty
            ):
                processing_commit_started.set()
                await release_processing_commit.wait()
            if any(
                isinstance(item, Document) and item.status == "failed"
                for item in self.dirty
            ):
                failure_commit_started.set()
                await release_failure_commit.wait()
            await super().commit()

    sessions = async_sessionmaker(
        engine, class_=PausableSession, expire_on_commit=False
    )
    qdrant_client = AsyncQdrantClient(":memory:")
    qdrant = QdrantStore(
        QdrantSettings(
            url="", evidence_collection=f"test_{uuid4().hex}", vector_dimensions=2
        ),
        client=qdrant_client,
    )
    await qdrant.ensure_collection()
    storage = LocalDocumentStorage(str(tmp_path))

    class Queue:
        async def enqueue_job(self, *args):
            pass

    class Embeddings:
        async def embed_texts_async(self, texts):
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(
        "app.application.ingestion.pipeline._extract_pdf",
        lambda path: (
            [ExtractedChunk("An example passage for retrieval.", "Header", 1)],
            [],
            1,
            [],
        ),
    )
    app = FastAPI()
    app.include_router(router)
    app.state.session_factory = sessions
    app.state.qdrant_store = qdrant
    app.state.document_storage = storage
    app.state.job_queue = Queue()
    app.state.settings = SimpleNamespace(
        ingestion=SimpleNamespace(max_upload_bytes=10000)
    )
    pipeline = DocumentIngestionPipeline(
        session_factory=sessions,
        embedding_client=Embeddings(),
        llm_client=None,
        qdrant_store=qdrant,
        storage=storage,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        try:
            yield (
                client,
                pipeline,
                evidence_flush_started,
                release_evidence_flush,
                processing_commit_started,
                release_processing_commit,
                failure_commit_started,
                release_failure_commit,
                source_lock_waiting,
            )
        finally:
            release_evidence_flush.set()
            release_processing_commit.set()
            release_failure_commit.set()
            await qdrant_client.close()
            await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("publication_app", [True], indirect=True)
async def test_ready_redelivery_with_single_database_connection(publication_app):
    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    uploaded = await client.post(
        "/api/v1/documents",
        files={"file": ("first.pdf", b"%PDF-first", "application/pdf")},
    )
    assert uploaded.status_code == 201
    await pipeline.run(uploaded.json()["id"])
    await pipeline.run(uploaded.json()["id"])
    document = await client.get(f"/api/v1/documents/{uploaded.json()['id']}")
    assert document.json()["status"] == "ready"
    assert document.json()["is_current"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "completion_order", ["newer-first", "older-first", "concurrent"]
)
async def test_newest_successful_upload_is_current(
    publication_app, completion_order: str
) -> None:
    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    first = await client.post(
        "/api/v1/documents",
        files={"file": ("first.pdf", b"%PDF-first", "application/pdf")},
    )
    assert first.status_code == 201
    second = await client.post(
        "/api/v1/documents",
        data={"source_key": first.json()["source_key"]},
        files={"file": ("second.pdf", b"%PDF-second", "application/pdf")},
    )
    assert second.status_code == 201
    if completion_order == "concurrent":
        await asyncio.gather(
            pipeline.run(first.json()["id"]), pipeline.run(second.json()["id"])
        )
    else:
        ids = [first.json()["id"], second.json()["id"]]
        if completion_order == "newer-first":
            ids.reverse()
        for document_id in ids:
            await pipeline.run(document_id)
    old = (await client.get(f"/api/v1/documents/{first.json()['id']}")).json()
    new = (await client.get(f"/api/v1/documents/{second.json()['id']}")).json()
    assert old["status"] == "ready"
    assert old["is_current"] is False
    assert new["status"] == "ready"
    assert new["is_current"] is True


@pytest.mark.asyncio
async def test_delete_during_ingestion_keeps_all_versions_deleted(publication_app):
    client, pipeline, flush_started, release, _, _, _, _, lock_waiting = publication_app
    first = await client.post(
        "/api/v1/documents",
        files={"file": ("first.pdf", b"%PDF-first", "application/pdf")},
    )
    assert first.status_code == 201
    release.set()
    await pipeline.run(first.json()["id"])
    release.clear()
    flush_started.clear()
    second = await client.post(
        "/api/v1/documents",
        data={"source_key": first.json()["source_key"]},
        files={"file": ("second.pdf", b"%PDF-second", "application/pdf")},
    )
    assert second.status_code == 201
    ingestion = asyncio.create_task(pipeline.run(second.json()["id"]))
    deletion = None
    try:
        await asyncio.wait_for(flush_started.wait(), timeout=10)
        deletion = await _start_blocked_deletion(
            client, first.json()["id"], lock_waiting
        )
    finally:
        release.set()
        await ingestion
        if deletion is not None:
            assert (await deletion).status_code == 204
    for uploaded in (first, second):
        document = await client.get(f"/api/v1/documents/{uploaded.json()['id']}")
        assert document.json()["status"] == "deleted"
        assert document.json()["is_current"] is False


@pytest.mark.asyncio
async def test_delete_while_ingestion_starts_keeps_version_deleted(publication_app):
    (
        client,
        pipeline,
        _,
        release_evidence,
        processing_started,
        release_processing,
        _,
        _,
        lock_waiting,
    ) = publication_app
    release_evidence.set()
    release_processing.clear()
    uploaded = await client.post(
        "/api/v1/documents",
        files={"file": ("first.pdf", b"%PDF-first", "application/pdf")},
    )
    assert uploaded.status_code == 201
    ingestion = asyncio.create_task(pipeline.run(uploaded.json()["id"]))
    deletion = None
    try:
        await asyncio.wait_for(processing_started.wait(), timeout=10)
        deletion = await _start_blocked_deletion(
            client, uploaded.json()["id"], lock_waiting
        )
    finally:
        release_processing.set()
        await ingestion
        if deletion is not None:
            assert (await deletion).status_code == 204
    document = await client.get(f"/api/v1/documents/{uploaded.json()['id']}")
    assert document.json()["status"] == "deleted"
    assert document.json()["is_current"] is False


@pytest.mark.asyncio
async def test_delete_while_ingestion_fails_keeps_version_deleted(
    publication_app, monkeypatch
):
    (
        client,
        pipeline,
        _,
        release_evidence,
        _,
        _,
        failure_started,
        release_failure,
        lock_waiting,
    ) = publication_app
    release_evidence.set()
    release_failure.clear()

    def fail_extraction(_path):
        raise ValueError("extraction failed")

    monkeypatch.setattr(ingestion_pipeline, "_extract_pdf", fail_extraction)
    uploaded = await client.post(
        "/api/v1/documents",
        files={"file": ("first.pdf", b"%PDF-first", "application/pdf")},
    )
    assert uploaded.status_code == 201
    ingestion = asyncio.create_task(pipeline.run(uploaded.json()["id"]))
    deletion = None
    try:
        await asyncio.wait_for(failure_started.wait(), timeout=10)
        deletion = await _start_blocked_deletion(
            client, uploaded.json()["id"], lock_waiting
        )
    finally:
        release_failure.set()
        with pytest.raises(ValueError, match="extraction failed"):
            await ingestion
        if deletion is not None:
            assert (await deletion).status_code == 204
    document = await client.get(f"/api/v1/documents/{uploaded.json()['id']}")
    assert document.json()["status"] == "deleted"
    assert document.json()["is_current"] is False
