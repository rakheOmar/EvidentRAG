from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select, text

from app.api.dependencies import get_owner_id
from app.infrastructure.db.models import Document, JobRecord, OutboxEvent, Source
from app.infrastructure.storage.local import LocalDocumentStorage

pytestmark = pytest.mark.integration


class _DocumentStorage:
    def __init__(self) -> None:
        self.writes: dict[str, bytes] = {}

    def key_for_original(self, document_id: UUID, filename: str) -> str:
        return f"originals/{document_id}.pdf"

    def write(self, key: str, content: bytes) -> None:
        self.writes[key] = content


class _QdrantStore:
    def __init__(self) -> None:
        self.eligibility_calls: list[tuple[str, bool]] = []

    async def set_document_eligibility(self, document_id: str, eligible: bool) -> None:
        self.eligibility_calls.append((document_id, eligible))


def _configure_document_dependencies(
    client,
) -> tuple[_DocumentStorage, _QdrantStore]:
    storage = _DocumentStorage()
    qdrant_store = _QdrantStore()
    client.app.state.outbox_dispatch = SimpleNamespace(available=True)
    client.app.state.document_storage = storage
    client.app.state.qdrant_store = qdrant_store
    return storage, qdrant_store


def _override_owner(client, monkeypatch, owner_id: str) -> None:
    monkeypatch.setitem(client.app.dependency_overrides, get_owner_id, lambda: owner_id)


def _upload(client) -> dict[str, object]:
    response = client.post(
        "/api/v1/documents",
        files={"file": ("handbook.pdf", b"%PDF-1.7\ncontent", "application/pdf")},
    )

    assert response.status_code == 201
    return response.json()


def _set_document_status(client, document_id: str, status: str) -> None:
    session_factory = client.app.state.session_factory

    async def _persist() -> None:
        async with session_factory() as session:
            document = await session.get(Document, UUID(document_id))
            assert document is not None
            document.status = status
            document.is_current = status == "ready"
            await session.commit()

    client.portal.call(_persist)


def _count_jobs(client) -> int:
    async def _count() -> int:
        async with client.app.state.session_factory() as session:
            return len(list(await session.scalars(select(JobRecord))))

    return client.portal.call(_count)


def test_document_upload_validates_pdf_inputs(client) -> None:
    _configure_document_dependencies(client)

    unsupported = client.post(
        "/api/v1/documents",
        files={"file": ("notes.txt", b"text", "text/plain")},
    )
    invalid = client.post(
        "/api/v1/documents",
        files={"file": ("notes.pdf", b"not a pdf", "application/pdf")},
    )
    missing = client.post("/api/v1/documents")

    assert unsupported.status_code == 415
    assert unsupported.json()["error"]["code"] == "unsupported_media_type"
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "bad_request"
    assert missing.status_code == 422
    assert missing.json()["error"]["code"] == "validation_error"


@pytest.mark.parametrize(
    "filename", ["../notes.pdf", "folder\\notes.pdf", "a" * 252 + ".pdf"]
)
def test_document_upload_rejects_unsafe_filenames(client, filename: str) -> None:
    storage, _ = _configure_document_dependencies(client)

    response = client.post(
        "/api/v1/documents",
        files={"file": (filename, b"%PDF-1.7\ncontent", "application/pdf")},
    )

    assert response.status_code == 400
    assert not storage.writes


def test_document_upload_list_and_detail(client) -> None:
    storage, _ = _configure_document_dependencies(client)
    uploaded = _upload(client)
    document_id = uploaded["document_id"]
    assert isinstance(document_id, str)

    assert uploaded["id"] == document_id
    assert uploaded["status"] == "queued"

    async def _assert_job() -> None:
        async with client.app.state.session_factory() as session:
            job = await session.scalar(
                select(JobRecord).where(JobRecord.job_type == "ingestion")
            )
            assert job is not None
            assert job.payload["document_id"] == document_id
            UUID(job.payload["trace_context"]["x-request-id"])

    client.portal.call(_assert_job)
    assert list(storage.writes.values()) == [b"%PDF-1.7\ncontent"]

    listing = client.get("/api/v1/documents")
    detail = client.get(f"/api/v1/documents/{document_id}")

    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["document_id"] == document_id
    assert detail.status_code == 200
    assert detail.json()["id"] == document_id


