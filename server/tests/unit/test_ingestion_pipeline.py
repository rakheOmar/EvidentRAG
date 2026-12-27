from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.application.ingestion.pipeline import (
    DocumentIngestionPipeline,
    ExtractedVisual,
    _extract_docling_chunks,
    _extract_pdf,
    _nearest_text_chunk_index,
    _processing_lease_active,
)


@pytest.mark.asyncio
async def test_caption_visuals_limits_concurrency_and_preserves_order(
    monkeypatch,
) -> None:
    monkeypatch.setattr("app.application.ingestion.pipeline._CAPTION_CONCURRENCY", 2)
    pipeline = DocumentIngestionPipeline(
        session_factory=None,
        embedding_client=None,
        llm_client=None,
        qdrant_store=None,
        storage=None,
    )
    active = 0
    maximum = 0

    async def caption(image: bytes) -> str | None:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.001 if image == b"0" else 0)
        active -= 1
        return None if image == b"1" else image.decode()

    monkeypatch.setattr(pipeline, "_caption_image", caption)
    visuals = [ExtractedVisual(str(i).encode(), i, None) for i in range(5)]
    assert await pipeline._caption_visuals(visuals) == ["0", None, "2", "3", "4"]
    assert maximum == 2
    assert await pipeline._caption_visuals([]) == []


@pytest.mark.asyncio
async def test_caption_visuals_propagates_failure(monkeypatch) -> None:
    pipeline = DocumentIngestionPipeline(
        session_factory=None,
        embedding_client=None,
        llm_client=None,
        qdrant_store=None,
        storage=None,
    )

    async def fail(_image: bytes) -> str | None:
        raise RuntimeError("model failed")

    monkeypatch.setattr(pipeline, "_caption_image", fail)
    with pytest.raises(RuntimeError, match="model failed"):
        await pipeline._caption_visuals([ExtractedVisual(b"x", 1, None)])


