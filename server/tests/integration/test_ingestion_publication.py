from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import aio_pika
import httpx
import pytest
import pytest_asyncio
from aio_pika import ExchangeType
from fastapi import FastAPI
from qdrant_client import AsyncQdrantClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.application.ingestion.pipeline as ingestion_pipeline
from app.api.dependencies import get_owner_id
from app.api.routes.documents import router
from app.application.ingestion.pipeline import (
    DocumentAttemptActiveError,
    DocumentIngestionPipeline,
    DocumentLeaseLostError,
    ExtractedChunk,
)
from app.core.config import QdrantSettings, get_settings
from app.infrastructure.db.job_lifecycle import JobLease, StaleJobAttemptError
from app.infrastructure.db.models import (
    Base,
    Document,
    Evidence,
    JobRecord,
    OutboxEvent,
    Source,
)
from app.infrastructure.messaging.outbox_dispatcher import (
    OutboxDispatcher,
    reconcile_jobs,
)
from app.infrastructure.messaging.rabbitmq_consumer import (
    RabbitMQConsumerHandlers,
    RabbitMQConsumerSettings,
    create_rabbitmq_consumers,
)
from app.infrastructure.messaging.rabbitmq_publisher import RabbitMQPublisher
from app.infrastructure.qdrant.client import EvidenceVectorRecord, QdrantStore
from app.infrastructure.storage.local import LocalDocumentStorage
from app.worker import run_document_ingestion

pytestmark = pytest.mark.integration


async def _dispatch_specific_outbox_event(
    dispatcher: OutboxDispatcher,
    session_factory: async_sessionmaker[AsyncSession],
    event_id: UUID,
) -> None:
    """Drain earlier pending events until this test's event is confirmed."""
    for _ in range(100):
        async with session_factory() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None
            if event.dispatched_at is not None:
                return
            assert event.failed_at is None, "test outbox event was terminally rejected"
        if await dispatcher.dispatch_once() == 0:
            break
    pytest.fail(f"outbox event {event_id} was not dispatched")


@pytest.mark.asyncio
async def test_exhausted_durable_job_fails_expired_document_without_changing_current(
    publication_app,
) -> None:
    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    first = await client.post(
        "/api/v1/documents",
        files={"file": ("current.pdf", b"%PDF-current", "application/pdf")},
    )
    assert first.status_code == 201, first.text
    await pipeline.run(first.json()["id"])
    first_id = UUID(first.json()["id"])

    app = client._transport.app
    app.state.outbox_dispatch = SimpleNamespace(available=True)
    replacement = await client.post(
        "/api/v1/documents",
        data={"source_key": first.json()["source_key"]},
        files={"file": ("replacement.pdf", b"%PDF-replacement", "application/pdf")},
    )
    assert replacement.status_code == 201, replacement.text
    replacement_id = UUID(replacement.json()["id"])
    async with pipeline._session_factory() as session:
        document = await session.get(Document, replacement_id)
        job = await session.scalar(
            select(JobRecord).where(
                JobRecord.payload["document_id"].astext == str(replacement_id)
            )
        )
        assert document is not None and job is not None
        document.status = "publishing"
        document.lease_token = uuid4()
        document.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        job.status = "running"
        job.attempts = job.max_attempts
        job.lease_token = uuid4()
        job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()

    await reconcile_jobs(pipeline._session_factory)
    async with pipeline._session_factory() as session:
        old = await session.get(Document, first_id)
        failed = await session.get(Document, replacement_id)
        job = await session.scalar(
            select(JobRecord).where(
                JobRecord.payload["document_id"].astext == str(replacement_id)
            )
        )
        assert old is not None and old.status == "ready" and old.is_current
        assert failed is not None and failed.status == "failed"
        assert not failed.is_current and failed.lease_token is None
        assert job is not None and job.status == "failed"


