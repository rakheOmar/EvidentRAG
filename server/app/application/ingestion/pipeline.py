from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast

import httpx
from qdrant_client.http.models import PointStruct
from sqlalchemy import delete, select

from app.core.logging import enrich_wide_event
from app.core.telemetry import record_degradation
from app.infrastructure.db.models import Document, Evidence, Source
from app.infrastructure.qdrant.client import QdrantStore

if TYPE_CHECKING:
    from docling_core.types.doc.document import DoclingDocument


@dataclass(frozen=True)
class ExtractedVisual:
    content: bytes
    page: int
    bounding_box: dict[str, float] | None


@dataclass(frozen=True)
class ExtractedChunk:
    content: str
    context_header: str
    page: int


class PublicationRepairRequired(RuntimeError):
    """Publication cannot be resumed safely without fencing the previous attempt."""


def _processing_lease_active(document: object, lease_seconds: int) -> bool:
    updated_at = getattr(document, "updated_at", None)
    if not isinstance(updated_at, datetime):
        return False
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=UTC)
    return datetime.now(UTC) - updated_at < timedelta(seconds=lease_seconds)


def _document_title(document: object, path: Path) -> str:
    title = getattr(document, "title", None)
    if title:
        return str(title)
    origin = getattr(document, "origin", None)
    filename = getattr(origin, "filename", None) if origin is not None else None
    return str(filename or path.stem)


def _chunk_page(chunk: object) -> int | None:
    meta = getattr(chunk, "meta", None)
    origin = getattr(meta, "origin", None)
    page_no = getattr(origin, "page_no", None)
    if isinstance(page_no, int):
        return page_no

    for doc_item in getattr(meta, "doc_items", []) or []:
        for provenance in getattr(doc_item, "prov", []) or []:
            page_no = getattr(provenance, "page_no", None)
            if isinstance(page_no, int):
                return page_no
    return None


def _create_chunker():
    from docling_core.transforms.chunker.hybrid_chunker import HybridChunker

    return HybridChunker()


def _extract_docling_chunks(document: object, title: str) -> list[ExtractedChunk]:
    chunks: list[ExtractedChunk] = []
    docling_document = cast("DoclingDocument", document)
    for index, chunk in enumerate(_create_chunker().chunk(docling_document)):
        content = str(getattr(chunk, "text", "")).strip()
        if len(content) < 20:
            continue

        page = _chunk_page(chunk)
        if page is None:
            raise ValueError(f"Missing page provenance for Evidence {index}")

        headings = getattr(getattr(chunk, "meta", None), "headings", None) or []
        section = " > ".join(str(heading).strip() for heading in headings)
        header = f"Passage from {title}"
        if section:
            header += f", section {section}"
        header += f", page {page}."
        chunks.append(
            ExtractedChunk(
                content=content,
                context_header=header,
                page=page,
            )
        )
    return chunks


def _nearest_text_chunk_index(
    visual_index: int, text_count: int, visual_count: int
) -> int | None:
    if text_count == 0 or visual_count == 0:
        return None
    return min(text_count - 1, visual_index * text_count // visual_count)


def _extract_pdf(
    path,
) -> tuple[list[ExtractedChunk], list[ExtractedVisual], int, list[str]]:
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import (
        DocumentConverter,
        PdfFormatOption,
    )

    pipeline_options = PdfPipelineOptions(
        generate_page_images=True,
        generate_picture_images=True,
    )
    document = (
        DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options),
            }
        )
        .convert(path)
        .document
    )
    chunks = _extract_docling_chunks(
        document,
        _document_title(document, Path(path)),
    )
    page_count = len(getattr(document, "pages", {}) or {})
    visuals: list[ExtractedVisual] = []
    warnings: list[str] = (
        [] if chunks else ["No retrievable text was extracted from this PDF."]
    )
    failed_visuals = 0
    for picture_index, picture in enumerate(getattr(document, "pictures", [])):
        try:
            image = picture.get_image(document)
            stream = io.BytesIO()
            image.save(stream, format="PNG")
            provenance = getattr(picture, "prov", []) or []
            first_provenance = provenance[0] if provenance else None
            page = int(getattr(first_provenance, "page_no", 1) or 1)
            raw_box = getattr(first_provenance, "bbox", None)
            bounding_box = None
            if raw_box is not None:
                bounding_box = {
                    key: float(getattr(raw_box, key))
                    for key in ("l", "t", "r", "b")
                    if getattr(raw_box, key, None) is not None
                }
            visuals.append(
                ExtractedVisual(
                    content=stream.getvalue(),
                    page=page,
                    bounding_box=bounding_box,
                )
            )
        except Exception as exc:  # noqa: BLE001 - individual visual failures are recoverable
            failed_visuals += 1
            record_degradation(
                "document_visual_extraction",
                picture_index=picture_index,
                error_type=type(exc).__name__,
            )
    if failed_visuals:
        warnings.append("Some visual assets could not be extracted.")
    return chunks, visuals, page_count, warnings


