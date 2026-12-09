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
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.dependencies import (
    DocumentStorageDep,
    QdrantStoreDep,
    SessionFactoryDep,
    SettingsDep,
    get_owner_id,
)
from app.api.schemas.documents import DocumentListResponse, DocumentResponse
from app.application.documents.lifecycle import document_is_retryable
from app.core.config import Settings
from app.core.logging import enrich_wide_event
from app.core.telemetry import inject_job_context, record_degradation
from app.infrastructure.db.job_lifecycle import create_job
from app.infrastructure.db.models import Document, JobRecord, Source
from app.infrastructure.db.scopes import owned_documents_stmt

router = APIRouter(prefix="/api/v1/documents", tags=["documents"])
_UPLOAD_READ_SIZE = 1024 * 1024
_INGESTION_ADMISSION_LOCK = 734921047


async def _check_ingestion_admission(
    session: AsyncSession, settings: Settings, owner_id: str
) -> None:
    messaging = settings.messaging
    if not messaging.ingestion_admission_enabled:
        return
    # One transaction-scoped lock serializes counts and job creation across API replicas.
    await session.execute(select(func.pg_advisory_xact_lock(_INGESTION_ADMISSION_LOCK)))
    assert messaging.ingestion_global_limit is not None
    assert messaging.ingestion_per_owner_limit is not None
    outstanding = JobRecord.status.in_(("queued", "running"))
    global_count = await session.scalar(
        select(func.count())
        .select_from(JobRecord)
        .where(JobRecord.job_type == "ingestion", outstanding)
    )
    owner_count = await session.scalar(
        select(func.count())
        .select_from(JobRecord)
        .where(
            JobRecord.job_type == "ingestion",
            outstanding,
            JobRecord.owner_id == owner_id,
        )
    )
    unattributed_count = await session.scalar(
        select(func.count())
        .select_from(JobRecord)
        .where(
            JobRecord.job_type == "ingestion", outstanding, JobRecord.owner_id.is_(None)
        )
    )
    if (
        (global_count or 0) >= messaging.ingestion_global_limit
        or (owner_count or 0) >= messaging.ingestion_per_owner_limit
        or (unattributed_count or 0) > 0
    ):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"message": "Document processing capacity is full"},
        )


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
    session_factory: SessionFactoryDep,
    document_storage: DocumentStorageDep,
    owner_id: str = Depends(get_owner_id),
):
    if Path(asset_name).name != asset_name or Path(asset_name).suffix.lower() != ".png":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid asset"
        )
    async with session_factory() as session:
        document = await session.scalar(
            owned_documents_stmt(owner_id).where(Document.id == document_id)
        )
        if document is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
            )
    path = document_storage.path(f"assets/{document_id}/{asset_name}")
    base_dir = document_storage.path(f"assets/{document_id}").resolve()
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
    session_factory: SessionFactoryDep,
    document_storage: DocumentStorageDep,
    settings: SettingsDep,
    file: UploadFile = File(...),  # noqa: B008 - FastAPI parameter declaration
    source_key: str | None = Form(None),
    owner_id: str = Depends(get_owner_id),
) -> DocumentResponse:
    outbox_dispatch = getattr(request.app.state, "outbox_dispatch", None)
    durable_available = outbox_dispatch is not None and getattr(
        outbox_dispatch, "available", False
    )
    if not durable_available:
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
    content = await _read_upload(file, settings.ingestion.max_upload_bytes)
    if not content.startswith(b"%PDF-"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Upload is not a valid PDF"
        )
    content_hash = hashlib.sha256(content).hexdigest()
    async with session_factory() as session:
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
        if source is None:
            await _check_ingestion_admission(session, settings, owner_id)
            source = Source(
                owner_id=owner_id,
                source_key=str(uuid4()),
                title=Path(filename).stem,
            )
            session.add(source)
            await session.flush()
        else:
            await _check_ingestion_admission(session, settings, owner_id)
        version_number = (
            await session.scalar(
                select(func.coalesce(func.max(Document.version_number), 0) + 1).where(
                    Document.source_id == source.id
                )
            )
        ) or 1
        document_id = uuid4()
        storage_key = document_storage.key_for_original(document_id, filename)
        document_storage.write(storage_key, content)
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
        await create_job(
            session,
            job_type="ingestion",
            owner_id=owner_id,
            max_attempts=settings.ingestion.retry_attempts,
            payload={
                "document_id": str(document_id),
                "trace_context": inject_job_context(),
            },
        )
        await session.commit()
        await session.refresh(document, attribute_names=["source"])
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
    session_factory: SessionFactoryDep,
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    owner_id: str = Depends(get_owner_id),
) -> DocumentListResponse:
    async with session_factory() as session:
        owned_documents = owned_documents_stmt(owner_id)
        total = (
            await session.scalar(
                select(func.count()).select_from(owned_documents.subquery())
            )
            or 0
        )
        result = await session.execute(
            owned_documents.options(selectinload(Document.source))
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
    document_id: UUID,
    session_factory: SessionFactoryDep,
    owner_id: str = Depends(get_owner_id),
) -> DocumentResponse:
    async with session_factory() as session:
        document = await session.scalar(
            owned_documents_stmt(owner_id)
            .options(selectinload(Document.source))
            .where(Document.id == document_id)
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
    request: Request,
    document_id: UUID,
    session_factory: SessionFactoryDep,
    settings: SettingsDep,
    owner_id: str = Depends(get_owner_id),
) -> DocumentResponse:
    outbox_dispatch = getattr(request.app.state, "outbox_dispatch", None)
    durable_available = outbox_dispatch is not None and getattr(
        outbox_dispatch, "available", False
    )
    if not durable_available:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"message": "Document processing is unavailable"},
        )
    lease_seconds = getattr(
        getattr(settings, "ingestion", None),
        "job_timeout_seconds",
        900,
    )
    async with session_factory() as session:
        source = await session.scalar(
            select(Source)
            .join(Document)
            .where(Document.id == document_id, Source.owner_id == owner_id)
            .with_for_update(of=Source)
        )
        if source is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
            )
        document = await session.scalar(
            select(Document)
            .options(selectinload(Document.source))
            .where(Document.id == document_id)
        )
        if document is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
            )
        if not document_is_retryable(document, source, lease_seconds):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Document cannot be retried in its current state",
            )
        await _check_ingestion_admission(session, settings, owner_id)
        document.status = "queued"
        document.error_message = None
        document.lease_token = None
        document.lease_until = None
        document.is_current = False
        await create_job(
            session,
            job_type="ingestion",
            owner_id=owner_id,
            max_attempts=settings.ingestion.retry_attempts,
            payload={
                "document_id": str(document_id),
                "trace_context": inject_job_context(),
            },
        )
        await session.commit()
        await session.refresh(document, attribute_names=["source"])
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
    document_id: UUID,
    session_factory: SessionFactoryDep,
    qdrant_store: QdrantStoreDep,
    owner_id: str = Depends(get_owner_id),
) -> None:
    async with session_factory() as session:
        source = await session.scalar(
            select(Source)
            .join(Document)
            .where(Document.id == document_id, Source.owner_id == owner_id)
            .with_for_update(of=Source)
        )
        if source is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
            )
        source.deleted_at = datetime.now(UTC)
        versions = list(
            await session.scalars(
                select(Document).where(Document.source_id == source.id)
            )
        )
        for version in versions:
            version.status = "deleted"
            version.is_current = False
            version.lease_token = None
            version.lease_until = None
        await session.commit()

        for version in versions:
            try:
                await qdrant_store.set_document_eligibility(str(version.id), False)
            except Exception as exc:  # noqa: BLE001 - reconciliation must not block deletion
                record_degradation(
                    "document_delete_index_reconciliation",
                    document_id=str(version.id),
                    error_type=type(exc).__name__,
                )
        enrich_wide_event(
            action="document.delete",
            document={
                "id": str(document_id),
                "source_id": str(source.id),
                "version_count": len(versions),
                "status": "deleted",
            },
        )
