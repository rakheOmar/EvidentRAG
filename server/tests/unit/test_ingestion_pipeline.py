from __future__ import annotations

from datetime import UTC, datetime, timedelta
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

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def get(self, model, document_id):
        if model.__name__ == "Source":
            return SimpleNamespace(owner_id="test-owner")
        return self.document

    async def scalars(self, statement):
        return [self.document]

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
