from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast

import httpx
from sqlalchemy import delete, select, update

from app.application.documents.lifecycle import (
    LEASED_DOCUMENT_STATUSES,
    READY_DOCUMENT_STATUSES,
    TERMINAL_DELETED_STATUSES,
    document_lease_active,
    reconcile_source_eligibility,
)
from app.core.logging import enrich_wide_event
from app.core.telemetry import record_degradation
from app.infrastructure.db.models import Document, Evidence, Source
from app.infrastructure.qdrant.client import EvidenceVectorRecord, QdrantStore

if TYPE_CHECKING:
    from docling_core.types.doc.document import DoclingDocument

_CAPTION_CONCURRENCY = 8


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


class DocumentAttemptActiveError(RuntimeError):
    """The document is still fenced by another ingestion attempt."""


class DocumentLeaseLostError(RuntimeError):
    """This attempt no longer owns an unexpired document lease."""


def _processing_lease_active(document: object, lease_seconds: int) -> bool:
    return document_lease_active(document, lease_seconds)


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
        generate_page_images=False,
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

    def _lease_deadline(self) -> datetime:
        return datetime.now(UTC) + timedelta(seconds=self._processing_lease_seconds)

    async def run(self, document_id: str, *, defer_if_active: bool = False) -> None:
        identifier = uuid.UUID(document_id)
        started_at = asyncio.get_running_loop().time()
        wide_event: dict[str, object] = {
            "event": "document_ingestion_completed",
            "document_id": str(identifier),
        }
        ready_source_id: uuid.UUID | None = None
        committed_ready = False
        publication_in_flight = False
        lease_token: uuid.UUID | None = None
        try:
            (
                action,
                source_id,
                lease_token,
                needs_cleanup,
                existing_evidence_ids,
                owner_id,
            ) = await self._claim_attempt(identifier)
            if action == "skip":
                return
            if action == "active:processing":
                wide_event["outcome"] = "already_processing"
                if defer_if_active:
                    raise DocumentAttemptActiveError(
                        f"Document {identifier} is already processing"
                    )
                return
            if action == "active:publishing":
                wide_event["outcome"] = "already_publishing"
                if defer_if_active:
                    raise DocumentAttemptActiveError(
                        f"Document {identifier} is already publishing"
                    )
                return
            if action == "reconcile_ready":
                ready_source_id = source_id
                assert ready_source_id is not None
                await self._reconcile_source_eligibility(ready_source_id)
                wide_event["outcome"] = "already_ready"
                return

            assert lease_token is not None
            assert owner_id is not None
            publication_in_flight = True

            if action == "verify_publishing":
                if await self._with_document_lease(
                    identifier,
                    lease_token,
                    self._verify_publishing_artifacts(
                        identifier, existing_evidence_ids
                    ),
                ):
                    promoted_source_id = await self._finalize_publication(
                        identifier, lease_token=lease_token
                    )
                    if promoted_source_id is None:
                        wide_event["outcome"] = "fenced"
                        return
                    committed_ready = True
                    publication_in_flight = False
                    await self._reconcile_source_eligibility(promoted_source_id)
                    wide_event["outcome"] = "success"
                    return
                if not await self._reset_attempt_for_processing(
                    identifier, lease_token=lease_token, expected_status="publishing"
                ):
                    wide_event["outcome"] = "fenced"
                    return
            elif needs_cleanup and not await self._reset_attempt_for_processing(
                identifier, lease_token=lease_token, expected_status="processing"
            ):
                wide_event["outcome"] = "fenced"
                return

            async with self._session_factory() as session:
                document = await session.get(Document, identifier)
                if (
                    document is None
                    or document.storage_key is None
                    or document.status != "processing"
                    or getattr(document, "lease_token", None) != lease_token
                ):
                    wide_event["outcome"] = "fenced"
                    return
                path = self._storage.path(document.storage_key)

            chunks, visuals, page_count, warnings = await self._with_document_lease(
                identifier,
                lease_token,
                asyncio.to_thread(_extract_pdf, path),
            )
            await self._update_progress(identifier, 45, lease_token=lease_token)
            embedding_inputs = [
                f"{chunk.context_header}\n\n{chunk.content}" for chunk in chunks
            ]
            vectors = (
                await self._with_document_lease(
                    identifier,
                    lease_token,
                    self._embedding_client.embed_texts_async(embedding_inputs),
                )
                if embedding_inputs
                else []
            )
            caption_results = await self._with_document_lease(
                identifier,
                lease_token,
                self._caption_visuals(visuals),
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
                    image_vectors = await self._with_document_lease(
                        identifier,
                        lease_token,
                        self._embedding_client.embed_images_async(
                            [visual.content for visual in visuals]
                        ),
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
                    image_vectors = await self._with_document_lease(
                        identifier,
                        lease_token,
                        self._embedding_client.embed_texts_async(captions),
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

            records = await self._stage_publishing_evidence(
                identifier=identifier,
                lease_token=lease_token,
                owner_id=owner_id,
                page_count=page_count,
                warnings=warnings,
                evidence_items=evidence_items,
                vectors=vectors,
            )
            if records is None:
                wide_event["outcome"] = "fenced"
                return
            if records:
                await self._with_document_lease(
                    identifier,
                    lease_token,
                    self._qdrant_store.upsert_evidence(records),
                )
            promoted_source_id = await self._finalize_publication(
                identifier, lease_token=lease_token
            )
            if promoted_source_id is None:
                wide_event["outcome"] = "fenced"
                return
            committed_ready = True
            publication_in_flight = False
            await self._reconcile_source_eligibility(promoted_source_id)
            wide_event["outcome"] = "success"
        except asyncio.CancelledError:
            if ready_source_id is not None or committed_ready or lease_token is None:
                raise
            error_message = (
                "Document ingestion was cancelled or exceeded its worker timeout."
            )
            marked_failed = await self._mark_failed(
                identifier, error_message, lease_token=lease_token
            )
            if marked_failed and publication_in_flight:
                await self._set_eligibility_best_effort(identifier, False)
            raise
        except Exception as exc:
            wide_event["outcome"] = "error"
            wide_event["error_type"] = type(exc).__name__
            wide_event["error_message"] = str(exc)
            if ready_source_id is not None or committed_ready or lease_token is None:
                raise
            marked_failed = await self._mark_failed(
                identifier, str(exc)[:2000], lease_token=lease_token
            )
            if marked_failed and publication_in_flight:
                await self._set_eligibility_best_effort(identifier, False)
            raise
        finally:
            wide_event["duration_ms"] = round(
                (asyncio.get_running_loop().time() - started_at) * 1000, 2
            )
            enrich_wide_event(ingestion=wide_event)

    async def _with_document_lease(self, document_id, lease_token, operation):
        """Renew the document fence around external work.

        Cancelling the awaitable is best-effort: a provider or remote store may
        already have accepted the request and continue it remotely. Database
        writes and publication remain protected by the document token/lease.
        """
        operation_task = asyncio.ensure_future(operation)

        async def renew() -> None:
            interval = max(0.1, self._processing_lease_seconds / 3)
            while True:
                await asyncio.sleep(interval)
                async with self._session_factory() as session:
                    now = datetime.now(UTC)
                    result = await session.execute(
                        update(Document)
                        .where(
                            Document.id == document_id,
                            Document.lease_token == lease_token,
                            Document.status.in_(LEASED_DOCUMENT_STATUSES),
                            Document.lease_until > now,
                        )
                        .values(lease_until=self._lease_deadline())
                    )
                    await session.commit()
                if result.rowcount != 1:
                    raise DocumentLeaseLostError(
                        f"Document {document_id} lease ownership was lost"
                    )

        renewal_task = asyncio.create_task(renew())
        primary_error: BaseException | None = None
        try:
            done, _ = await asyncio.wait(
                {operation_task, renewal_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if renewal_task in done:
                renewal_task.result()
                raise DocumentLeaseLostError(
                    f"Document {document_id} lease renewal stopped unexpectedly"
                )
            return await operation_task
        except BaseException as exc:
            primary_error = exc
            if not operation_task.done():
                operation_task.cancel()
            # Always retrieve the task result. Cleanup errors must not replace
            # the operation/renewal/caller exception that caused this exit.
            with suppress(BaseException):
                await operation_task
            raise
        finally:
            if not renewal_task.done():
                renewal_task.cancel()
            try:
                await renewal_task
            except asyncio.CancelledError:
                pass
            except BaseException:
                if primary_error is None:
                    raise

    async def _claim_attempt(
        self, identifier: uuid.UUID
    ) -> tuple[
        str,
        uuid.UUID | None,
        uuid.UUID | None,
        bool,
        list[uuid.UUID],
        str | None,
    ]:
        async with self._session_factory() as session:
            document = await session.get(Document, identifier)
            if document is None or document.status in TERMINAL_DELETED_STATUSES:
                return "skip", None, None, False, [], None
            source = await session.scalar(
                select(Source).where(Source.id == document.source_id).with_for_update()
            )
            await session.refresh(document)
            if (
                source is not None and source.deleted_at is not None
            ) or document.status in TERMINAL_DELETED_STATUSES:
                return "skip", None, None, False, [], None
            if source is None or not source.owner_id:
                raise RuntimeError(
                    f"Cannot index document {document.id} without a Source owner"
                )
            if document.status in READY_DOCUMENT_STATUSES:
                return (
                    "reconcile_ready",
                    document.source_id,
                    None,
                    False,
                    [],
                    source.owner_id,
                )
            if document.status in LEASED_DOCUMENT_STATUSES and document_lease_active(
                document, self._processing_lease_seconds
            ):
                return (
                    f"active:{document.status}",
                    document.source_id,
                    None,
                    False,
                    [],
                    source.owner_id,
                )

            prior_status = document.status
            previous_attempts = getattr(document, "ingestion_attempts", 0) or 0
            if prior_status == "publishing":
                evidence_ids = list(
                    await session.scalars(
                        select(Evidence.id).where(Evidence.document_id == document.id)
                    )
                )
                lease_token = uuid.uuid4()
                document.ingestion_attempts = previous_attempts + 1
                document.lease_token = lease_token
                document.lease_until = self._lease_deadline()
                document.error_message = None
                await session.commit()
                return (
                    "verify_publishing",
                    document.source_id,
                    lease_token,
                    False,
                    evidence_ids,
                    source.owner_id,
                )

            existing_evidence_id = await session.scalar(
                select(Evidence.id).where(Evidence.document_id == document.id).limit(1)
            )
            has_evidence = isinstance(existing_evidence_id, uuid.UUID)
            has_assets = (
                self._storage is not None
                and hasattr(self._storage, "path")
                and self._storage.path(f"assets/{document.id}").exists()
            )
            needs_cleanup = (
                prior_status in {"failed", "processing"}
                or previous_attempts >= 1
                or has_evidence
                or has_assets
                or bool(getattr(document, "page_count", 0))
                or bool(getattr(document, "warnings", None))
            )
            lease_token = uuid.uuid4()
            document.ingestion_attempts = previous_attempts + 1
            document.lease_token = lease_token
            document.lease_until = self._lease_deadline()
            document.error_message = None
            document.status = "processing"
            document.is_current = False
            document.ingestion_progress = 10
            await session.commit()
            return (
                "process",
                document.source_id,
                lease_token,
                needs_cleanup,
                [],
                source.owner_id,
            )

    async def _verify_publishing_artifacts(
        self, document_id: uuid.UUID, evidence_ids: list[uuid.UUID]
    ) -> bool:
        if not hasattr(self._qdrant_store, "has_document_points"):
            return False
        if not await self._qdrant_store.has_document_points(
            str(document_id), [str(evidence_id) for evidence_id in evidence_ids]
        ):
            return False
        if (
            not evidence_ids
            or self._storage is None
            or not hasattr(self._storage, "path")
        ):
            return True
        async with self._session_factory() as session:
            rows = list(
                await session.scalars(
                    select(Evidence).where(Evidence.document_id == document_id)
                )
            )
        for row in rows:
            extra = getattr(row, "extra", None) or {}
            asset_key = extra.get("asset_key") if isinstance(extra, dict) else None
            if asset_key and not self._storage.path(asset_key).is_file():
                return False
        return True

    async def _delete_attempt_storage_and_points(
        self, document_id: uuid.UUID, evidence_ids: list[uuid.UUID]
    ) -> None:
        await self._qdrant_store.delete_evidence_points(
            [str(evidence_id) for evidence_id in evidence_ids]
        )
        if self._storage is not None:
            self._storage.delete_tree(f"assets/{document_id}")

    async def _load_fenced_document(
        self,
        session,
        document_id: uuid.UUID,
        *,
        lease_token: uuid.UUID,
        expected_status: str,
    ) -> Document | None:
        document = await session.get(Document, document_id)
        if document is None:
            return None
        source = await session.scalar(
            select(Source).where(Source.id == document.source_id).with_for_update()
        )
        await session.refresh(document)
        if (
            source is None
            or source.deleted_at is not None
            or document.status != expected_status
            or getattr(document, "lease_token", None) != lease_token
            or document.lease_until is None
            or document.lease_until <= datetime.now(UTC)
        ):
            return None
        return document

    async def _reset_attempt_for_processing(
        self,
        document_id: uuid.UUID,
        *,
        lease_token: uuid.UUID,
        expected_status: str,
    ) -> bool:
        async with self._session_factory() as session:
            document = await self._load_fenced_document(
                session,
                document_id,
                lease_token=lease_token,
                expected_status=expected_status,
            )
            if document is None:
                return False
            evidence_ids = list(
                await session.scalars(
                    select(Evidence.id).where(Evidence.document_id == document_id)
                )
            )
            document.lease_until = self._lease_deadline()
            await session.commit()

        await self._with_document_lease(
            document_id,
            lease_token,
            self._delete_attempt_storage_and_points(document_id, evidence_ids),
        )

        async with self._session_factory() as session:
            document = await self._load_fenced_document(
                session,
                document_id,
                lease_token=lease_token,
                expected_status=expected_status,
            )
            if document is None:
                return False
            await self._reset_failed_attempt(session, document)
            if expected_status != "processing":
                document.status = "processing"
                document.ingestion_progress = 10
            document.lease_until = self._lease_deadline()
            await session.commit()
            return True

    async def _stage_publishing_evidence(
        self,
        *,
        identifier: uuid.UUID,
        lease_token: uuid.UUID,
        owner_id: str,
        page_count: int,
        warnings: list[str],
        evidence_items: list[tuple[str, str, int, ExtractedVisual | None, int | None]],
        vectors: list[list[float]],
    ) -> list[EvidenceVectorRecord] | None:
        async with self._session_factory() as session:
            document = await session.get(Document, identifier)
            if document is None:
                return None
            publication_source = await session.scalar(
                select(Source).where(Source.id == document.source_id).with_for_update()
            )
            await session.refresh(document)
            if (
                publication_source is None
                or publication_source.deleted_at is not None
                or document.status != "processing"
                or getattr(document, "lease_token", None) != lease_token
                or document.lease_until is None
                or document.lease_until <= datetime.now(UTC)
            ):
                return None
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
            document.lease_until = self._lease_deadline()
            await session.commit()
            return [
                EvidenceVectorRecord(
                    evidence_id=str(row.id),
                    document_id=str(document.id),
                    source_id=str(document.source_id),
                    owner_id=owner_id,
                    eligible=False,
                    dense_vector=vector,
                    sparse_text=f"{row.context_header}\n\n{row.content}",
                    page=row.page,
                    locator=row.locator,
                    context_header=row.context_header,
                    kind=row.extra.get("kind"),
                    nearest_text_locator=row.extra.get("nearest_text_locator"),
                    bounding_box=row.extra.get("bounding_box"),
                )
                for row, vector in zip(rows, vectors, strict=True)
            ]

    async def _mark_failed(
        self,
        document_id: uuid.UUID,
        message: str,
        *,
        lease_token: uuid.UUID | None = None,
    ) -> bool:
        async with self._session_factory() as session:
            document = await session.get(Document, document_id)
            if document is None:
                return False
            source = await session.scalar(
                select(Source).where(Source.id == document.source_id).with_for_update()
            )
            await session.refresh(document)
            if (
                source is None
                or source.deleted_at is not None
                or document.status
                in (*READY_DOCUMENT_STATUSES, *TERMINAL_DELETED_STATUSES)
            ):
                return False
            if lease_token is not None and (
                getattr(document, "lease_token", None) != lease_token
                or document.lease_until is None
                or document.lease_until <= datetime.now(UTC)
            ):
                return False
            document.status = "failed"
            document.is_current = False
            document.error_message = message
            document.ingestion_progress = 100
            document.lease_token = None
            document.lease_until = None
            await session.commit()
            return True

    async def _reset_failed_attempt(self, session, document: Document) -> None:
        await session.execute(
            delete(Evidence).where(Evidence.document_id == document.id)
        )
        document.page_count = 0
        document.warnings = []
        document.is_current = False

    async def _finalize_publication(
        self,
        document_id: uuid.UUID,
        *,
        lease_token: uuid.UUID | None = None,
    ) -> uuid.UUID | None:
        async with self._session_factory() as session:
            document = await session.get(Document, document_id)
            if document is None:
                return None
            source = await session.scalar(
                select(Source).where(Source.id == document.source_id).with_for_update()
            )
            await session.refresh(document)
            if (
                source is None
                or source.deleted_at is not None
                or document.status in TERMINAL_DELETED_STATUSES
            ):
                return None
            if lease_token is not None and (
                document.status != "publishing"
                or getattr(document, "lease_token", None) != lease_token
                or document.lease_until is None
                or document.lease_until <= datetime.now(UTC)
            ):
                return None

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
            document.ingestion_progress = 100
            document.lease_token = None
            document.lease_until = None
            await session.commit()
            return document.source_id

    async def _reconcile_source_eligibility(self, source_id: uuid.UUID) -> None:
        await reconcile_source_eligibility(
            self._session_factory, self._qdrant_store, source_id
        )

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

    async def _update_progress(
        self,
        document_id: uuid.UUID,
        progress: int,
        *,
        lease_token: uuid.UUID | None = None,
    ) -> None:
        async with self._session_factory() as session:
            document = await session.get(Document, document_id)
            if document is None:
                return
            if lease_token is not None:
                source = await session.scalar(
                    select(Source)
                    .where(Source.id == document.source_id)
                    .with_for_update()
                )
                await session.refresh(document)
                if (
                    source is None
                    or source.deleted_at is not None
                    or document.status not in LEASED_DOCUMENT_STATUSES
                    or getattr(document, "lease_token", None) != lease_token
                    or document.lease_until is None
                    or document.lease_until <= datetime.now(UTC)
                ):
                    return
                document.lease_until = self._lease_deadline()
            document.ingestion_progress = progress
            await session.commit()

    async def _caption_visuals(
        self, visuals: list[ExtractedVisual]
    ) -> list[str | None]:
        semaphore = asyncio.Semaphore(_CAPTION_CONCURRENCY)

        async def caption(visual: ExtractedVisual) -> str | None:
            async with semaphore:
                return await self._caption_image(visual.content)

        return await asyncio.gather(*(caption(visual) for visual in visuals))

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