def test_document_upload_commits_job_and_outbox(client) -> None:
    _configure_document_dependencies(client)
    configured_retry_attempts = 7
    client.app.state.settings = replace(
        client.app.state.settings,
        ingestion=replace(
            client.app.state.settings.ingestion,
            retry_attempts=configured_retry_attempts,
        ),
    )
    uploaded = _upload(client)
    document_id = UUID(str(uploaded["document_id"]))

    async def _assert_durable_intent() -> None:
        async with client.app.state.session_factory() as session:
            document = await session.get(Document, document_id)
            job = await session.scalar(
                select(JobRecord).where(JobRecord.job_type == "ingestion")
            )
            event = (
                await session.scalar(
                    select(OutboxEvent).where(OutboxEvent.aggregate_id == job.id)
                )
                if job is not None
                else None
            )
            assert document is not None and document.status == "queued"
            assert job is not None and job.payload["document_id"] == str(document_id)
            assert job.max_attempts == configured_retry_attempts
            assert event is not None

    client.portal.call(_assert_durable_intent)


def test_ingestion_admission_rejects_upload_before_side_effects(
    client, monkeypatch
) -> None:
    owner_id = "admission-owner"
    _override_owner(client, monkeypatch, owner_id)
    storage, _ = _configure_document_dependencies(client)
    client.app.state.settings = replace(
        client.app.state.settings,
        messaging=replace(
            client.app.state.settings.messaging,
            ingestion_admission_enabled=True,
            ingestion_global_limit=1,
            ingestion_per_owner_limit=1,
        ),
    )
    _upload(client)
    before_writes = dict(storage.writes)

    rejected = client.post(
        "/api/v1/documents",
        files={"file": ("second.pdf", b"%PDF-1.7\nsecond", "application/pdf")},
    )

    assert rejected.status_code == 429
    assert storage.writes == before_writes

    async def _assert_one_document_and_job() -> None:
        async with client.app.state.session_factory() as session:
            assert len(list(await session.scalars(select(Document)))) == 1
            jobs = list(await session.scalars(select(JobRecord)))
            assert len(jobs) == 1
            assert jobs[0].owner_id == owner_id

    client.portal.call(_assert_one_document_and_job)


def test_ingestion_admission_enforces_per_owner_cap_without_blocking_other_owner(
    client, monkeypatch
) -> None:
    first_owner = "per-owner-admission-first"
    second_owner = "per-owner-admission-second"
    _override_owner(client, monkeypatch, first_owner)
    _configure_document_dependencies(client)
    client.app.state.settings = replace(
        client.app.state.settings,
        messaging=replace(
            client.app.state.settings.messaging,
            ingestion_admission_enabled=True,
            ingestion_global_limit=3,
            ingestion_per_owner_limit=1,
        ),
    )

    first = client.post(
        "/api/v1/documents",
        files={"file": ("first.pdf", b"%PDF-1.7\nfirst", "application/pdf")},
    )
    rejected = client.post(
        "/api/v1/documents",
        files={"file": ("second.pdf", b"%PDF-1.7\nsecond", "application/pdf")},
    )
    _override_owner(client, monkeypatch, second_owner)
    accepted_for_second_owner = client.post(
        "/api/v1/documents",
        files={"file": ("third.pdf", b"%PDF-1.7\nthird", "application/pdf")},
    )

    assert first.status_code == 201
    assert rejected.status_code == 429
    assert accepted_for_second_owner.status_code == 201

    async def _assert_owners_and_counts() -> None:
        async with client.app.state.session_factory() as session:
            jobs = list(await session.scalars(select(JobRecord)))
            assert len(jobs) == 2
            assert {job.owner_id for job in jobs} == {first_owner, second_owner}
            documents = list(await session.scalars(select(Document)))
            assert len(documents) == 2

    client.portal.call(_assert_owners_and_counts)