@pytest.mark.asyncio
async def test_caption_visuals_cancellation_stops_active_and_waiting_calls(
    monkeypatch,
) -> None:
    monkeypatch.setattr("app.application.ingestion.pipeline._CAPTION_CONCURRENCY", 2)
    pipeline = DocumentIngestionPipeline(
        session_factory=None,
        embedding_client=None,
        llm_client=None,
        qdrant_store=None,
        storage=None,
    )
    started = 0
    cancelled = 0
    ready = asyncio.Event()

    async def caption(_image: bytes) -> str | None:
        nonlocal started, cancelled
        started += 1
        if started == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise
        return None

    monkeypatch.setattr(pipeline, "_caption_image", caption)
    task = asyncio.create_task(
        pipeline._caption_visuals([ExtractedVisual(b"x", 1, None)] * 5)
    )
    await asyncio.wait_for(ready.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert started == cancelled == 2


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

    async def flush(self) -> None:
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


def _install_fake_docling(monkeypatch, document) -> list[dict[str, Any]]:
    import sys
    import types

    captured_options: list[dict[str, Any]] = []

    class PdfPipelineOptions:
        def __init__(self, **kwargs) -> None:
            captured_options.append(kwargs)

    class PdfFormatOption:
        def __init__(self, *, pipeline_options) -> None:
            self.pipeline_options = pipeline_options

    class DocumentConverter:
        def __init__(self, *, format_options) -> None:
            self.format_options = format_options

        def convert(self, _path):
            return SimpleNamespace(document=document)

    base_models = types.ModuleType("docling.datamodel.base_models")
    monkeypatch.setattr(
        base_models, "InputFormat", SimpleNamespace(PDF="pdf"), raising=False
    )
    pipeline_options = types.ModuleType("docling.datamodel.pipeline_options")
    monkeypatch.setattr(
        pipeline_options, "PdfPipelineOptions", PdfPipelineOptions, raising=False
    )
    converter = types.ModuleType("docling.document_converter")
    monkeypatch.setattr(
        converter, "DocumentConverter", DocumentConverter, raising=False
    )
    monkeypatch.setattr(converter, "PdfFormatOption", PdfFormatOption, raising=False)

    monkeypatch.setitem(sys.modules, "docling.datamodel.base_models", base_models)
    monkeypatch.setitem(
        sys.modules, "docling.datamodel.pipeline_options", pipeline_options
    )
    monkeypatch.setitem(sys.modules, "docling.document_converter", converter)
    monkeypatch.setattr(
        "app.application.ingestion.pipeline._create_chunker",
        lambda: SimpleNamespace(chunk=lambda _document: []),
    )
    return captured_options


def test_extract_pdf_disables_page_images_and_keeps_picture_images(monkeypatch) -> None:
    document = SimpleNamespace(pages={}, pictures=[])
    captured_options = _install_fake_docling(monkeypatch, document)

    _extract_pdf("document.pdf")

    assert captured_options == [
        {"generate_page_images": False, "generate_picture_images": True}
    ]


def test_extract_pdf_extracts_picture_bytes_page_and_bbox(monkeypatch) -> None:
    payload = b"\x89PNG\r\n\x1a\npicture-bytes"

    class FakeImage:
        def save(self, stream, format: str) -> None:
            assert format == "PNG"
            stream.write(payload)

    class FakePicture:
        def __init__(self, page_no: int, bbox: SimpleNamespace) -> None:
            self.prov = [SimpleNamespace(page_no=page_no, bbox=bbox)]

        def get_image(self, _document):
            return FakeImage()

    bbox = SimpleNamespace(l=10, t=20, r=30, b=40)
    pictures = [
        FakePicture(page_no=3, bbox=bbox),
        FakePicture(
            page_no=5,
            bbox=SimpleNamespace(l=1.5, t=2.5, r=3.5, b=4.5),
        ),
    ]
    document = SimpleNamespace(pages={"1": object(), "2": object()}, pictures=pictures)
    _install_fake_docling(monkeypatch, document)

    chunks, visuals, page_count, warnings = _extract_pdf("document.pdf")

    assert chunks == []
    assert page_count == 2
    assert warnings == ["No retrievable text was extracted from this PDF."]
    assert visuals == [
        ExtractedVisual(
            content=payload,
            page=3,
            bounding_box={"l": 10.0, "t": 20.0, "r": 30.0, "b": 40.0},
        ),
        ExtractedVisual(
            content=payload,
            page=5,
            bounding_box={"l": 1.5, "t": 2.5, "r": 3.5, "b": 4.5},
        ),
    ]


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
        self.deleted_evidence_ids: list[list[str]] = []

    async def set_document_eligibility(self, document_id: str, eligible: bool) -> None:
        self.eligibility_calls.append((document_id, eligible))

    async def delete_evidence_points(self, evidence_ids: list[str]) -> None:
        self.deleted_evidence_ids.append(list(evidence_ids))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["processing", "publishing"])
async def test_active_lease_duplicate_delivery_does_not_destroy_live_attempt(
    status: str,
) -> None:
    document_id = uuid4()
    now = datetime.now(UTC)
    document = SimpleNamespace(
        id=document_id,
        source_id=uuid4(),
        status=status,
        is_current=False,
        lease_token=uuid4(),
        lease_until=now + timedelta(minutes=5),
        updated_at=now,
    )

    class Qdrant(_Qdrant):
        async def delete_document_points(self, document_id: str) -> None:
            pytest.fail("an active attempt must not delete document points")

    class Storage:
        def delete_tree(self, key: str) -> None:
            pytest.fail("an active attempt must not delete document assets")

    qdrant = Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: _SessionContext(document),
        embedding_client=None,
        llm_client=None,
        qdrant_store=qdrant,
        storage=Storage(),
    )

    await pipeline.run(str(document_id))

    assert document.status == status
    assert qdrant.eligibility_calls == []