@pytest.mark.asyncio
async def test_exhausted_job_is_revisited_after_document_lease_expires(
    publication_app,
) -> None:
    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    first = await client.post(
        "/api/v1/documents",
        files={"file": ("current.pdf", b"%PDF-current", "application/pdf")},
    )
    assert first.status_code == 201, first.text
    await pipeline.run(first.json()["id"])
    first_id = UUID(first.json()["id"])

    app = client._transport.app
    app.state.outbox_dispatch = SimpleNamespace(available=True)
    replacement = await client.post(
        "/api/v1/documents",
        data={"source_key": first.json()["source_key"]},
        files={"file": ("replacement.pdf", b"%PDF-replacement", "application/pdf")},
    )
    assert replacement.status_code == 201, replacement.text
    replacement_id = UUID(replacement.json()["id"])
    async with pipeline._session_factory() as session:
        document = await session.get(Document, replacement_id)
        job = await session.scalar(
            select(JobRecord).where(
                JobRecord.payload["document_id"].astext == str(replacement_id)
            )
        )
        assert document is not None and job is not None
        document.status = "processing"
        document.lease_token = uuid4()
        document.lease_until = datetime.now(UTC) + timedelta(minutes=10)
        job.status = "running"
        job.attempts = job.max_attempts
        job.lease_token = uuid4()
        job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        job_id = job.id
        await session.commit()

    # First reconciliation exhausts the job but must wait for the still-live
    # document lease rather than finalizing that document.
    await reconcile_jobs(pipeline._session_factory)
    async with pipeline._session_factory() as session:
        document = await session.get(Document, replacement_id)
        job = await session.get(JobRecord, job_id)
        assert document is not None and document.status == "processing"
        assert job is not None and job.status == "failed"

        # A distinct newer document attempt must remain fenced and untouched.
        newer_token = uuid4()
        document.lease_token = newer_token
        document.lease_until = datetime.now(UTC) + timedelta(minutes=10)
        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()

    await reconcile_jobs(pipeline._session_factory)
    async with pipeline._session_factory() as session:
        document = await session.get(Document, replacement_id)
        old = await session.get(Document, first_id)
        assert document is not None
        assert document.status == "processing" and document.lease_token == newer_token
        assert old is not None and old.status == "ready" and old.is_current
        document.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        job = await session.get(JobRecord, job_id)
        assert job is not None
        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()

    # The terminal job is revisited after the newer document lease expires.
    await reconcile_jobs(pipeline._session_factory)
    async with pipeline._session_factory() as session:
        document = await session.get(Document, replacement_id)
        old = await session.get(Document, first_id)
        job = await session.get(JobRecord, job_id)
        assert document is not None and document.status == "failed"
        assert document.lease_token is None and document.lease_until is None
        assert old is not None and old.status == "ready" and old.is_current
        assert job is not None and job.status == "failed"


@pytest.mark.asyncio
async def test_long_ingestion_stage_renews_document_lease_and_blocks_takeover(
    publication_app,
) -> None:
    client, fixture_pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    upload = await client.post(
        "/api/v1/documents",
        files={"file": ("long.pdf", b"%PDF-long", "application/pdf")},
    )
    assert upload.status_code == 201, upload.text
    entered_provider = asyncio.Event()
    release_provider = asyncio.Event()

    class BlockingEmbeddings:
        async def embed_texts_async(self, texts):
            entered_provider.set()
            await release_provider.wait()
            return [[1.0, 0.0] for _ in texts]

    pipeline = DocumentIngestionPipeline(
        session_factory=fixture_pipeline._session_factory,
        embedding_client=BlockingEmbeddings(),
        llm_client=None,
        qdrant_store=fixture_pipeline._qdrant_store,
        storage=fixture_pipeline._storage,
        processing_lease_seconds=1,
    )
    task = asyncio.create_task(pipeline.run(upload.json()["id"], defer_if_active=True))
    try:
        await asyncio.wait_for(entered_provider.wait(), timeout=5)
        document_id = UUID(upload.json()["id"])
        async with fixture_pipeline._session_factory() as session:
            document = await session.get(Document, document_id)
            assert document is not None and document.lease_token is not None
            original_token = document.lease_token
            original_deadline = document.lease_until
        await asyncio.sleep(1.2)
        async with fixture_pipeline._session_factory() as session:
            document = await session.get(Document, document_id)
            assert document is not None
            assert document.lease_token == original_token
            assert document.lease_until is not None
            assert document.lease_until > datetime.now(UTC)
            assert document.lease_until > original_deadline
        with pytest.raises(DocumentAttemptActiveError, match="already processing"):
            await pipeline.run(str(document_id), defer_if_active=True)
    finally:
        release_provider.set()
        await task