def test_ingestion_admission_counts_queued_jobs_against_retry(
    client, monkeypatch
) -> None:
    _override_owner(client, monkeypatch, "retry-admission-owner")
    _configure_document_dependencies(client)
    client.app.state.settings = replace(
        client.app.state.settings,
        messaging=replace(
            client.app.state.settings.messaging,
            ingestion_admission_enabled=True,
            ingestion_global_limit=1,
            ingestion_per_owner_limit=1,
        ),
    )
    document_id = str(_upload(client)["document_id"])

    async def _make_retryable_and_capture_jobs() -> int:
        async with client.app.state.session_factory() as session:
            document = await session.get(Document, UUID(document_id))
            assert document is not None
            document.status = "failed"
            jobs = list(await session.scalars(select(JobRecord)))
            assert len(jobs) == 1
            jobs[0].status = "failed"
            await session.commit()
            return len(jobs)

    assert client.portal.call(_make_retryable_and_capture_jobs) == 1
    _upload(client)
    before_jobs = _count_jobs(client)

    rejected = client.post(f"/api/v1/documents/{document_id}/retries")

    assert rejected.status_code == 429
    assert _count_jobs(client) == before_jobs


def test_concurrent_independent_uploads_respect_global_admission_cap(
    client, monkeypatch
) -> None:
    owner_id = "concurrent-admission-owner"
    _override_owner(client, monkeypatch, owner_id)
    _configure_document_dependencies(client)
    client.app.state.settings = replace(
        client.app.state.settings,
        messaging=replace(
            client.app.state.settings.messaging,
            ingestion_admission_enabled=True,
            ingestion_global_limit=1,
            ingestion_per_owner_limit=1,
        ),
    )

    async def _submit_independently() -> list[int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app), base_url="http://test"
        ) as api:
            responses = await asyncio.gather(
                api.post(
                    "/api/v1/documents",
                    files={
                        "file": ("first.pdf", b"%PDF-1.7\nfirst", "application/pdf")
                    },
                ),
                api.post(
                    "/api/v1/documents",
                    files={
                        "file": ("second.pdf", b"%PDF-1.7\nsecond", "application/pdf")
                    },
                ),
            )
            accepted = [
                response for response in responses if response.status_code == 201
            ]
            rejected = [
                response for response in responses if response.status_code == 429
            ]
            assert len(accepted) == 1
            assert len(rejected) == 1
            document_id = UUID(accepted[0].json()["document_id"])

            async with client.app.state.session_factory() as session:
                document = await session.get(Document, document_id)
                jobs = list(await session.scalars(select(JobRecord)))
                assert document is not None
                assert document.status == "queued"
                assert len(jobs) == 1
                assert jobs[0].owner_id == owner_id
                document.status = "failed"
                await session.commit()
            retry = await api.post(f"/api/v1/documents/{document_id}/retries")
        assert retry.status_code == 429
        async with client.app.state.session_factory() as session:
            jobs = list(await session.scalars(select(JobRecord)))
            assert len(jobs) == 1
            assert jobs[0].owner_id == owner_id
        return sorted(response.status_code for response in responses)

    assert client.portal.call(_submit_independently) == [201, 429]


def test_document_api_scopes_sources_to_trusted_demo_owner(client) -> None:
    _configure_document_dependencies(client)

    uploaded = _upload(client)
    source_id = uploaded["source_id"]
    foreign_document_id = UUID("00000000-0000-0000-0000-000000000001")

    async def _create_foreign_document() -> str:
        async with client.app.state.session_factory() as session:
            source = await session.get(Source, UUID(str(source_id)))
            assert source is not None
            assert source.owner_id == "demo-owner"
            foreign_source = Source(
                owner_id="somebody-else",
                source_key="foreign-source",
                title="Foreign",
            )
            session.add(foreign_source)
            session.add(
                Document(
                    id=foreign_document_id,
                    source=foreign_source,
                    title="Foreign",
                    slug="foreign-document",
                    source_path="foreign.pdf",
                    content_hash="foreign-hash",
                    page_count=0,
                    status="failed",
                )
            )
            await session.commit()
            return foreign_source.source_key

    foreign_source_key = client.portal.call(_create_foreign_document)

    listing = client.get("/api/v1/documents?owner_id=somebody-else")
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["id"] == uploaded["id"]
    assert client.get(f"/api/v1/documents/{foreign_document_id}").status_code == 404
    assert (
        client.post(f"/api/v1/documents/{foreign_document_id}/retries").status_code
        == 404
    )
    assert client.delete(f"/api/v1/documents/{foreign_document_id}").status_code == 404
    assert (
        client.get(f"/api/v1/documents/{foreign_document_id}/assets/0.png").status_code
        == 404
    )
    upload = client.post(
        "/api/v1/documents",
        data={"source_key": foreign_source_key},
        files={"file": ("handbook.pdf", b"%PDF-1.7\ncontent", "application/pdf")},
    )
    assert upload.status_code == 404