@pytest.mark.asyncio
async def test_expired_processing_lease_recovers_and_cleans_prior_artifacts(
    monkeypatch, tmp_path
) -> None:
    from app.application.ingestion.pipeline import ExtractedChunk
    from app.infrastructure.storage.local import LocalDocumentStorage

    document_id = uuid4()
    source_id = uuid4()
    old_lease = uuid4()
    storage = LocalDocumentStorage(str(tmp_path))
    storage.write(f"originals/{document_id}.pdf", b"%PDF-test")
    storage.write(f"assets/{document_id}/0.png", b"stale-asset")

    document = SimpleNamespace(
        id=document_id,
        source_id=source_id,
        version_number=1,
        status="processing",
        is_current=False,
        warnings=[],
        page_count=0,
        ingestion_progress=45,
        ingestion_attempts=1,
        lease_token=old_lease,
        lease_until=datetime.now(UTC) - timedelta(seconds=10),
        updated_at=datetime.now(UTC) - timedelta(hours=1),
        storage_key=f"originals/{document_id}.pdf",
    )

    class Session(_SessionContext):
        def __init__(self, doc) -> None:
            super().__init__(doc)
            self.added: list[Any] = []
            self.evidence_ids = [uuid4()]

        def add(self, item) -> None:
            self.added.append(item)

        async def flush(self) -> None:
            for item in self.added:
                if getattr(item, "id", None) is None:
                    item.id = uuid4()

        async def scalars(self, statement):
            if "evidence" in str(statement).lower():
                return self.evidence_ids
            return [self.document]

    class Qdrant(_Qdrant):
        def __init__(self) -> None:
            super().__init__()
            self.upserted: list = []

        async def upsert_evidence(self, records) -> None:
            self.upserted.extend(records)

    class Embeddings:
        async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(
        "app.application.ingestion.pipeline._extract_pdf",
        lambda _path: (
            [ExtractedChunk("Recovered passage for retrieval.", "Header", 1)],
            [],
            1,
            [],
        ),
    )

    qdrant = Qdrant()
    session = Session(document)
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: session,
        embedding_client=Embeddings(),
        llm_client=None,
        qdrant_store=qdrant,
        storage=storage,
    )

    await pipeline.run(str(document_id))

    assert qdrant.deleted_evidence_ids == [[str(item) for item in session.evidence_ids]]
    assert not storage.path(f"assets/{document_id}/0.png").exists()
    assert len(qdrant.upserted) == 1
    assert qdrant.upserted[0].eligible is False
    assert qdrant.upserted[0].owner_id == "test-owner"
    assert qdrant.upserted[0].document_id == str(document_id)
    assert document.status == "ready"
    assert document.is_current is True
    assert document.lease_token is None
    assert document.lease_until is None
    assert qdrant.eligibility_calls == [(str(document_id), True)]


@pytest.mark.asyncio
async def test_expired_publishing_resumes_when_qdrant_points_verified(
    monkeypatch,
) -> None:
    document_id = uuid4()
    source_id = uuid4()
    evidence_id = uuid4()
    document = SimpleNamespace(
        id=document_id,
        source_id=source_id,
        version_number=1,
        status="publishing",
        is_current=False,
        warnings=[],
        page_count=1,
        ingestion_progress=45,
        ingestion_attempts=1,
        lease_token=uuid4(),
        lease_until=datetime.now(UTC) - timedelta(seconds=10),
        updated_at=datetime.now(UTC) - timedelta(hours=1),
        storage_key="document.pdf",
    )

    class Session(_SessionContext):
        async def scalars(self, statement):
            sql = str(statement)
            if "evidence" in sql.lower():
                return [evidence_id]
            return [self.document]

    class Qdrant(_Qdrant):
        def __init__(self) -> None:
            super().__init__()
            self.verified_calls: list[tuple[str, list[str]]] = []

        async def has_document_points(
            self, doc_id: str, expected_point_ids: list[str]
        ) -> bool:
            self.verified_calls.append((doc_id, expected_point_ids))
            return True

        async def delete_document_points(self, doc_id: str) -> None:
            pytest.fail("verified publishing recovery must not delete valid points")

    monkeypatch.setattr(
        "app.application.ingestion.pipeline._extract_pdf",
        lambda _path: pytest.fail("verified publishing recovery must not re-extract"),
    )

    qdrant = Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: Session(document),
        embedding_client=None,
        llm_client=None,
        qdrant_store=qdrant,
        storage=None,
    )

    await pipeline.run(str(document_id))

    assert qdrant.verified_calls == [(str(document_id), [str(evidence_id)])]
    assert document.status == "ready"
    assert document.is_current is True
    assert document.lease_token is None
    assert document.lease_until is None
    assert qdrant.eligibility_calls == [(str(document_id), True)]


