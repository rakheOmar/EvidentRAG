from __future__ import annotations

import hashlib
import io
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.api.dependencies import get_owner_id
from app.api.schemas.documents import DocumentListResponse, DocumentResponse
from app.core.logging import enrich_wide_event
from app.core.telemetry import inject_job_context, record_degradation
from app.infrastructure.db.models import Document, Source

router = APIRouter(prefix="/api/v1/documents", tags=["documents"])
_UPLOAD_READ_SIZE = 1024 * 1024


async def _read_upload(file: UploadFile, max_bytes: int) -> bytes:
    content = io.BytesIO()
    total = 0
    while chunk := await file.read(_UPLOAD_READ_SIZE):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"Upload exceeds the {max_bytes // (1024 * 1024)} MB limit",
            )
        content.write(chunk)
    return content.getvalue()


@router.get("/{document_id}/assets/{asset_name}")
async def get_document_asset(
    document_id: UUID,
    asset_name: str,
    request: Request,
    owner_id: str = Depends(get_owner_id),
):
    if Path(asset_name).name != asset_name or Path(asset_name).suffix.lower() != ".png":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid asset"
        )
    async with request.app.state.session_factory() as session:
        document = await session.scalar(
            select(Document)
            .join(Source)
            .where(
                Document.id == document_id,
                Source.owner_id == owner_id,
            )
        )
        if document is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
            )
    path = request.app.state.document_storage.path(f"assets/{document_id}/{asset_name}")
    base_dir = request.app.state.document_storage.path(
        f"assets/{document_id}"
    ).resolve()
    if base_dir not in path.resolve().parents:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid asset"
        )
    if not path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found"
        )
    return FileResponse(path, media_type="image/png")


def _response(document: Document) -> DocumentResponse:
    return DocumentResponse(
        id=document.id,
        document_id=document.id,
        source_id=document.source_id,
        source_key=document.source.source_key,
        title=document.title,
        version_number=document.version_number,
        status=document.status,
        is_current=document.is_current,
        original_filename=document.original_filename,
        page_count=document.page_count,
        byte_size=document.byte_size,
        warnings=list(document.warnings or []),
        error_message=document.error_message,
        ingestion_progress=document.ingestion_progress,
        created_at=document.created_at,
        updated_at=document.updated_at,
    )


@router.post("", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED)
async def upload_document(
    request: Request,
    file: UploadFile = File(...),  # noqa: B008 - FastAPI parameter declaration
    source_key: str | None = Form(None),
    owner_id: str = Depends(get_owner_id),
) -> DocumentResponse:
    if request.app.state.job_queue is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"message": "Document processing is unavailable"},
        )
    filename = file.filename
    if (
        file.content_type not in {"application/pdf", "application/x-pdf"}
        or not filename
        or not filename.lower().endswith(".pdf")
    ):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Only PDF uploads are supported",
        )
    if (
        len(filename) > 255
        or "/" in filename
        or "\\" in filename
        or any(ord(character) < 32 or ord(character) == 127 for character in filename)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid filename"
        )
    content = await _read_upload(
        file, request.app.state.settings.ingestion.max_upload_bytes
    )
    if not content.startswith(b"%PDF-"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Upload is not a valid PDF"
        )
    content_hash = hashlib.sha256(content).hexdigest()
    async with request.app.state.session_factory() as session:
        source = None
        if source_key:
            source = await session.scalar(
                select(Source)
                .where(
                    Source.source_key == source_key.strip(),
                    Source.owner_id == owner_id,
                )
                .with_for_update()
            )
            if source is None or source.deleted_at is not None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Source not found"
                )
            existing = await session.scalar(
                select(Document)
                .options(selectinload(Document.source))
                .where(
                    Document.source_id == source.id,
                    Document.content_hash == content_hash,
                )
            )
            if existing is not None:
                enrich_wide_event(
                    action="document.upload.duplicate",
                    document={
                        "id": str(existing.id),
                        "source_id": str(existing.source_id),
                        "version": existing.version_number,
                        "status": existing.status,
                        "byte_size": len(content),
                    },
                )
                return _response(existing)
        else:
            source = Source(
                owner_id=owner_id,
                source_key=str(uuid4()),
                title=Path(filename).stem,
            )
            session.add(source)
            await session.flush()
        version_number = (
            await session.scalar(
                select(func.coalesce(func.max(Document.version_number), 0) + 1).where(
                    Document.source_id == source.id
                )
            )
        ) or 1
        document_id = uuid4()
        storage_key = request.app.state.document_storage.key_for_original(
            document_id, filename
        )
        request.app.state.document_storage.write(storage_key, content)
        document = Document(
            id=document_id,
            source_id=source.id,
            title=Path(filename).stem,
            slug=f"{source.source_key}-v{version_number}",
            source_path=storage_key,
            storage_key=storage_key,
            source_type="pdf",
            original_filename=filename,
            content_type=file.content_type,
            byte_size=len(content),
            content_hash=content_hash,
            page_count=0,
            version_number=version_number,
            status="queued",
            is_current=False,
        )
        session.add(document)
        await session.commit()
        await session.refresh(document, attribute_names=["source"])
    await request.app.state.job_queue.enqueue_job(
        "run_document_ingestion", str(document.id), inject_job_context()
    )
    enrich_wide_event(
        action="document.upload",
        document={
            "id": str(document.id),
            "source_id": str(document.source_id),
            "version": document.version_number,
            "status": document.status,
            "byte_size": document.byte_size,
            "content_type": document.content_type,
        },
    )
    return _response(document)


