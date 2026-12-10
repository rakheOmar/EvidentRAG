from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select

from app.core.config import get_settings
from app.infrastructure.db.models import Document, Evidence, Source
from app.infrastructure.db.session import create_engine, create_session_factory
from app.infrastructure.qdrant.client import QdrantStore


@dataclass(frozen=True, slots=True)
class MissingPointsReport:
    owner_id: str
    absent_by_document: dict[UUID, tuple[UUID, ...]]
    payload_mismatches_by_document: dict[UUID, tuple[UUID, ...]]
    documents_scanned: int
    points_checked: int
    scan_complete: bool


async def diagnose_missing_points(
    session,
    qdrant,
    *,
    owner_id: str,
    max_documents: int = 100,
    max_points: int = 10_000,
    batch_size: int = 128,
    max_requests: int = 100,
) -> MissingPointsReport:
    if not owner_id or min(max_documents, max_points, batch_size, max_requests) < 1:
        raise ValueError("owner and all scan bounds must be positive")

    docs_result = await session.scalars(
        select(Document.id)
        .join(Source, Source.id == Document.source_id)
        .where(
            Source.owner_id == owner_id,
            Document.status.in_(("ready", "ready_with_warnings")),
            Document.is_current.is_(True),
        )
        .order_by(Document.id)
        .limit(max_documents + 1)
    )
    docs = list(docs_result)
    scan_complete = len(docs) <= max_documents
    docs = docs[:max_documents]
    absent_by_document: dict[UUID, tuple[UUID, ...]] = {}
    payload_mismatches_by_document: dict[UUID, tuple[UUID, ...]] = {}
    points_checked = requests = 0

    for doc_id in docs:
        evidence_result = await session.scalars(
            select(Evidence.id)
            .where(Evidence.document_id == doc_id)
            .order_by(Evidence.id)
            .limit(max_points - points_checked + 1)
        )
        evidence_ids = list(evidence_result)
        if len(evidence_ids) > max_points - points_checked:
            scan_complete = False
            break
        missing: list[UUID] = []
        payload_mismatch_ids: list[UUID] = []
        processed = 0
        for offset in range(0, len(evidence_ids), batch_size):
            if requests >= max_requests:
                scan_complete = False
                break
            ids = evidence_ids[offset : offset + batch_size]
            points_checked += len(ids)
            processed += len(ids)
            requests += 1
            points = await qdrant.client.retrieve(
                qdrant.collection,
                ids=[str(item) for item in ids],
                with_payload=True,
                with_vectors=False,
            )
            returned = {UUID(str(point.id)): point for point in points}
            missing.extend(item for item in ids if item not in returned)
            payload_mismatch_ids.extend(
                item
                for item in ids
                if item in returned
                and (returned[item].payload or {}).get("document_id") != str(doc_id)
            )
        if processed < len(evidence_ids):
            break
        candidate_findings = set(missing) | set(payload_mismatch_ids)
        if candidate_findings:
            still_current = await session.scalar(
                select(Document.id)
                .join(Source, Source.id == Document.source_id)
                .where(
                    Document.id == doc_id,
                    Source.owner_id == owner_id,
                    Document.status.in_(("ready", "ready_with_warnings")),
                    Document.is_current.is_(True),
                )
            )
            surviving = (
                set(
                    await session.scalars(
                        select(Evidence.id).where(
                            Evidence.document_id == doc_id,
                            Evidence.id.in_(candidate_findings),
                        )
                    )
                )
                if still_current
                else set()
            )
            if not still_current or surviving != candidate_findings:
                scan_complete = False
            else:
                if missing:
                    absent_by_document[doc_id] = tuple(sorted(missing))
                if payload_mismatch_ids:
                    payload_mismatches_by_document[doc_id] = tuple(
                        sorted(payload_mismatch_ids)
                    )

    return MissingPointsReport(
        owner_id,
        absent_by_document,
        payload_mismatches_by_document,
        len(docs),
        points_checked,
        scan_complete,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only bounded diagnostic of ready/current Qdrant points."
    )
    parser.add_argument("--owner-id", required=True)
    parser.add_argument("--max-documents", type=int, default=100)
    parser.add_argument("--max-points", type=int, default=10_000)
    parser.add_argument("--batch-size", type=int, default=128)
    parser.add_argument("--max-requests", type=int, default=100)
    return parser


async def _run(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = create_engine(settings.db)
    store = QdrantStore(settings.qdrant)
    try:
        async with create_session_factory(engine)() as session:
            report = await diagnose_missing_points(
                session,
                store,
                owner_id=args.owner_id,
                max_documents=args.max_documents,
                max_points=args.max_points,
                batch_size=args.batch_size,
                max_requests=args.max_requests,
            )
        print(
            json.dumps(
                {
                    "owner_id": report.owner_id,
                    "documents_scanned": report.documents_scanned,
                    "points_checked": report.points_checked,
                    "scan_complete": report.scan_complete,
                    "consistency": "best_effort_non_atomic",
                    "absent_by_document": {
                        str(document_id): [str(item) for item in ids]
                        for document_id, ids in report.absent_by_document.items()
                    },
                    "payload_mismatches_by_document": {
                        str(document_id): [str(item) for item in ids]
                        for document_id, ids in report.payload_mismatches_by_document.items()
                    },
                    "note": (
                        "scan_complete means no configured bound was exceeded and "
                        "no observed lifecycle race invalidated a finding; results "
                        "are best-effort and not an atomic snapshot. "
                        "No data was modified or reconstructed."
                    ),
                },
                indent=2,
            )
        )
        return 0 if report.scan_complete else 2
    finally:
        await store.close()
        await engine.dispose()


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    try:
        result = asyncio.run(_run(args))
    except ValueError as exc:
        parser.error(str(exc))
    raise SystemExit(result)


if __name__ == "__main__":
    main()
