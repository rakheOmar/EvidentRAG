from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.application.ingestion.pipeline import (
    DocumentIngestionPipeline,
    _extract_docling_chunks,
    _nearest_text_chunk_index,
    _processing_lease_active,
)


class _SessionContext:
    def __init__(self, document) -> None:
        self.document = document
        self.source = SimpleNamespace(owner_id="test-owner", deleted_at=None)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def get(self, model, document_id):
        if model.__name__ == "Source":
            return self.source
        return self.document

    async def scalar(self, statement):
        return self.source

    async def scalars(self, statement):
        return [self.document]

    async def refresh(self, document) -> None:
        pass

    async def execute(self, statement) -> None:
        pass

    async def commit(self) -> None:
        pass


@pytest.mark.asyncio
async def test_ingestion_progress_updates_document_in_db() -> None:
    document_id = uuid4()
    document = SimpleNamespace(
        id=document_id,
        ingestion_progress=None,
    )
    session = _SessionContext(document)
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: session,
        embedding_client=None,
        llm_client=None,
        qdrant_store=None,
        storage=None,
    )

    await pipeline._update_progress(document_id, 45)

    assert document.ingestion_progress == 45


@pytest.mark.asyncio
async def test_text_only_visual_caption_failure_degrades_instead_of_failing() -> None:
    class TextOnlyLLM:
        async def generate(self, messages) -> str:
            request = httpx.Request(
                "POST", "http://optiplex-3020:8081/v1/chat/completions"
            )
            response = httpx.Response(
                400,
                request=request,
                json={
                    "error": {
                        "message": "Non-fallback error",
                        "type": "invalid_request",
                    }
                },
            )
            raise httpx.HTTPStatusError(
                "400 Bad Request", request=request, response=response
            )

    pipeline = DocumentIngestionPipeline(
        session_factory=None,
        embedding_client=None,
        llm_client=TextOnlyLLM(),
        qdrant_store=None,
        storage=None,
    )

    caption = await pipeline._caption_image(b"png")

    assert caption is None


def test_docling_chunks_preserve_page_and_section_provenance(monkeypatch) -> None:
    chunk = SimpleNamespace(
        text="Users may request access through the portal.",
        meta=SimpleNamespace(
            headings=["Handbook", "Access"],
            origin=SimpleNamespace(page_no=7),
            doc_items=[],
        ),
    )
    monkeypatch.setattr(
        "app.application.ingestion.pipeline._create_chunker",
        lambda: SimpleNamespace(chunk=lambda _document: [chunk]),
    )

    chunks = _extract_docling_chunks(object(), "Security Guide")

    assert len(chunks) == 1
    assert chunks[0].content == "Users may request access through the portal."
    assert chunks[0].page == 7
    assert chunks[0].context_header == (
        "Passage from Security Guide, section Handbook > Access, page 7."
    )


def test_processing_lease_distinguishes_active_and_abandoned_jobs() -> None:
    now = datetime.now(UTC)

    assert _processing_lease_active(
        SimpleNamespace(updated_at=now - timedelta(seconds=30)), 60
    )
    assert not _processing_lease_active(
        SimpleNamespace(updated_at=now - timedelta(seconds=90)), 60
    )


@pytest.mark.parametrize(
    ("visual_index", "text_count", "visual_count", "expected_index"),
    [
        (0, 4, 2, 0),
        (1, 4, 2, 2),
        (0, 0, 2, None),
    ],
    ids=["first-visual", "last-visual", "no-text-chunks"],
)
def test_visuals_are_associated_with_nearest_text_chunk_by_source_order(
    visual_index: int,
    text_count: int,
    visual_count: int,
    expected_index: int | None,
) -> None:
    assert (
        _nearest_text_chunk_index(visual_index, text_count, visual_count)
        == expected_index
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_current", "expected_eligibility"),
    [(True, True), (False, False)],
    ids=["current-document", "historical-document"],
)
async def test_ready_ingestion_updates_qdrant_eligibility_without_reingesting(
    is_current: bool,
    expected_eligibility: bool,
) -> None:
    document_id = uuid4()
    document = SimpleNamespace(
        id=document_id,
        source_id=uuid4(),
        status="ready",
        is_current=is_current,
    )
    qdrant = _Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: _SessionContext(document),
        embedding_client=None,
        llm_client=None,
        qdrant_store=qdrant,
        storage=None,
    )

    await pipeline.run(str(document_id))

    assert qdrant.eligibility_calls == [(str(document_id), expected_eligibility)]


class _Qdrant:
    def __init__(self) -> None:
        self.eligibility_calls: list[tuple[str, bool]] = []

    async def set_document_eligibility(self, document_id: str, eligible: bool) -> None:
        self.eligibility_calls.append((document_id, eligible))


