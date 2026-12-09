from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.operator.missing_points import diagnose_missing_points


class Session:
    def __init__(self, documents, evidence, *, still_current=True, surviving=None):
        self.documents = documents
        self.evidence = evidence
        self.still_current = still_current
        self.surviving = surviving
        self.scalar_calls = 0

    async def scalars(self, statement):
        if self.scalar_calls == 0:
            self.scalar_calls += 1
            return self.documents
        self.scalar_calls += 1
        if self.scalar_calls == 3:
            return self.surviving if self.surviving is not None else self.evidence
        return self.evidence

    async def scalar(self, statement):
        return self.still_current


class Qdrant:
    collection = "evidence"

    def __init__(self, found, document_id: str = "", payloads=None):
        self.found = found
        self.document_id: str = document_id
        self.payloads = payloads or {}
        self.calls = []
        self.client = self

    async def retrieve(self, collection, *, ids, **kwargs):
        self.calls.append(ids)
        return [
            SimpleNamespace(
                id=item,
                payload=self.payloads.get(item, {"document_id": self.document_id}),
                vector={"dense": [0.1]},
            )
            for item in ids
            if item in self.found
        ]


@pytest.mark.asyncio
async def test_reports_confirmed_missing_ids_for_ready_current_owner_only():
    doc, first, absent = uuid4(), uuid4(), uuid4()
    session = Session([doc], [first, absent], surviving=[absent])
    qdrant = Qdrant({str(first)}, str(doc))

    report = await diagnose_missing_points(
        session, qdrant, owner_id="owner-a", batch_size=1
    )

    assert report.absent_by_document == {doc: (absent,)}
    assert report.payload_mismatches_by_document == {}
    assert report.scan_complete
    assert report.points_checked == 2
    assert len(qdrant.calls) == 2


@pytest.mark.asyncio
async def test_deletion_race_marks_scan_incomplete_instead_of_reporting_repair():
    doc, absent = uuid4(), uuid4()
    session = Session([doc], [absent], still_current=False)
    qdrant = Qdrant(set(), str(doc))

    report = await diagnose_missing_points(session, qdrant, owner_id="owner-a")

    assert report.absent_by_document == {}
    assert not report.scan_complete


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"document_id": "other-document"}, {}])
async def test_returned_point_with_wrong_or_missing_document_payload_is_distinct(
    payload,
):
    doc, evidence_id = uuid4(), uuid4()
    session = Session([doc], [evidence_id], surviving=[evidence_id])
    qdrant = Qdrant({str(evidence_id)}, str(doc), payloads={str(evidence_id): payload})

    report = await diagnose_missing_points(session, qdrant, owner_id="owner-a")

    assert report.absent_by_document == {}
    assert report.payload_mismatches_by_document == {doc: (evidence_id,)}
    assert report.scan_complete


@pytest.mark.asyncio
async def test_request_cap_marks_partial_scan():
    doc, a, b = uuid4(), uuid4(), uuid4()
    session = Session([doc], [a, b])
    qdrant = Qdrant({str(a), str(b)}, str(doc))

    report = await diagnose_missing_points(
        session, qdrant, owner_id="owner-a", batch_size=1, max_requests=1
    )

    assert not report.scan_complete
    assert report.points_checked == 1
    assert len(qdrant.calls) == 1


@pytest.mark.asyncio
async def test_document_cap_marks_partial_scan():
    session = Session([uuid4(), uuid4()], [])
    qdrant = Qdrant(set())

    report = await diagnose_missing_points(
        session, qdrant, owner_id="owner-a", max_documents=1
    )

    assert not report.scan_complete
    assert report.documents_scanned == 1


def test_bounds_must_be_positive():
    with pytest.raises(ValueError):
        import asyncio

        asyncio.run(
            diagnose_missing_points(None, None, owner_id="owner-a", max_points=0)
        )
