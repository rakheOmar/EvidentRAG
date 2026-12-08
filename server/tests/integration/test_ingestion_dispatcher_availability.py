from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import pytest
from sqlalchemy import func, select

from app.infrastructure.db.models import Document, JobRecord, Source

pytestmark = pytest.mark.integration


class _RecordingStorage:
    def __init__(self, storage) -> None:
        self.storage = storage
        self.writes: list[str] = []

    def key_for_original(self, document_id, filename: str) -> str:
        return self.storage.key_for_original(document_id, filename)

    def write(self, key: str, content: bytes) -> None:
        self.writes.append(key)
        self.storage.write(key, content)


def _enable_durable_ingestion_without_dispatcher(client) -> None:
    settings = client.app.state.settings
    client.app.state.settings = replace(
        settings,
        messaging=replace(settings.messaging, durable_ingestion_dispatch=True),
    )
    client.app.state.job_queue = None
    client.app.state.outbox_dispatch = None


def _counts(client) -> tuple[int, int, int]:
    async def _load() -> tuple[int, int, int]:
        async with client.app.state.session_factory() as session:
            sources = await session.scalar(select(func.count()).select_from(Source))
            documents = await session.scalar(select(func.count()).select_from(Document))
            jobs = await session.scalar(select(func.count()).select_from(JobRecord))
            return int(sources or 0), int(documents or 0), int(jobs or 0)

    return client.portal.call(_load)


def test_durable_upload_is_rejected_before_side_effects_without_dispatcher(
    client,
) -> None:
    _enable_durable_ingestion_without_dispatcher(client)
    storage = _RecordingStorage(client.app.state.document_storage)
    client.app.state.document_storage = storage
    before = _counts(client)

    response = client.post(
        "/api/v1/documents",
        files={"file": ("unavailable.pdf", b"%PDF-1.7\ncontent", "application/pdf")},
    )

    assert response.status_code == 503
    assert _counts(client) == before
    assert storage.writes == []


def test_durable_retry_is_rejected_before_state_change_without_dispatcher(
    client,
) -> None:
    settings = client.app.state.settings
    client.app.state.settings = replace(
        settings,
        messaging=replace(settings.messaging, durable_ingestion_dispatch=False),
    )

    class _Queue:
        async def enqueue_job(self, *args, **kwargs) -> None:
            return None

    client.app.state.job_queue = _Queue()
    created = client.post(
        "/api/v1/documents",
        files={"file": ("retry.pdf", b"%PDF-1.7\ncontent", "application/pdf")},
    )
    assert created.status_code == 201, created.text
    document_id = UUID(created.json()["document_id"])

    async def _mark_failed() -> None:
        async with client.app.state.session_factory() as session:
            document = await session.get(Document, document_id)
            assert document is not None
            document.status = "failed"
            await session.commit()

    client.portal.call(_mark_failed)
    client.app.state.settings = replace(
        settings,
        messaging=replace(settings.messaging, durable_ingestion_dispatch=True),
    )
    client.app.state.job_queue = None
    client.app.state.outbox_dispatch = None
    before = _counts(client)

    response = client.post(f"/api/v1/documents/{document_id}/retries")

    assert response.status_code == 503
    assert _counts(client) == before

    async def _document_status() -> str:
        async with client.app.state.session_factory() as session:
            document = await session.get(Document, document_id)
            assert document is not None
            return document.status

    assert client.portal.call(_document_status) == "failed"
