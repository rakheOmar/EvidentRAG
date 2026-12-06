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


class _SimulatedCrash(BaseException):
    pass


async def _qdrant_points_for_document(qdrant: QdrantStore, document_id: str) -> list:
    from qdrant_client.http.models import FieldCondition, Filter, MatchValue

    points, _ = await qdrant._client.scroll(
        qdrant._collection,
        scroll_filter=Filter(
            must=[
                FieldCondition(key="document_id", match=MatchValue(value=document_id))
            ]
        ),
        with_payload=True,
        with_vectors=False,
    )
    return list(points)


@pytest.mark.asyncio
async def test_crash_after_publishing_commit_with_points_recovers_and_promotes(
    publication_app, monkeypatch
) -> None:
    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    first = await client.post(
        "/api/v1/documents",
        files={"file": ("first.pdf", b"%PDF-first", "application/pdf")},
    )
    assert first.status_code == 201
    v1_id = first.json()["id"]
    await pipeline.run(v1_id)

    second = await client.post(
        "/api/v1/documents",
        data={"source_key": first.json()["source_key"]},
        files={"file": ("second.pdf", b"%PDF-second", "application/pdf")},
    )
    assert second.status_code == 201
    v2_id = second.json()["id"]

    original_finalize = pipeline._finalize_publication

    async def crash_before_promotion(*_args, **_kwargs):
        raise _SimulatedCrash("simulated worker SIGKILL before promotion")

    monkeypatch.setattr(pipeline, "_finalize_publication", crash_before_promotion)
    with pytest.raises(_SimulatedCrash):
        await pipeline.run(v2_id)

    v1 = (await client.get(f"/api/v1/documents/{v1_id}")).json()
    v2 = (await client.get(f"/api/v1/documents/{v2_id}")).json()
    assert v1["status"] == "ready"
    assert v1["is_current"] is True
    assert v2["status"] == "publishing"
    assert v2["is_current"] is False

    v1_points = await _qdrant_points_for_document(pipeline._qdrant_store, v1_id)
    v2_points = await _qdrant_points_for_document(pipeline._qdrant_store, v2_id)
    assert len(v1_points) == 1 and v1_points[0].payload["eligible"] is True
    assert len(v2_points) == 1 and v2_points[0].payload["eligible"] is False

    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    async with pipeline._session_factory() as session:
        doc = await session.get(Document, UUID(v2_id))
        assert doc is not None
        doc.lease_until = datetime.now(UTC) - timedelta(seconds=10)
        doc.updated_at = datetime.now(UTC) - timedelta(hours=1)
        await session.commit()

    monkeypatch.setattr(pipeline, "_finalize_publication", original_finalize)
    monkeypatch.setattr(
        ingestion_pipeline,
        "_extract_pdf",
        lambda _path: pytest.fail("should resume publishing without re-extracting"),
    )

    await pipeline.run(v2_id)

    v1_after = (await client.get(f"/api/v1/documents/{v1_id}")).json()
    v2_after = (await client.get(f"/api/v1/documents/{v2_id}")).json()
    assert v1_after["status"] == "ready"
    assert v1_after["is_current"] is False
    assert v2_after["status"] == "ready"
    assert v2_after["is_current"] is True

    v1_points_after = await _qdrant_points_for_document(pipeline._qdrant_store, v1_id)
    v2_points_after = await _qdrant_points_for_document(pipeline._qdrant_store, v2_id)
    assert len(v1_points_after) == 1 and v1_points_after[0].payload["eligible"] is False
    assert len(v2_points_after) == 1 and v2_points_after[0].payload["eligible"] is True