def test_document_retry_and_delete_tombstones_source(client) -> None:
    _, qdrant_store = _configure_document_dependencies(client)
    configured_retry_attempts = 7
    client.app.state.settings = replace(
        client.app.state.settings,
        ingestion=replace(
            client.app.state.settings.ingestion,
            retry_attempts=configured_retry_attempts,
        ),
    )
    uploaded = _upload(client)
    document_id = uploaded["document_id"]
    assert isinstance(document_id, str)
    _set_document_status(client, document_id, "failed")

    async def _initial_job_id() -> UUID:
        async with client.app.state.session_factory() as session:
            job = await session.scalar(
                select(JobRecord).where(
                    JobRecord.job_type == "ingestion",
                    JobRecord.payload["document_id"].astext == document_id,
                )
            )
            assert job is not None
            return job.id

    initial_job_id = client.portal.call(_initial_job_id)

    retry = client.post(f"/api/v1/documents/{document_id}/retries")

    assert retry.status_code == 200
    assert retry.json()["status"] == "queued"

    async def _assert_retry_job() -> None:
        async with client.app.state.session_factory() as session:
            jobs = list(
                await session.scalars(
                    select(JobRecord).where(JobRecord.job_type == "ingestion")
                )
            )
            assert len(jobs) == 2
            retry_job = next(job for job in jobs if job.id != initial_job_id)
            assert retry_job.payload["document_id"] == document_id
            assert retry_job.max_attempts == configured_retry_attempts

    client.portal.call(_assert_retry_job)

    deleted = client.delete(f"/api/v1/documents/{document_id}")
    missing = client.delete("/api/v1/documents/00000000-0000-0000-0000-000000000000")

    assert deleted.status_code == 204
    assert missing.status_code == 404
    assert qdrant_store.eligibility_calls == [(document_id, False)]

    session_factory = client.app.state.session_factory

    async def _assert_tombstone() -> None:
        async with session_factory() as session:
            document = await session.get(Document, UUID(document_id))
            assert document is not None
            source = await session.scalar(
                select(Source).where(Source.id == document.source_id)
            )
            assert document.status == "deleted"
            assert document.is_current is False
            assert source is not None
            assert source.deleted_at is not None

    client.portal.call(_assert_tombstone)


def test_concurrent_document_retries_enqueue_only_once(client) -> None:
    _configure_document_dependencies(client)
    document_id = str(_upload(client)["document_id"])
    _set_document_status(client, document_id, "failed")

    async def _retry_concurrently() -> list[int]:
        async with client.app.state.session_factory() as session:
            await session.execute(
                text("""
                    CREATE FUNCTION delay_document_retry() RETURNS trigger AS $$
                    BEGIN
                        IF OLD.status = 'failed' AND NEW.status = 'queued' THEN
                            PERFORM pg_sleep(0.5);
                        END IF;
                        RETURN NEW;
                    END;
                    $$ LANGUAGE plpgsql
                """)
            )
            await session.execute(
                text("""
                    CREATE TRIGGER delay_document_retry
                    BEFORE UPDATE ON documents FOR EACH ROW
                    EXECUTE FUNCTION delay_document_retry()
                """)
            )
            await session.commit()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app), base_url="http://test"
        ) as api:
            try:
                responses = await asyncio.gather(
                    api.post(f"/api/v1/documents/{document_id}/retries"),
                    api.post(f"/api/v1/documents/{document_id}/retries"),
                )
            finally:
                async with client.app.state.session_factory() as session:
                    await session.execute(
                        text("DROP TRIGGER IF EXISTS delay_document_retry ON documents")
                    )
                    await session.execute(
                        text("DROP FUNCTION IF EXISTS delay_document_retry()")
                    )
                    await session.commit()
        return sorted(response.status_code for response in responses)

    assert client.portal.call(_retry_concurrently) == [200, 409]