@pytest.mark.asyncio
async def test_expired_publishing_reprocesses_when_qdrant_points_missing(
    monkeypatch, tmp_path
) -> None:
    from app.application.ingestion.pipeline import ExtractedChunk
    from app.infrastructure.storage.local import LocalDocumentStorage

    document_id = uuid4()
    source_id = uuid4()
    evidence_id = uuid4()
    storage = LocalDocumentStorage(str(tmp_path))
    storage.write(f"originals/{document_id}.pdf", b"%PDF-test")
    document = SimpleNamespace(
        id=document_id,
        source_id=source_id,
        version_number=1,
        status="publishing",
        is_current=False,
        warnings=[],
        page_count=1,
        ingestion_progress=45,
        ingestion_attempts=1,
        lease_token=uuid4(),
        lease_until=datetime.now(UTC) - timedelta(seconds=10),
        updated_at=datetime.now(UTC) - timedelta(hours=1),
        storage_key=f"originals/{document_id}.pdf",
    )

    class Session(_SessionContext):
        def __init__(self, doc) -> None:
            super().__init__(doc)
            self.added: list[Any] = []

        def add(self, item) -> None:
            self.added.append(item)

        async def flush(self) -> None:
            for item in self.added:
                if getattr(item, "id", None) is None:
                    item.id = uuid4()

        async def scalars(self, statement):
            sql = str(statement)
            if "evidence" in sql.lower():
                return [evidence_id]
            return [self.document]

    class Qdrant(_Qdrant):
        def __init__(self) -> None:
            super().__init__()
            self.upserted: list = []

        async def has_document_points(
            self, doc_id: str, expected_point_ids: list[str]
        ) -> bool:
            return False

        async def upsert_evidence(self, records) -> None:
            self.upserted.extend(records)

    class Embeddings:
        async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(
        "app.application.ingestion.pipeline._extract_pdf",
        lambda _path: (
            [ExtractedChunk("Reprocessed passage for retrieval.", "Header", 1)],
            [],
            1,
            [],
        ),
    )

    qdrant = Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: Session(document),
        embedding_client=Embeddings(),
        llm_client=None,
        qdrant_store=qdrant,
        storage=storage,
    )

    await pipeline.run(str(document_id))

    assert qdrant.deleted_evidence_ids == [[str(evidence_id)]]
    assert len(qdrant.upserted) == 1
    assert qdrant.upserted[0].eligible is False
    assert qdrant.upserted[0].owner_id == "test-owner"
    assert qdrant.upserted[0].document_id == str(document_id)
    assert document.status == "ready"
    assert document.is_current is True
    assert qdrant.eligibility_calls == [(str(document_id), True)]


@pytest.mark.asyncio
async def test_unpromoted_older_version_is_never_marked_eligible_in_qdrant(
    monkeypatch, tmp_path
) -> None:
    from app.application.ingestion.pipeline import ExtractedChunk
    from app.infrastructure.storage.local import LocalDocumentStorage

    source_id = uuid4()
    older_id = uuid4()
    newer_id = uuid4()
    storage = LocalDocumentStorage(str(tmp_path))
    storage.write(f"originals/{older_id}.pdf", b"%PDF-old")
    older = SimpleNamespace(
        id=older_id,
        source_id=source_id,
        version_number=1,
        status="queued",
        is_current=False,
        warnings=[],
        page_count=0,
        ingestion_progress=0,
        ingestion_attempts=0,
        lease_token=None,
        lease_until=None,
        updated_at=None,
        storage_key=f"originals/{older_id}.pdf",
    )
    newer = SimpleNamespace(
        id=newer_id,
        source_id=source_id,
        version_number=2,
        status="ready",
        is_current=True,
    )

    class Session(_SessionContext):
        def __init__(self, doc) -> None:
            super().__init__(doc)
            self.added: list[Any] = []

        def add(self, item) -> None:
            self.added.append(item)

        async def flush(self) -> None:
            for item in self.added:
                if getattr(item, "id", None) is None:
                    item.id = uuid4()

        async def scalars(self, statement):
            return [older, newer]

    class Qdrant(_Qdrant):
        def __init__(self) -> None:
            super().__init__()
            self.upserted: list = []

        async def upsert_evidence(self, records) -> None:
            self.upserted.extend(records)

    class Embeddings:
        async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(
        "app.application.ingestion.pipeline._extract_pdf",
        lambda _path: (
            [ExtractedChunk("Older passage.", "Header", 1)],
            [],
            1,
            [],
        ),
    )

    qdrant = Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: Session(older),
        embedding_client=Embeddings(),
        llm_client=None,
        qdrant_store=qdrant,
        storage=storage,
    )

    await pipeline.run(str(older_id))

    assert older.status == "ready"
    assert older.is_current is False
    assert (str(older_id), True) not in qdrant.eligibility_calls
    assert (str(older_id), False) in qdrant.eligibility_calls
    assert (str(newer_id), True) in qdrant.eligibility_calls