@pytest.mark.asyncio
async def test_abandoned_processing_does_not_destroy_a_live_attempt() -> None:
    document_id = uuid4()
    document = SimpleNamespace(
        id=document_id,
        source_id=uuid4(),
        status="processing",
        is_current=False,
        updated_at=datetime.now(UTC) - timedelta(hours=1),
    )

    class Qdrant(_Qdrant):
        async def delete_document_points(self, document_id: str) -> None:
            pytest.fail("an unfenced attempt must not delete document points")

    class Storage:
        def delete_tree(self, key: str) -> None:
            pytest.fail("an unfenced attempt must not delete document assets")

    qdrant = Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: _SessionContext(document),
        embedding_client=None,
        llm_client=None,
        qdrant_store=qdrant,
        storage=Storage(),
    )

    with pytest.raises(RuntimeError, match="requires coordinated repair"):
        await pipeline.run(str(document_id))

    assert document.status == "processing"
    assert qdrant.eligibility_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [timedelta(seconds=1), timedelta(hours=1)])
async def test_publication_retry_requires_coordinated_repair(age: timedelta) -> None:
    document_id = uuid4()
    document = SimpleNamespace(
        id=document_id,
        source_id=uuid4(),
        status="publishing",
        is_current=False,
        warnings=[],
        updated_at=datetime.now(UTC) - age,
        storage_key="document.pdf",
    )
    previous = SimpleNamespace(
        id=uuid4(), source_id=document.source_id, status="ready", is_current=True
    )

    class Session(_SessionContext):
        async def scalars(self, statement):
            return [previous]

        async def execute(self, statement):
            pass

    class Qdrant(_Qdrant):
        def __init__(self) -> None:
            super().__init__()
            self.deleted: list[str] = []

        async def delete_document_points(self, document_id: str) -> None:
            self.deleted.append(document_id)

    class Storage:
        def delete_tree(self, key: str) -> None:
            pass

        def path(self, key: str):
            raise RuntimeError("document unavailable for rebuild")

    qdrant = Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: Session(document),
        embedding_client=None,
        llm_client=None,
        qdrant_store=qdrant,
        storage=Storage(),
    )

    with pytest.raises(RuntimeError, match="publication requires coordinated repair"):
        await pipeline.run(str(document_id))

    assert previous.is_current
    assert not document.is_current
    assert document.status == "publishing"
    assert qdrant.deleted == []
    assert qdrant.eligibility_calls == []


@pytest.mark.asyncio
async def test_ready_redelivery_releases_source_session_before_reconciliation() -> None:
    document_id = uuid4()
    document = SimpleNamespace(
        id=document_id,
        source_id=uuid4(),
        status="ready",
        is_current=True,
    )
    open_sessions = 0
    max_open_sessions = 0

    class TrackingSession(_SessionContext):
        async def __aenter__(self):
            nonlocal open_sessions, max_open_sessions
            open_sessions += 1
            max_open_sessions = max(max_open_sessions, open_sessions)
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            nonlocal open_sessions
            open_sessions -= 1

    class Qdrant(_Qdrant):
        async def set_document_eligibility(
            self, document_id: str, eligible: bool
        ) -> None:
            assert open_sessions == 0
            await super().set_document_eligibility(document_id, eligible)

    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: TrackingSession(document),
        embedding_client=None,
        llm_client=None,
        qdrant_store=Qdrant(),
        storage=None,
    )

    await pipeline.run(str(document_id))

    assert max_open_sessions == 1


@pytest.mark.asyncio
async def test_failure_during_publication_still_disables_eligibility(
    monkeypatch,
) -> None:
    document_id = uuid4()
    document = SimpleNamespace(
        id=document_id,
        source_id=uuid4(),
        status="queued",
        is_current=False,
        updated_at=None,
        storage_key="document.pdf",
    )

    def fail_extraction(_path):
        raise ValueError("extraction failed")

    monkeypatch.setattr(
        "app.application.ingestion.pipeline._extract_pdf", fail_extraction
    )

    class Storage:
        def path(self, key: str) -> Path:
            return Path("document.pdf")

    qdrant = _Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: _SessionContext(document),
        embedding_client=None,
        llm_client=None,
        qdrant_store=qdrant,
        storage=Storage(),
    )

    with pytest.raises(ValueError, match="extraction failed"):
        await pipeline.run(str(document_id))

    assert (str(document_id), False) in qdrant.eligibility_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True], ids=["error", "cancelled"])
async def test_failure_before_ingestion_starts_does_not_disable_ready_eligibility(
    cancelled: bool,
) -> None:
    document_id = uuid4()
    document = SimpleNamespace(
        id=document_id,
        source_id=uuid4(),
        status="ready",
        is_current=True,
    )

    class FailingFirstSession(_SessionContext):
        async def scalar(self, statement):
            if cancelled:
                raise asyncio.CancelledError()
            raise RuntimeError("database unavailable")

    class Factory:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self):
            self.calls += 1
            if self.calls == 1:
                return FailingFirstSession(document)
            return _SessionContext(document)

    qdrant = _Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=Factory(),
        embedding_client=None,
        llm_client=None,
        qdrant_store=qdrant,
        storage=None,
    )

    with pytest.raises(
        asyncio.CancelledError if cancelled else RuntimeError,
        match=None if cancelled else "database unavailable",
    ):
        await pipeline.run(str(document_id))

    assert qdrant.eligibility_calls == []