def test_document_asset_serves_requested_png(client, tmp_path) -> None:
    _configure_document_dependencies(client)
    storage = LocalDocumentStorage(str(tmp_path))
    client.app.state.document_storage = storage
    uploaded = _upload(client)
    document_id = uploaded["document_id"]
    assert isinstance(document_id, str)

    asset_bytes = b"\x89PNG\r\n\x1a\n"
    storage.write(f"assets/{document_id}/0.png", asset_bytes)

    served = client.get(f"/api/v1/documents/{document_id}/assets/0.png")
    missing = client.get(f"/api/v1/documents/{document_id}/assets/9.png")

    assert served.status_code == 200
    assert served.headers["content-type"] == "image/png"
    assert served.content == asset_bytes
    assert missing.status_code == 404


def test_document_retry_accepts_repairable_and_rejects_active_ready_deleted(
    client,
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    _configure_document_dependencies(client)
    session_factory = client.app.state.session_factory

    def _set_state(
        doc_id: str,
        *,
        status: str,
        lease_token=None,
        lease_until=None,
        updated_at=None,
    ) -> None:
        async def _persist() -> None:
            async with session_factory() as session:
                doc = await session.get(Document, UUID(doc_id))
                assert doc is not None
                doc.status = status
                doc.is_current = status in {"ready", "ready_with_warnings"}
                doc.lease_token = lease_token
                doc.lease_until = lease_until
                if updated_at is not None:
                    doc.updated_at = updated_at
                await session.commit()

        client.portal.call(_persist)

    now = datetime.now(UTC)
    doc_id = str(_upload(client)["document_id"])

    assert client.post(f"/api/v1/documents/{doc_id}/retries").status_code == 409

    for active_status in ("processing", "publishing"):
        _set_state(
            doc_id,
            status=active_status,
            lease_token=uuid4(),
            lease_until=now + timedelta(minutes=10),
        )
        assert client.post(f"/api/v1/documents/{doc_id}/retries").status_code == 409

    for ready_status in ("ready", "ready_with_warnings"):
        _set_state(doc_id, status=ready_status)
        assert client.post(f"/api/v1/documents/{doc_id}/retries").status_code == 409

    for repairable_status in ("processing", "publishing"):
        _set_state(
            doc_id,
            status=repairable_status,
            lease_token=uuid4(),
            lease_until=now - timedelta(seconds=5),
        )
        retried = client.post(f"/api/v1/documents/{doc_id}/retries")
        assert retried.status_code == 200
        assert retried.json()["status"] == "queued"

    assert client.delete(f"/api/v1/documents/{doc_id}").status_code == 204
    assert client.post(f"/api/v1/documents/{doc_id}/retries").status_code == 409


def test_concurrent_expired_publishing_retries_enqueue_only_once(client) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    _configure_document_dependencies(client)
    document_id = str(_upload(client)["document_id"])

    async def _prepare_and_retry() -> list[int]:
        async with client.app.state.session_factory() as session:
            doc = await session.get(Document, UUID(document_id))
            assert doc is not None
            doc.status = "publishing"
            doc.lease_token = uuid4()
            doc.lease_until = datetime.now(UTC) - timedelta(seconds=10)
            await session.execute(
                text("""
                    CREATE FUNCTION delay_publishing_retry() RETURNS trigger AS $$
                    BEGIN
                        IF OLD.status = 'publishing' AND NEW.status = 'queued' THEN
                            PERFORM pg_sleep(0.5);
                        END IF;
                        RETURN NEW;
                    END;
                    $$ LANGUAGE plpgsql
                """)
            )
            await session.execute(
                text("""
                    CREATE TRIGGER delay_publishing_retry
                    BEFORE UPDATE ON documents FOR EACH ROW
                    EXECUTE FUNCTION delay_publishing_retry()
                """)
            )
            await session.commit()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app), base_url="http://test"
        ) as api:
            try:
                responses = await asyncio.gather(
                    api.post(f"/api/v1/documents/{document_id}/retries"),
                    api.post(f"/api/v1/documents/{document_id}/retries"),
                )
            finally:
                async with client.app.state.session_factory() as session:
                    await session.execute(
                        text(
                            "DROP TRIGGER IF EXISTS delay_publishing_retry ON documents"
                        )
                    )
                    await session.execute(
                        text("DROP FUNCTION IF EXISTS delay_publishing_retry()")
                    )
                    await session.commit()
        return sorted(response.status_code for response in responses)

    assert client.portal.call(_prepare_and_retry) == [200, 409]