@pytest.mark.asyncio
async def test_post_commit_reconciliation_failure_does_not_mark_ready_ineligible(
    monkeypatch, tmp_path
) -> None:
    from app.application.ingestion.pipeline import ExtractedChunk
    from app.infrastructure.storage.local import LocalDocumentStorage

    document_id = uuid4()
    source_id = uuid4()
    storage = LocalDocumentStorage(str(tmp_path))
    storage.write(f"originals/{document_id}.pdf", b"%PDF-test")
    document = SimpleNamespace(
        id=document_id,
        source_id=source_id,
        version_number=1,
        status="queued",
        is_current=False,
        warnings=[],
        page_count=0,
        ingestion_progress=0,
        ingestion_attempts=0,
        lease_token=None,
        lease_until=None,
        updated_at=None,
        storage_key=f"originals/{document_id}.pdf",
    )

    class Session(_SessionContext):
        def __init__(self, doc) -> None:
            super().__init__(doc)
            self.added: list[Any] = []

        def add(self, item) -> None:
            self.added.append(item)

        async def flush(self) -> None:
            for item in self.added:
                if getattr(item, "id", None) is None:
                    item.id = uuid4()

        async def scalars(self, statement):
            return [self.document]

    class Qdrant(_Qdrant):
        async def upsert_evidence(self, records) -> None:
            pass

        async def set_document_eligibility(
            self, document_id: str, eligible: bool
        ) -> None:
            self.eligibility_calls.append((document_id, eligible))
            raise RuntimeError("qdrant unavailable during reconcile")

    class Embeddings:
        async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(
        "app.application.ingestion.pipeline._extract_pdf",
        lambda _path: (
            [ExtractedChunk("Passage for retrieval.", "Header", 1)],
            [],
            1,
            [],
        ),
    )

    qdrant = Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: Session(document),
        embedding_client=Embeddings(),
        llm_client=None,
        qdrant_store=qdrant,
        storage=storage,
    )

    with pytest.raises(RuntimeError, match="qdrant unavailable during reconcile"):
        await pipeline.run(str(document_id))

    assert document.status == "ready"
    assert document.is_current is True
    assert (str(document_id), False) not in qdrant.eligibility_calls


@pytest.mark.asyncio
async def test_stale_worker_is_fenced_when_lease_is_superseded(
    monkeypatch, tmp_path
) -> None:
    from app.application.ingestion.pipeline import ExtractedChunk
    from app.infrastructure.storage.local import LocalDocumentStorage

    document_id = uuid4()
    source_id = uuid4()
    storage = LocalDocumentStorage(str(tmp_path))
    storage.write(f"originals/{document_id}.pdf", b"%PDF-test")
    document = SimpleNamespace(
        id=document_id,
        source_id=source_id,
        version_number=1,
        status="queued",
        is_current=False,
        warnings=[],
        page_count=0,
        ingestion_progress=0,
        ingestion_attempts=0,
        lease_token=None,
        lease_until=None,
        updated_at=None,
        storage_key=f"originals/{document_id}.pdf",
    )

    superseding_lease = uuid4()

    def extract_while_superseded(_path):
        # Simulate another worker taking over after lease expiry.
        document.lease_token = superseding_lease
        document.lease_until = datetime.now(UTC) + timedelta(minutes=10)
        return ([ExtractedChunk("Stale passage.", "Header", 1)], [], 1, [])

    monkeypatch.setattr(
        "app.application.ingestion.pipeline._extract_pdf", extract_while_superseded
    )

    class Qdrant(_Qdrant):
        async def upsert_evidence(self, records) -> None:
            pytest.fail("stale worker must not upsert points")

    class Embeddings:
        async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    qdrant = Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: _SessionContext(document),
        embedding_client=Embeddings(),
        llm_client=None,
        qdrant_store=qdrant,
        storage=storage,
    )

    await pipeline.run(str(document_id))

    assert document.status == "processing"
    assert document.lease_token == superseding_lease
    assert qdrant.eligibility_calls == []