@pytest.mark.asyncio
async def test_job_lease_loss_cancels_and_awaits_blocked_provider_operation(
    publication_app, monkeypatch
) -> None:
    from app import worker as worker_module

    client, fixture_pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    upload = await client.post(
        "/api/v1/documents",
        files={"file": ("cancel.pdf", b"%PDF-cancel", "application/pdf")},
    )
    assert upload.status_code == 201, upload.text
    entered_provider = asyncio.Event()
    release_provider = asyncio.Event()
    provider_cancelled = asyncio.Event()
    provider_finished = asyncio.Event()

    class BlockingEmbeddings:
        async def embed_texts_async(self, texts):
            entered_provider.set()
            try:
                await release_provider.wait()
            except asyncio.CancelledError:
                provider_cancelled.set()
                raise
            finally:
                provider_finished.set()
            return [[1.0, 0.0] for _ in texts]

    async def lose_job_lease(session, *, lease, lease_seconds):
        return False

    monkeypatch.setattr(worker_module, "settings", None)
    monkeypatch.setattr(worker_module, "renew_job_lease", lose_job_lease)
    runtime = SimpleNamespace(
        session_factory=fixture_pipeline._session_factory,
        embedding_client=BlockingEmbeddings(),
        llm_client=None,
        qdrant_store=fixture_pipeline._qdrant_store,
    )
    context = {
        "runtime": runtime,
        "document_storage": fixture_pipeline._storage,
        "settings": SimpleNamespace(ingestion=SimpleNamespace(job_timeout_seconds=1)),
    }
    lease = JobLease(
        job_id=uuid4(),
        token=uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC) + timedelta(seconds=1),
        lease_seconds=1,
    )
    task = asyncio.create_task(
        run_document_ingestion(context, upload.json()["id"], lease=lease)
    )
    try:
        await asyncio.wait_for(entered_provider.wait(), timeout=5)
        with pytest.raises(StaleJobAttemptError, match="lease was lost"):
            await asyncio.wait_for(task, timeout=5)
        assert provider_cancelled.is_set()
        assert provider_finished.is_set()
        document = (await client.get(f"/api/v1/documents/{upload.json()['id']}")).json()
        assert document["status"] == "failed"
    finally:
        release_provider.set()
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.wait_for(provider_finished.wait(), timeout=5)