@router.get("", response_model=DocumentListResponse)
async def list_documents(
    request: Request,
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    owner_id: str = Depends(get_owner_id),
) -> DocumentListResponse:
    async with request.app.state.session_factory() as session:
        owned_documents = (
            select(Document).join(Source).where(Source.owner_id == owner_id)
        )
        total = (
            await session.scalar(
                select(func.count()).select_from(owned_documents.subquery())
            )
            or 0
        )
        result = await session.execute(
            select(Document)
            .options(selectinload(Document.source))
            .join(Source)
            .where(Source.owner_id == owner_id)
            .order_by(Document.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
        response = DocumentListResponse(
            items=[_response(document) for document in result.scalars()],
            limit=limit,
            offset=offset,
            total=total,
        )
        enrich_wide_event(
            action="document.list",
            result_count=len(response.items),
            total=total,
            pagination={"limit": limit, "offset": offset},
        )
        return response


@router.get("/{document_id}", response_model=DocumentResponse)
async def get_document(
    document_id: UUID, request: Request, owner_id: str = Depends(get_owner_id)
) -> DocumentResponse:
    async with request.app.state.session_factory() as session:
        document = await session.scalar(
            select(Document)
            .options(selectinload(Document.source))
            .join(Source)
            .where(Document.id == document_id, Source.owner_id == owner_id)
        )
        if document is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
            )
        enrich_wide_event(
            action="document.get",
            document={
                "id": str(document.id),
                "source_id": str(document.source_id),
                "version": document.version_number,
                "status": document.status,
            },
        )
        return _response(document)


@router.post("/{document_id}/retries", response_model=DocumentResponse)
async def create_document_retry(
    document_id: UUID, request: Request, owner_id: str = Depends(get_owner_id)
) -> DocumentResponse:
    if request.app.state.job_queue is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"message": "Document processing is unavailable"},
        )
    async with request.app.state.session_factory() as session:
        document = await session.scalar(
            select(Document)
            .options(selectinload(Document.source))
            .join(Source)
            .where(Document.id == document_id, Source.owner_id == owner_id)
        )
        if document is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
            )
        if document.status != "failed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only failed documents can be retried",
            )
        document.status = "queued"
        document.error_message = None
        await session.commit()
        await session.refresh(document, attribute_names=["source"])
    await request.app.state.job_queue.enqueue_job(
        "run_document_ingestion", str(document_id), inject_job_context()
    )
    enrich_wide_event(
        action="document.retry",
        document={
            "id": str(document.id),
            "source_id": str(document.source_id),
            "version": document.version_number,
            "status": document.status,
        },
    )
    return _response(document)


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: UUID, request: Request, owner_id: str = Depends(get_owner_id)
) -> None:
    async with request.app.state.session_factory() as session:
        document = await session.scalar(
            select(Document)
            .options(selectinload(Document.source))
            .join(Source)
            .where(Document.id == document_id, Source.owner_id == owner_id)
        )
        if document is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
            )
        document.source.deleted_at = datetime.now(UTC)
        versions = list(
            await session.scalars(
                select(Document).where(Document.source_id == document.source_id)
            )
        )
        for version in versions:
            version.status = "deleted"
            version.is_current = False
        await session.commit()

        for version in versions:
            try:
                await request.app.state.qdrant_store.set_document_eligibility(
                    str(version.id), False
                )
            except Exception as exc:  # noqa: BLE001 - reconciliation must not block deletion
                record_degradation(
                    "document_delete_index_reconciliation",
                    document_id=str(version.id),
                    error_type=type(exc).__name__,
                )
        enrich_wide_event(
            action="document.delete",
            document={
                "id": str(document.id),
                "source_id": str(document.source_id),
                "version_count": len(versions),
                "status": "deleted",
            },
        )