@pytest.mark.asyncio
async def test_claim_failure_before_lease_acquisition_does_not_mark_active_failed() -> (
    None
):
    document_id = uuid4()
    active_lease = uuid4()
    document = SimpleNamespace(
        id=document_id,
        source_id=uuid4(),
        status="processing",
        is_current=False,
        lease_token=active_lease,
        lease_until=datetime.now(UTC) + timedelta(minutes=10),
    )

    class FailingClaimSession(_SessionContext):
        async def scalar(self, statement):
            raise RuntimeError("transient lock failure")

    class Factory:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self):
            self.calls += 1
            if self.calls == 1:
                return FailingClaimSession(document)
            pytest.fail("must not open _mark_failed session without a claimed lease")

    qdrant = _Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=Factory(),
        embedding_client=None,
        llm_client=None,
        qdrant_store=qdrant,
        storage=None,
    )

    with pytest.raises(RuntimeError, match="transient lock failure"):
        await pipeline.run(str(document_id))

    assert document.status == "processing"
    assert document.lease_token == active_lease
    assert qdrant.eligibility_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_status", ["failed", "publishing"])
async def test_stale_lease_during_recovery_cleanup_does_not_delete_points_or_assets(
    initial_status: str,
) -> None:
    document_id = uuid4()
    source_id = uuid4()
    superseding_lease = uuid4()
    evidence_id = uuid4()
    document = SimpleNamespace(
        id=document_id,
        source_id=source_id,
        version_number=1,
        status=initial_status,
        is_current=False,
        warnings=[],
        page_count=1,
        ingestion_progress=45,
        ingestion_attempts=1,
        lease_token=uuid4() if initial_status == "publishing" else None,
        lease_until=(
            datetime.now(UTC) - timedelta(seconds=10)
            if initial_status == "publishing"
            else None
        ),
        updated_at=datetime.now(UTC) - timedelta(hours=1),
        storage_key=f"originals/{document_id}.pdf",
    )

    class SupersedingSession(_SessionContext):
        async def scalars(self, statement):
            sql = str(statement)
            if "evidence" in sql.lower():
                return [evidence_id]
            return [self.document]

        async def commit(self) -> None:
            # For failed -> processing cleanup path, simulate a superseding worker
            # taking over and promoting the document right after _claim_attempt.
            if initial_status == "failed" and document.status == "processing":
                document.status = "ready"
                document.is_current = True
                document.lease_token = superseding_lease
                document.lease_until = None

    class Qdrant(_Qdrant):
        async def has_document_points(
            self, doc_id: str, expected_point_ids: list[str]
        ) -> bool:
            # Simulate a superseding worker recovering and promoting while
            # the stalled worker is checking Qdrant outside any DB lock.
            document.status = "ready"
            document.is_current = True
            document.lease_token = superseding_lease
            document.lease_until = None
            return False

        async def delete_evidence_points(self, evidence_ids: list[str]) -> None:
            pytest.fail("stale worker must not delete Qdrant points before fencing")

    class Storage:
        def path(self, key: str) -> Path:
            return Path(f"nonexistent/{key}")

        def delete_tree(self, key: str) -> None:
            pytest.fail("stale worker must not delete assets before fencing")

    qdrant = Qdrant()
    pipeline = DocumentIngestionPipeline(
        session_factory=lambda: SupersedingSession(document),
        embedding_client=None,
        llm_client=None,
        qdrant_store=qdrant,
        storage=Storage(),
    )

    await pipeline.run(str(document_id))

    assert document.status == "ready"
    assert document.is_current is True
    assert document.lease_token == superseding_lease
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