@pytest.mark.asyncio
async def test_delayed_qdrant_delete_cannot_remove_newer_attempt_points(
    publication_app, monkeypatch
) -> None:
    client, fixture_pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    current = await client.post(
        "/api/v1/documents",
        files={"file": ("current.pdf", b"%PDF-current", "application/pdf")},
    )
    assert current.status_code == 201, current.text
    await fixture_pipeline.run(current.json()["id"])

    replacement = await client.post(
        "/api/v1/documents",
        data={"source_key": current.json()["source_key"]},
        files={"file": ("replacement.pdf", b"%PDF-replacement", "application/pdf")},
    )
    assert replacement.status_code == 201, replacement.text
    document_id = UUID(replacement.json()["id"])
    async with fixture_pipeline._session_factory() as session:
        document = await session.get(Document, document_id)
        assert document is not None
        source_id = document.source_id
        source = await session.get(Source, source_id)
        assert source is not None
        owner_id = source.owner_id
        document.status = "failed"
        document.ingestion_attempts = 1
        old_evidence = Evidence(
            document_id=document_id,
            locator=f"{document_id}:c0",
            content="stale attempt evidence",
            content_hash="stale-attempt-hash",
            context_header="",
            page=1,
            chunk_index=0,
            token_count=3,
            extra={"kind": "text"},
        )
        session.add(old_evidence)
        await session.flush()
        old_point_id = str(old_evidence.id)
        await session.commit()
    qdrant = fixture_pipeline._qdrant_store
    await qdrant.upsert_evidence(
        [
            EvidenceVectorRecord(
                evidence_id=old_point_id,
                document_id=str(document_id),
                source_id=str(source_id),
                owner_id=owner_id,
                eligible=False,
                dense_vector=[0.1, 0.2],
                sparse_text="stale attempt evidence",
                page=1,
                locator=f"{document_id}:c0",
                context_header="",
                kind="text",
                chunk_index=0,
            )
        ]
    )

    remote_delete_accepted = asyncio.Event()
    allow_remote_delete = asyncio.Event()
    remote_mutation: asyncio.Task | None = None
    original_delete_document = qdrant.delete_document_points
    original_delete_ids = getattr(qdrant, "delete_evidence_points", None)

    async def accept_delayed_delete(selector, apply_delete) -> None:
        nonlocal remote_mutation
        if not remote_delete_accepted.is_set():
            remote_delete_accepted.set()

            async def apply_after_release() -> None:
                await allow_remote_delete.wait()
                await apply_delete(selector)

            remote_mutation = asyncio.create_task(apply_after_release())
            await asyncio.Future()
        await apply_delete(selector)

    async def delayed_delete_document(actual_document_id: str) -> None:
        await accept_delayed_delete(actual_document_id, original_delete_document)

    monkeypatch.setattr(qdrant, "delete_document_points", delayed_delete_document)
    if original_delete_ids is not None:

        async def delayed_delete_ids(point_ids) -> None:
            await accept_delayed_delete(list(point_ids), original_delete_ids)

        monkeypatch.setattr(qdrant, "delete_evidence_points", delayed_delete_ids)

    pipeline = DocumentIngestionPipeline(
        session_factory=fixture_pipeline._session_factory,
        embedding_client=fixture_pipeline._embedding_client,
        llm_client=fixture_pipeline._llm_client,
        qdrant_store=qdrant,
        storage=fixture_pipeline._storage,
        processing_lease_seconds=1,
    )
    stale_attempt = asyncio.create_task(pipeline.run(str(document_id)))
    try:
        await asyncio.wait_for(remote_delete_accepted.wait(), timeout=5)
        async with fixture_pipeline._session_factory() as session:
            document = await session.get(Document, document_id)
            assert document is not None
            newer_token = uuid4()
            document.lease_token = newer_token
            document.lease_until = datetime.now(UTC) + timedelta(minutes=1)
            await session.commit()
        with pytest.raises(DocumentLeaseLostError):
            await asyncio.wait_for(stale_attempt, timeout=5)

        # The superseding attempt may now take ownership, but ADR 0005 keeps
        # the previous ready version current until its replacement is ready.
        async with fixture_pipeline._session_factory() as session:
            current_document = await session.get(Document, UUID(current.json()["id"]))
            document = await session.get(Document, document_id)
            assert current_document is not None and current_document.is_current
            assert document is not None and document.lease_token == newer_token
            document.lease_until = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()

        await pipeline.run(str(document_id))
        ready = (await client.get(f"/api/v1/documents/{document_id}")).json()
        assert ready["status"] == "ready" and ready["is_current"]
        new_points = await _qdrant_points_for_document(qdrant, str(document_id))
        new_point_ids = {str(point.id) for point in new_points}
        assert new_point_ids and old_point_id not in new_point_ids
    finally:
        allow_remote_delete.set()
        if stale_attempt and not stale_attempt.done():
            stale_attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stale_attempt
        if remote_mutation is not None:
            await asyncio.wait_for(remote_mutation, timeout=5)

    # The delayed server-side delete is now allowed to complete after the new
    # attempt has published; it must affect only the stale attempt's point.
    final_points = await _qdrant_points_for_document(qdrant, str(document_id))
    assert {str(point.id) for point in final_points} == new_point_ids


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
    app.state.settings = SimpleNamespace(
        ingestion=SimpleNamespace(max_upload_bytes=10000, retry_attempts=3),
    )
    app.state.outbox_dispatch = SimpleNamespace(available=True)
    # Test-only identity override: uploads remain owner-scoped to a unique
    # per-app owner without coupling these ingestion tests to auth internals.
    test_owner_id = uuid4()
    app.dependency_overrides[get_owner_id] = lambda: str(test_owner_id)
    app.state.test_owner_id = test_owner_id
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
async def test_live_durable_upload_publishes_and_ingests_new_current_version(
    publication_app, rabbitmq_test_url: str
) -> None:
    """Drive upload intent through PostgreSQL, RabbitMQ and the production worker."""
    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()

    first = await client.post(
        "/api/v1/documents",
        files={"file": ("first.pdf", b"%PDF-first", "application/pdf")},
    )
    assert first.status_code == 201, first.text
    await pipeline.run(first.json()["id"])
    first_id = UUID(first.json()["id"])
    async with pipeline._session_factory() as session:
        first_document = await session.get(Document, first_id)
        assert first_document is not None
        assert first_document.status == "ready" and first_document.is_current

    exchange = f"durable-ingestion-api-{uuid4().hex}"
    consumer_settings = RabbitMQConsumerSettings(
        url=rabbitmq_test_url,
        exchange=exchange,
        dead_letter_exchange=f"{exchange}.dead",
        query_queue=f"{exchange}.queries",
        ingestion_queue=f"{exchange}.ingestion",
    )
    base_settings = get_settings()
    settings = replace(
        base_settings,
        messaging=replace(
            base_settings.messaging,
            rabbitmq_url=rabbitmq_test_url,
            exchange=exchange,
            dead_letter_exchange=consumer_settings.dead_letter_exchange,
        ),
    )
    app = client._transport.app
    app.state.settings = settings
    runtime = SimpleNamespace(
        session_factory=pipeline._session_factory,
        embedding_client=pipeline._embedding_client,
        llm_client=None,
        qdrant_store=pipeline._qdrant_store,
    )
    context = {
        "runtime": runtime,
        "document_storage": pipeline._storage,
        "settings": settings,
    }
    consumer = create_rabbitmq_consumers(
        consumer_settings,
        RabbitMQConsumerHandlers(
            context=context,
            session_factory=pipeline._session_factory,
            durable_ingestion=True,
            query_worker=run_document_ingestion,
            ingestion_worker=run_document_ingestion,
            lease_seconds=30,
        ),
    )
    publisher = RabbitMQPublisher(exchange=exchange, url=rabbitmq_test_url)
    dispatcher = OutboxDispatcher(
        session_factory=pipeline._session_factory, publisher=publisher, batch_size=1
    )
    app.state.outbox_dispatch = SimpleNamespace(available=True)
    try:
        second = await client.post(
            "/api/v1/documents",
            data={"source_key": first.json()["source_key"]},
            files={"file": ("second.pdf", b"%PDF-second", "application/pdf")},
        )
        assert second.status_code == 201, second.text
        second_id = UUID(second.json()["id"])
        async with pipeline._session_factory() as session:
            old = await session.get(Document, first_id)
            new = await session.get(Document, second_id)
            job = await session.scalar(
                select(JobRecord).where(
                    JobRecord.job_type == "ingestion",
                    JobRecord.payload["document_id"].astext == str(second_id),
                )
            )
            event = (
                await session.scalar(
                    select(OutboxEvent).where(OutboxEvent.aggregate_id == job.id)
                )
                if job is not None
                else None
            )
            assert old is not None and old.status == "ready" and old.is_current
            assert new is not None and new.status == "queued" and not new.is_current
            assert job is not None and job.status == "queued"
            assert event is not None and event.dispatched_at is None
        # Resume durable dispatch after confirming the accepted work is
        # represented by its JobRecord and undispatched outbox event.
        await consumer.start()
        await publisher.start()

        await _dispatch_specific_outbox_event(
            dispatcher, pipeline._session_factory, event.id
        )
        terminal: tuple[str, str, bool, bool] | None = None
        for _ in range(200):
            async with pipeline._session_factory() as session:
                old = await session.get(Document, first_id)
                new = await session.get(Document, second_id)
                job = await session.scalar(
                    select(JobRecord).where(
                        JobRecord.job_type == "ingestion",
                        JobRecord.payload["document_id"].astext == str(second_id),
                    )
                )
                if old is not None and new is not None and job is not None:
                    terminal = (
                        job.status,
                        new.status,
                        old.is_current,
                        new.is_current,
                    )
            if terminal == ("completed", "ready", False, True):
                break
            await asyncio.sleep(0.05)
        assert terminal == ("completed", "ready", False, True)

        # A broker redelivery after completion must be acknowledged without
        # starting another ingestion attempt or changing the published version.
        async with pipeline._session_factory() as session:
            job = await session.scalar(
                select(JobRecord).where(
                    JobRecord.job_type == "ingestion",
                    JobRecord.payload["document_id"].astext == str(second_id),
                )
            )
            event = (
                await session.scalar(
                    select(OutboxEvent).where(OutboxEvent.aggregate_id == job.id)
                )
                if job is not None
                else None
            )
            assert job is not None and event is not None
            duplicate = (event.event_type, str(event.id), dict(event.payload))
        await publisher.publish(
            event_type=duplicate[0], message_id=duplicate[1], payload=duplicate[2]
        )
        await asyncio.sleep(0.1)
        async with pipeline._session_factory() as session:
            old = await session.get(Document, first_id)
            new = await session.get(Document, second_id)
            job = await session.get(JobRecord, job.id)
            assert old is not None and not old.is_current
            assert new is not None and new.status == "ready" and new.is_current
            assert job is not None and job.status == "completed" and job.attempts == 1

        # If a job lease expires while its document lease is still live, a
        # replacement worker must defer rather than mark the job complete.
        active = await client.post(
            "/api/v1/documents",
            data={"source_key": first.json()["source_key"]},
            files={"file": ("active.pdf", b"%PDF-active", "application/pdf")},
        )
        assert active.status_code == 201, active.text
        active_id = UUID(active.json()["id"])
        async with pipeline._session_factory() as session:
            active_document = await session.get(Document, active_id)
            active_job = await session.scalar(
                select(JobRecord).where(
                    JobRecord.payload["document_id"].astext == str(active_id)
                )
            )
            assert active_document is not None and active_job is not None
            active_document.status = "processing"
            active_document.lease_token = uuid4()
            active_document.lease_until = datetime.now(UTC) + timedelta(minutes=10)
            active_lease_token = active_document.lease_token
            active_job_id = active_job.id
            await session.commit()
        async with pipeline._session_factory() as session:
            active_event = await session.scalar(
                select(OutboxEvent).where(
                    OutboxEvent.aggregate_id == active_job_id,
                    OutboxEvent.dispatched_at.is_(None),
                )
            )
            assert active_event is not None
            active_event_id = active_event.id
        await _dispatch_specific_outbox_event(
            dispatcher, pipeline._session_factory, active_event_id
        )
        for _ in range(200):
            async with pipeline._session_factory() as session:
                active_job = await session.get(JobRecord, active_job_id)
                active_events = list(
                    await session.scalars(
                        select(OutboxEvent).where(
                            OutboxEvent.aggregate_id == active_job_id
                        )
                    )
                )
                if len(active_events) >= 2:
                    assert active_job is not None
                    assert active_job.status == "running" and active_job.attempts == 1
                    active_document = await session.get(Document, active_id)
                    assert active_document is not None
                    assert active_document.status == "processing"
                    assert active_document.lease_token == active_lease_token
                    break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("active document lease delivery was not deferred")
    finally:
        await publisher.close()
        await consumer.stop()
        connection = await aio_pika.connect_robust(rabbitmq_test_url)
        try:
            channel = await connection.channel()
            for queue_name, routing_key in (
                (
                    consumer_settings.query_queue,
                    consumer_settings.query_dead_letter_routing_key,
                ),
                (
                    consumer_settings.ingestion_queue,
                    consumer_settings.ingestion_dead_letter_routing_key,
                ),
            ):
                queue = await channel.declare_queue(
                    queue_name,
                    durable=True,
                    arguments={
                        "x-dead-letter-exchange": consumer_settings.dead_letter_exchange,
                        "x-dead-letter-routing-key": routing_key,
                    },
                )
                await queue.delete()
            for exchange_name in (
                consumer_settings.exchange,
                consumer_settings.dead_letter_exchange,
            ):
                resource = await channel.declare_exchange(
                    exchange_name, ExchangeType.DIRECT, durable=True
                )
                await resource.delete()
        finally:
            await connection.close()