@pytest.mark.asyncio
async def test_crash_after_publishing_commit_before_upsert_reprocesses_safely(
    publication_app, monkeypatch
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    uploaded = await client.post(
        "/api/v1/documents",
        files={"file": ("doc.pdf", b"%PDF-doc", "application/pdf")},
    )
    assert uploaded.status_code == 201
    doc_id = uploaded.json()["id"]

    original_upsert = pipeline._qdrant_store.upsert_points

    async def crash_during_upsert(_points):
        raise _SimulatedCrash("simulated crash before Qdrant upsert")

    monkeypatch.setattr(pipeline._qdrant_store, "upsert_points", crash_during_upsert)
    with pytest.raises(_SimulatedCrash):
        await pipeline.run(doc_id)

    doc_mid = (await client.get(f"/api/v1/documents/{doc_id}")).json()
    assert doc_mid["status"] == "publishing"
    assert doc_mid["is_current"] is False
    assert await _qdrant_points_for_document(pipeline._qdrant_store, doc_id) == []

    async with pipeline._session_factory() as session:
        doc = await session.get(Document, UUID(doc_id))
        assert doc is not None
        doc.lease_until = datetime.now(UTC) - timedelta(seconds=10)
        doc.updated_at = datetime.now(UTC) - timedelta(hours=1)
        await session.commit()

    monkeypatch.setattr(pipeline._qdrant_store, "upsert_points", original_upsert)
    await pipeline.run(doc_id)

    doc_after = (await client.get(f"/api/v1/documents/{doc_id}")).json()
    assert doc_after["status"] == "ready"
    assert doc_after["is_current"] is True
    points = await _qdrant_points_for_document(pipeline._qdrant_store, doc_id)
    assert len(points) == 1 and points[0].payload["eligible"] is True


@pytest.mark.asyncio
async def test_failed_retry_after_evidence_insert_does_not_duplicate_evidence(
    publication_app, monkeypatch
) -> None:
    from uuid import UUID

    from sqlalchemy import select

    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    uploaded = await client.post(
        "/api/v1/documents",
        files={"file": ("doc.pdf", b"%PDF-doc", "application/pdf")},
    )
    assert uploaded.status_code == 201
    doc_id = uploaded.json()["id"]

    original_upsert = pipeline._qdrant_store.upsert_points

    async def fail_upsert(_points):
        raise RuntimeError("qdrant unavailable")

    monkeypatch.setattr(pipeline._qdrant_store, "upsert_points", fail_upsert)
    with pytest.raises(RuntimeError, match="qdrant unavailable"):
        await pipeline.run(doc_id)

    failed_doc = (await client.get(f"/api/v1/documents/{doc_id}")).json()
    assert failed_doc["status"] == "failed"

    retry = await client.post(f"/api/v1/documents/{doc_id}/retries")
    assert retry.status_code == 200
    assert retry.json()["status"] == "queued"

    monkeypatch.setattr(pipeline._qdrant_store, "upsert_points", original_upsert)
    await pipeline.run(doc_id)

    ready_doc = (await client.get(f"/api/v1/documents/{doc_id}")).json()
    assert ready_doc["status"] == "ready"
    assert ready_doc["is_current"] is True
    async with pipeline._session_factory() as session:
        evidence_rows = list(
            await session.scalars(
                select(Evidence).where(Evidence.document_id == UUID(doc_id))
            )
        )
        assert len(evidence_rows) == 1
    points = await _qdrant_points_for_document(pipeline._qdrant_store, doc_id)
    assert len(points) == 1 and points[0].payload["eligible"] is True


@pytest.mark.asyncio
async def test_post_commit_reconciliation_failure_preserves_ready_and_eligibility(
    publication_app, monkeypatch
) -> None:
    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    first = await client.post(
        "/api/v1/documents",
        files={"file": ("first.pdf", b"%PDF-first", "application/pdf")},
    )
    v1_id = first.json()["id"]
    await pipeline.run(v1_id)

    second = await client.post(
        "/api/v1/documents",
        data={"source_key": first.json()["source_key"]},
        files={"file": ("second.pdf", b"%PDF-second", "application/pdf")},
    )
    v2_id = second.json()["id"]

    original_set_eligibility = pipeline._qdrant_store.set_document_eligibility

    async def fail_reconcile_on_v1(doc_id: str, eligible: bool) -> None:
        if doc_id == v1_id and not eligible:
            raise RuntimeError("qdrant reconciliation failed")
        await original_set_eligibility(doc_id, eligible)

    monkeypatch.setattr(
        pipeline._qdrant_store, "set_document_eligibility", fail_reconcile_on_v1
    )

    with pytest.raises(RuntimeError, match="qdrant reconciliation failed"):
        await pipeline.run(v2_id)

    v2_after = (await client.get(f"/api/v1/documents/{v2_id}")).json()
    assert v2_after["status"] == "ready"
    assert v2_after["is_current"] is True
    v2_points = await _qdrant_points_for_document(pipeline._qdrant_store, v2_id)
    assert len(v2_points) == 1 and v2_points[0].payload["eligible"] is True


@pytest.mark.asyncio
async def test_stale_worker_fenced_out_by_recovery_attempt(
    publication_app, monkeypatch
) -> None:
    import threading
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from sqlalchemy import select

    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    uploaded = await client.post(
        "/api/v1/documents",
        files={"file": ("doc.pdf", b"%PDF-doc", "application/pdf")},
    )
    doc_id = uploaded.json()["id"]

    loop = asyncio.get_running_loop()
    worker1_entered = asyncio.Event()
    release_worker1 = threading.Event()
    calls = 0

    def extract_with_pause(_path):
        nonlocal calls
        calls += 1
        if calls == 1:
            loop.call_soon_threadsafe(worker1_entered.set)
            assert release_worker1.wait(timeout=10)
            return (
                [ExtractedChunk("Stale worker passage.", "Header", 1)],
                [],
                1,
                [],
            )
        return (
            [ExtractedChunk("Recovery worker passage.", "Header", 1)],
            [],
            1,
            [],
        )

    monkeypatch.setattr(ingestion_pipeline, "_extract_pdf", extract_with_pause)

    worker1 = asyncio.create_task(pipeline.run(doc_id))
    try:
        entered_waiter = asyncio.create_task(worker1_entered.wait())
        done, pending = await asyncio.wait(
            {worker1, entered_waiter},
            timeout=10,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            if task is not worker1:
                task.cancel()
        if worker1 in done:
            await worker1
            pytest.fail("worker1 exited before entering extraction")
        assert entered_waiter in done, (
            "timed out waiting for worker1 to enter extraction"
        )

        async with pipeline._session_factory() as session:
            doc = await session.get(Document, UUID(doc_id))
            assert doc is not None
            doc.lease_until = datetime.now(UTC) - timedelta(seconds=10)
            doc.updated_at = datetime.now(UTC) - timedelta(hours=1)
            await session.commit()

        await pipeline.run(doc_id)
    finally:
        release_worker1.set()
        await worker1

    doc_after = (await client.get(f"/api/v1/documents/{doc_id}")).json()
    assert doc_after["status"] == "ready"
    assert doc_after["is_current"] is True
    async with pipeline._session_factory() as session:
        evidence_rows = list(
            await session.scalars(
                select(Evidence).where(Evidence.document_id == UUID(doc_id))
            )
        )
        assert [row.content for row in evidence_rows] == ["Recovery worker passage."]
    points = await _qdrant_points_for_document(pipeline._qdrant_store, doc_id)
    assert len(points) == 1 and points[0].payload["eligible"] is True
