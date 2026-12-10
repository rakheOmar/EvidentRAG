from __future__ import annotations

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from qdrant_client.http.models import Filter, HasIdCondition, IsEmptyCondition

from app.core.config import QdrantSettings
from app.infrastructure.qdrant.client import PAYLOAD_OWNER_ID, QdrantStore
from app.infrastructure.qdrant.owner_backfill import (
    backfill_legacy_owners,
    backfill_missing_owners,
)


@pytest.fixture
def settings() -> QdrantSettings:
    return QdrantSettings(
        url="http://qdrant:6333",
        evidence_collection="evidentrag_evidence",
        vector_dimensions=1024,
    )


async def test_backfill_missing_owners_paginates_and_only_sets_unowned_points(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    pages = [
        (
            [
                SimpleNamespace(id="evidence-1", payload={"document_id": "doc-1"}),
                SimpleNamespace(id="evidence-2", payload={"document_id": "doc-2"}),
            ],
            "cursor-2",
        ),
        (
            [SimpleNamespace(id="evidence-3", payload={"document_id": "doc-3"})],
            None,
        ),
    ]
    mock_client.scroll.side_effect = [*pages, *pages]
    resolved: list[list[str]] = []

    async def resolve(ids: list[str]) -> dict[str, str]:
        resolved.append(ids)
        return {point_id: f"owner-{point_id[-1]}" for point_id in ids}

    store = QdrantStore(settings=settings, client=mock_client)
    submitted = await backfill_missing_owners(store, resolve, batch_size=2)

    assert submitted == 3
    assert resolved == [["evidence-1", "evidence-2"], ["evidence-3"]]
    assert [item.kwargs["offset"] for item in mock_client.scroll.await_args_list] == [
        None,
        "cursor-2",
        None,
        "cursor-2",
    ]
    assert [
        cast(HasIdCondition, cast(list, update.kwargs["points"].must)[1]).has_id[0]
        for update in mock_client.set_payload.await_args_list
    ] == ["evidence-1", "evidence-2", "evidence-3"]
    for update in mock_client.set_payload.await_args_list:
        assert update.kwargs["wait"] is True
        selector = update.kwargs["points"]
        assert isinstance(selector, Filter)
        missing_owner = cast(IsEmptyCondition, cast(list, selector.must)[0])
        assert missing_owner.is_empty.key == PAYLOAD_OWNER_ID


async def test_backfill_missing_owners_fails_closed_for_unmapped_points(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    mock_client.scroll.return_value = (
        [
            SimpleNamespace(id=f"orphan-{index}", payload={"document_id": "missing"})
            for index in range(25)
        ],
        None,
    )
    store = QdrantStore(settings=settings, client=mock_client)

    async def resolve(ids: list[str]) -> dict[str, str]:
        return {}

    with pytest.raises(RuntimeError, match="could not resolve ownership") as error:
        await backfill_missing_owners(store, resolve, batch_size=25)

    message = str(error.value)
    assert "25 missing-owner Qdrant point(s)" in message
    assert "orphan-0" in message
    assert "orphan-19" in message
    assert "orphan-20" not in message
    mock_client.set_payload.assert_not_awaited()


@pytest.mark.parametrize("owner_id", ["", 42, {"id": "owner"}, ["owner"]])
async def test_backfill_missing_owners_reports_malformed_present_values(
    settings: QdrantSettings,
    owner_id: object,
) -> None:
    mock_client = AsyncMock()
    mock_client.scroll.return_value = (
        [SimpleNamespace(id="malformed-point", payload={PAYLOAD_OWNER_ID: owner_id})],
        None,
    )
    store = QdrantStore(settings=settings, client=mock_client)

    with pytest.raises(RuntimeError, match="manual remediation.*malformed-point"):
        await backfill_missing_owners(store, AsyncMock(), batch_size=10)

    mock_client.set_payload.assert_not_awaited()


async def test_backfill_missing_owners_rejects_whitespace_resolved_owner(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    point = SimpleNamespace(id="unowned", payload={})
    mock_client.scroll.side_effect = [([point], None), ([point], None)]
    store = QdrantStore(settings=settings, client=mock_client)

    async def resolve(ids: list[str]) -> dict[str, str]:
        return {ids[0]: " \t "}

    with pytest.raises(RuntimeError, match="could not resolve ownership"):
        await backfill_missing_owners(store, resolve)

    mock_client.set_payload.assert_not_awaited()


async def test_backfill_legacy_owners_rejects_non_uuid_point_id(
    settings: QdrantSettings,
) -> None:
    mock_client = AsyncMock()
    point = SimpleNamespace(id="not-a-uuid", payload={})
    mock_client.scroll.side_effect = [([point], None), ([point], None)]
    store = QdrantStore(settings=settings, client=mock_client)
    session_factory = AsyncMock()

    with pytest.raises(RuntimeError, match="non-Evidence Qdrant point id"):
        await backfill_legacy_owners(session_factory, store)

    mock_client.set_payload.assert_not_awaited()


async def test_backfill_legacy_owners_resolves_evidence_ids_via_session(
    settings: QdrantSettings,
) -> None:
    evidence_id = uuid4()
    mock_client = AsyncMock()
    point = SimpleNamespace(id=str(evidence_id), payload={})
    mock_client.scroll.side_effect = [([point], None), ([point], None), ([], None)]
    store = QdrantStore(settings=settings, client=mock_client)

    class _FakeResult:
        def all(self):
            return [(evidence_id, "owner-resolved")]

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def execute(self, statement):
            return _FakeResult()

    submitted = await backfill_legacy_owners(lambda: _FakeSession(), store)  # type: ignore[arg-type]

    assert submitted == 1
    mock_client.set_payload.assert_awaited_once()
    assert mock_client.set_payload.await_args.kwargs["payload"] == {
        PAYLOAD_OWNER_ID: "owner-resolved"
    }