@pytest.mark.asyncio
async def test_live_durable_ingestion_retries_to_terminal_without_promoting_failed_version(
    publication_app, rabbitmq_test_url: str, monkeypatch
) -> None:
    """A persistently failing worker converges after its bounded retries."""
    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    first = await client.post(
        "/api/v1/documents",
        files={"file": ("first.pdf", b"%PDF-first", "application/pdf")},
    )
    assert first.status_code == 201, first.text
    await pipeline.run(first.json()["id"])
    first_id = UUID(first.json()["id"])

    exchange = f"durable-ingestion-retry-{uuid4().hex}"
    consumer_settings = RabbitMQConsumerSettings(
        url=rabbitmq_test_url,
        exchange=exchange,
        dead_letter_exchange=f"{exchange}.dead",
        query_queue=f"{exchange}.queries",
        ingestion_queue=f"{exchange}.ingestion",
    )
    base_settings = get_settings()
    settings = replace(
        base_settings,
        messaging=replace(
            base_settings.messaging,
            rabbitmq_url=rabbitmq_test_url,
            exchange=exchange,
            dead_letter_exchange=consumer_settings.dead_letter_exchange,
        ),
    )
    app = client._transport.app
    app.state.settings = settings
    runtime = SimpleNamespace(
        session_factory=pipeline._session_factory,
        embedding_client=pipeline._embedding_client,
        llm_client=None,
        qdrant_store=pipeline._qdrant_store,
    )
    consumer = create_rabbitmq_consumers(
        consumer_settings,
        RabbitMQConsumerHandlers(
            context={
                "runtime": runtime,
                "document_storage": pipeline._storage,
                "settings": settings,
            },
            session_factory=pipeline._session_factory,
            durable_ingestion=True,
            query_worker=run_document_ingestion,
            ingestion_worker=run_document_ingestion,
            lease_seconds=30,
        ),
    )
    publisher = RabbitMQPublisher(exchange=exchange, url=rabbitmq_test_url)
    dispatcher = OutboxDispatcher(
        session_factory=pipeline._session_factory, publisher=publisher, batch_size=1
    )
    app.state.outbox_dispatch = SimpleNamespace(available=True)
    try:
        await consumer.start()
        await publisher.start()
        monkeypatch.setattr(
            ingestion_pipeline,
            "_extract_pdf",
            lambda _path: (_ for _ in ()).throw(RuntimeError("provider unavailable")),
        )
        failed_upload = await client.post(
            "/api/v1/documents",
            data={"source_key": first.json()["source_key"]},
            files={"file": ("broken.pdf", b"%PDF-broken", "application/pdf")},
        )
        assert failed_upload.status_code == 201, failed_upload.text
        failed_id = UUID(failed_upload.json()["id"])
        async with pipeline._session_factory() as session:
            failed_job = await session.scalar(
                select(JobRecord).where(
                    JobRecord.job_type == "ingestion",
                    JobRecord.payload["document_id"].astext == str(failed_id),
                )
            )
            assert failed_job is not None
            failed_event = await session.scalar(
                select(OutboxEvent).where(
                    OutboxEvent.aggregate_id == failed_job.id,
                    OutboxEvent.dispatched_at.is_(None),
                )
            )
            assert failed_event is not None
            failed_event_id = failed_event.id
        await _dispatch_specific_outbox_event(
            dispatcher, pipeline._session_factory, failed_event_id
        )

        job_id: UUID | None = None
        for _ in range(200):
            async with pipeline._session_factory() as session:
                job = await session.scalar(
                    select(JobRecord).where(
                        JobRecord.job_type == "ingestion",
                        JobRecord.payload["document_id"].astext == str(failed_id),
                    )
                )
                if job is not None and job.status == "queued" and job.attempts == 1:
                    job_id = job.id
                    break
            await asyncio.sleep(0.05)
        assert job_id is not None, "failed attempt should enqueue a durable retry"

        # Make retry deliveries immediately eligible without changing lifecycle
        # state; the broker still receives each delivery via the real outbox.
        for expected_attempt in (2, 3):
            async with pipeline._session_factory() as session:
                job = await session.get(JobRecord, job_id)
                assert job is not None and job.status == "queued"
                job.available_at = datetime.now(UTC) - timedelta(seconds=1)
                events = list(
                    await session.scalars(
                        select(OutboxEvent).where(
                            OutboxEvent.aggregate_id == job_id,
                            OutboxEvent.dispatched_at.is_(None),
                        )
                    )
                )
                assert events
                for event in events:
                    event.available_at = datetime.now(UTC) - timedelta(seconds=1)
                await session.commit()
            await _dispatch_specific_outbox_event(
                dispatcher, pipeline._session_factory, events[0].id
            )
            terminal: tuple[str, int] | None = None
            for _ in range(200):
                async with pipeline._session_factory() as session:
                    job = await session.get(JobRecord, job_id)
                    if job is not None:
                        terminal = (job.status, job.attempts)
                # queued means the attempt failed and the next retry intent
                # has committed; continue until attempts are exhausted.
                if terminal == ("queued", expected_attempt):
                    break
                await asyncio.sleep(0.05)
            if expected_attempt == 2:
                assert terminal == ("queued", 2)

        terminal = None
        for _ in range(200):
            async with pipeline._session_factory() as session:
                job = await session.get(JobRecord, job_id)
                if job is not None:
                    terminal = (job.status, job.attempts)
            if terminal == ("failed", 3):
                break
            await asyncio.sleep(0.05)
        assert terminal == ("failed", 3)
        async with pipeline._session_factory() as session:
            old = await session.get(Document, first_id)
            failed = await session.get(Document, failed_id)
            assert old is not None and old.status == "ready" and old.is_current
            assert (
                failed is not None
                and failed.status == "failed"
                and not failed.is_current
            )
    finally:
        await publisher.close()
        await consumer.stop()
        connection = await aio_pika.connect_robust(rabbitmq_test_url)
        try:
            channel = await connection.channel()
            for queue_name, routing_key in (
                (
                    consumer_settings.query_queue,
                    consumer_settings.query_dead_letter_routing_key,
                ),
                (
                    consumer_settings.ingestion_queue,
                    consumer_settings.ingestion_dead_letter_routing_key,
                ),
            ):
                queue = await channel.declare_queue(
                    queue_name,
                    durable=True,
                    arguments={
                        "x-dead-letter-exchange": consumer_settings.dead_letter_exchange,
                        "x-dead-letter-routing-key": routing_key,
                    },
                )
                await queue.delete()
            for exchange_name in (
                consumer_settings.exchange,
                consumer_settings.dead_letter_exchange,
            ):
                resource = await channel.declare_exchange(
                    exchange_name, ExchangeType.DIRECT, durable=True
                )
                await resource.delete()
        finally:
            await connection.close()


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
async def test_failed_newer_upload_leaves_older_successful_version_retrievable(
    publication_app, monkeypatch
) -> None:
    client, pipeline, _, release, _, _, _, _, _ = publication_app
    release.set()
    owner_id = client._transport.app.state.test_owner_id
    client._transport.app.state.outbox_dispatch = SimpleNamespace(available=True)
    older = await client.post(
        "/api/v1/documents",
        files={"file": ("older.pdf", b"%PDF-older", "application/pdf")},
    )
    assert older.status_code == 201, older.text
    newer = await client.post(
        "/api/v1/documents",
        data={"source_key": older.json()["source_key"]},
        files={"file": ("newer.pdf", b"%PDF-newer", "application/pdf")},
    )
    assert older.status_code == newer.status_code == 201

    original_extract = ingestion_pipeline._extract_pdf
    monkeypatch.setattr(
        ingestion_pipeline,
        "_extract_pdf",
        lambda _path: (_ for _ in ()).throw(RuntimeError("simulated newer failure")),
    )
    with pytest.raises(RuntimeError, match="simulated newer failure"):
        await pipeline.run(newer.json()["id"])

    monkeypatch.setattr(ingestion_pipeline, "_extract_pdf", original_extract)
    await pipeline.run(older.json()["id"])

    old_document = (await client.get(f"/api/v1/documents/{older.json()['id']}")).json()
    new_document = (await client.get(f"/api/v1/documents/{newer.json()['id']}")).json()
    assert old_document["status"] == "ready"
    assert old_document["is_current"] is True
    assert new_document["status"] == "failed"
    assert new_document["is_current"] is False

    results = await client._transport.app.state.qdrant_store.hybrid_search(
        owner_id=str(owner_id),
        query_text="example passage retrieval",
        dense_vector=[1.0, 0.0],
    )
    assert [point.payload["document_id"] for point in results if point.payload] == [
        older.json()["id"]
    ]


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
async def test_publishing_artifacts_reject_point_missing_dense_vector(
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

    async def crash_before_promotion(*_args, **_kwargs):
        raise _SimulatedCrash("simulated worker SIGKILL before promotion")

    monkeypatch.setattr(pipeline, "_finalize_publication", crash_before_promotion)
    with pytest.raises(_SimulatedCrash):
        await pipeline.run(v2_id)

    evidence = await _qdrant_points_for_document(pipeline._qdrant_store, v2_id)
    assert len(evidence) == 1
    await pipeline._qdrant_store.client.delete_vectors(
        pipeline._qdrant_store.collection,
        points=[evidence[0].id],
        vectors=["dense"],
        wait=True,
    )

    async with pipeline._session_factory() as session:
        rows = list(
            await session.scalars(
                select(Evidence).where(Evidence.document_id == UUID(v2_id))
            )
        )
        expected_ids = [row.id for row in rows]
    assert (
        await pipeline._verify_publishing_artifacts(UUID(v2_id), expected_ids) is False
    )
    current = (await client.get(f"/api/v1/documents/{v1_id}")).json()
    pending = (await client.get(f"/api/v1/documents/{v2_id}")).json()
    assert current["is_current"] is True
    assert pending["status"] == "publishing"
    assert pending["is_current"] is False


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