class DocumentIngestionPipeline:
    def __init__(
        self,
        *,
        session_factory,
        embedding_client,
        llm_client,
        qdrant_store,
        storage,
        processing_lease_seconds: int = 900,
    ) -> None:
        self._session_factory = session_factory
        self._embedding_client = embedding_client
        self._llm_client = llm_client
        self._qdrant_store: QdrantStore = qdrant_store
        self._storage = storage
        self._processing_lease_seconds = processing_lease_seconds

    async def run(self, document_id: str) -> None:
        identifier = uuid.UUID(document_id)
        started_at = asyncio.get_running_loop().time()
        wide_event: dict[str, object] = {
            "event": "document_ingestion_completed",
            "document_id": str(identifier),
        }
        ready_source_id = None
        publication_in_flight = False
        try:
            async with self._session_factory() as session:
                document = await session.get(Document, identifier)
                if document is None or document.status in {"deleted", "cancelled"}:
                    return
                source = await session.scalar(
                    select(Source)
                    .where(Source.id == document.source_id)
                    .with_for_update()
                )
                await session.refresh(document)
                if (
                    source is not None
                    and source.deleted_at is not None
                    or document.status in {"deleted", "cancelled"}
                ):
                    return
                if source is None or not source.owner_id:
                    raise RuntimeError(
                        f"Cannot index document {document.id} without a Source owner"
                    )
                if document.status in {"ready", "ready_with_warnings"}:
                    ready_source_id = document.source_id
                elif document.status == "publishing":
                    raise PublicationRepairRequired(
                        f"Document {document.id} publication requires coordinated repair"
                    )
                elif document.status == "processing":
                    if _processing_lease_active(
                        document, self._processing_lease_seconds
                    ):
                        wide_event["outcome"] = "already_processing"
                        return
                    raise PublicationRepairRequired(
                        f"Document {document.id} processing requires coordinated repair"
                    )
                elif document.status == "failed":
                    await self._reset_failed_attempt(session, document)
                if ready_source_id is None:
                    document.status = "processing"
                    document.error_message = None
                    await session.commit()
                    publication_in_flight = True

            if ready_source_id is not None:
                await self._reconcile_source_eligibility(ready_source_id)
                wide_event["outcome"] = "already_ready"
                return

            await self._update_progress(identifier, 10)
            async with self._session_factory() as session:
                document = await session.get(Document, identifier)
                if document is None or document.storage_key is None:
                    return
                path = self._storage.path(document.storage_key)
            chunks, visuals, page_count, warnings = await asyncio.to_thread(
                _extract_pdf, path
            )
            await self._update_progress(identifier, 45)
            embedding_inputs = [
                f"{chunk.context_header}\n\n{chunk.content}" for chunk in chunks
            ]
            vectors = (
                await self._embedding_client.embed_texts_async(embedding_inputs)
                if embedding_inputs
                else []
            )
            caption_results = await asyncio.gather(
                *(self._caption_image(visual.content) for visual in visuals)
            )
            if any(caption is None for caption in caption_results):
                warnings.append(
                    "Some visual assets could not be captioned by the configured model."
                )
            captions = [
                caption or "Visual from document" for caption in caption_results
            ]
            image_vectors: list[list[float]] = []
            if visuals:
                try:
                    image_vectors = await self._embedding_client.embed_images_async(
                        [visual.content for visual in visuals]
                    )
                except Exception as exc:
                    response = getattr(exc, "response", None)
                    status_code = getattr(response, "status_code", None)
                    if status_code != 422:
                        raise
                    record_degradation(
                        "image_embedding",
                        fallback="caption",
                        visual_count=len(visuals),
                        error_type=type(exc).__name__,
                        status_code=status_code,
                    )
                    image_vectors = await self._embedding_client.embed_texts_async(
                        captions
                    )
            evidence_items: list[
                tuple[str, str, int, ExtractedVisual | None, int | None]
            ] = [
                (chunk.content, chunk.context_header, chunk.page, None, None)
                for chunk in chunks
            ]
            evidence_items.extend(
                (
                    caption,
                    f"Image anchor from document, page {visual.page}.",
                    visual.page,
                    visual,
                    _nearest_text_chunk_index(visual_index, len(chunks), len(visuals)),
                )
                for visual_index, (visual, caption) in enumerate(
                    zip(visuals, captions, strict=True)
                )
            )
            vectors.extend(image_vectors)
            async with self._session_factory() as session:
                document = await session.get(Document, identifier)
                if document is None:
                    return
                publication_source = await session.scalar(
                    select(Source)
                    .where(Source.id == document.source_id)
                    .with_for_update()
                )
                await session.refresh(document)
                if (
                    publication_source is None
                    or publication_source.deleted_at is not None
                    or document.status in {"deleted", "cancelled"}
                ):
                    return
                rows: list[Evidence] = []
                for index, (
                    content,
                    context_header,
                    page,
                    visual,
                    nearest_index,
                ) in enumerate(evidence_items):
                    asset_key = None
                    if visual is not None:
                        asset_key = f"assets/{document.id}/{index}.png"
                        self._storage.write(asset_key, visual.content)
                    row = Evidence(
                        document_id=document.id,
                        locator=f"{document.id}:c{index}",
                        content=content,
                        content_hash=hashlib.sha256(content.encode()).hexdigest(),
                        context_header=context_header,
                        page=page,
                        chunk_index=index,
                        token_count=len(content.split()),
                        extra={
                            "kind": "visual" if visual is not None else "text",
                            "asset_key": asset_key,
                            "nearest_text_locator": (
                                f"{document.id}:c{nearest_index}"
                                if nearest_index is not None
                                else None
                            ),
                            "bounding_box": (
                                visual.bounding_box if visual is not None else None
                            ),
                        },
                    )
                    session.add(row)
                    rows.append(row)
                await session.flush()
                document.page_count = page_count
                document.warnings = warnings
                document.status = "publishing"
                await session.commit()
                await self._qdrant_store.upsert_points(
                    [
                        PointStruct(
                            id=str(row.id),
                            vector={
                                "dense": vector,
                                "sparse": QdrantStore._text_to_sparse_vector(
                                    f"{row.context_header}\n\n{row.content}"
                                ),
                            },
                            payload={
                                "evidence_id": str(row.id),
                                "document_id": str(document.id),
                                "source_id": str(document.source_id),
                                "owner_id": source.owner_id,
                                "eligible": False,
                                "page": row.page,
                                "locator": row.locator,
                                "context_header": row.context_header,
                                "kind": row.extra.get("kind"),
                                "nearest_text_locator": row.extra.get(
                                    "nearest_text_locator"
                                ),
                                "bounding_box": row.extra.get("bounding_box"),
                            },
                        )
                        for row, vector in zip(rows, vectors, strict=True)
                    ]
                )
            await self._finalize_publication(identifier)
            publication_in_flight = False
            await self._update_progress(identifier, 100)
            wide_event["outcome"] = "success"
        except PublicationRepairRequired:
            wide_event["outcome"] = "publication_repair_required"
            raise
        except asyncio.CancelledError:
            if ready_source_id is not None:
                raise
            error_message = (
                "Document ingestion was cancelled or exceeded its worker timeout."
            )
            await self._mark_failed(identifier, error_message)
            if publication_in_flight:
                await self._set_eligibility_best_effort(identifier, False)
            await self._update_progress(identifier, 100)
            raise
        except Exception as exc:
            wide_event["outcome"] = "error"
            wide_event["error_type"] = type(exc).__name__
            wide_event["error_message"] = str(exc)
            if ready_source_id is not None:
                raise
            if publication_in_flight:
                await self._set_eligibility_best_effort(identifier, False)
            await self._mark_failed(identifier, str(exc)[:2000])
            await self._update_progress(identifier, 100)
            raise
        finally:
            wide_event["duration_ms"] = round(
                (asyncio.get_running_loop().time() - started_at) * 1000, 2
            )
            enrich_wide_event(ingestion=wide_event)

    async def _mark_failed(self, document_id: uuid.UUID, message: str) -> None:
        async with self._session_factory() as session:
            document = await session.get(Document, document_id)
            if document is None:
                return
            source = await session.scalar(
                select(Source).where(Source.id == document.source_id).with_for_update()
            )
            await session.refresh(document)
            if (
                source is None
                or source.deleted_at is not None
                or document.status
                in {"ready", "ready_with_warnings", "deleted", "cancelled"}
            ):
                return
            document.status = "failed"
            document.is_current = False
            document.error_message = message
            await session.commit()

    async def _reset_failed_attempt(self, session, document: Document) -> None:
        await self._qdrant_store.delete_document_points(str(document.id))
        await session.execute(
            delete(Evidence).where(Evidence.document_id == document.id)
        )
        self._storage.delete_tree(f"assets/{document.id}")
        document.page_count = 0
        document.warnings = []
        document.is_current = False

    async def _finalize_publication(self, document_id: uuid.UUID) -> None:
        await self._qdrant_store.set_document_eligibility(str(document_id), True)

        async with self._session_factory() as session:
            document = await session.get(Document, document_id)
            if document is None:
                await self._set_eligibility_best_effort(document_id, False)
                return
            source = await session.scalar(
                select(Source).where(Source.id == document.source_id).with_for_update()
            )
            await session.refresh(document)
            if (
                source is None
                or source.deleted_at is not None
                or document.status in {"deleted", "cancelled"}
            ):
                await self._set_eligibility_best_effort(document_id, False)
                return

            previous = list(
                await session.scalars(
                    select(Document).where(
                        Document.source_id == document.source_id,
                        Document.id != document.id,
                        Document.is_current.is_(True),
                    )
                )
            )
            promote = not any(
                version.version_number > document.version_number for version in previous
            )
            if promote:
                for version in previous:
                    version.is_current = False
                await session.flush()
            document.is_current = promote
            document.status = "ready_with_warnings" if document.warnings else "ready"
            document.error_message = None
            await session.commit()

        await self._reconcile_source_eligibility(document.source_id)

    async def _reconcile_source_eligibility(self, source_id: uuid.UUID) -> None:
        async with self._session_factory() as session:
            versions = list(
                await session.scalars(
                    select(Document).where(Document.source_id == source_id)
                )
            )
        for version in versions:
            eligible = version.is_current and version.status in {
                "ready",
                "ready_with_warnings",
            }
            await self._qdrant_store.set_document_eligibility(str(version.id), eligible)

    async def _set_eligibility_best_effort(
        self, document_id: uuid.UUID, eligible: bool
    ) -> None:
        try:
            await self._qdrant_store.set_document_eligibility(
                str(document_id), eligible
            )
        except Exception as exc:  # noqa: BLE001 - reconciliation is best effort
            record_degradation(
                "document_eligibility_reconciliation",
                document_id=str(document_id),
                eligible=eligible,
                error_type=type(exc).__name__,
            )

    async def _update_progress(self, document_id: uuid.UUID, progress: int) -> None:
        async with self._session_factory() as session:
            document = await session.get(Document, document_id)
            if document is not None:
                document.ingestion_progress = progress
                await session.commit()

    async def _caption_image(self, image: bytes) -> str | None:
        try:
            response = await self._llm_client.generate(
                [
                    {
                        "role": "system",
                        "content": "Describe this document visual concisely for retrieval and citation.",
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": "data:image/png;base64,"
                                    + base64.b64encode(image).decode("ascii")
                                },
                            }
                        ],
                    },
                ]
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 400:
                raise
            record_degradation(
                "visual_caption",
                fallback="generic_caption",
                error_type=type(exc).__name__,
                status_code=exc.response.status_code,
            )
            return None
        return response.strip() or "Visual from document"
