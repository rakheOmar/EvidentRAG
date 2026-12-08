from __future__ import annotations

from uuid import UUID

import pytest

from app.api.dependencies import get_owner_id
from app.infrastructure.db.models import Source, Thread

pytestmark = pytest.mark.integration


def test_upload_and_query_are_isolated_by_trusted_owner_dependency(client) -> None:
    current_owner = "owner-a"
    client.app.dependency_overrides[get_owner_id] = lambda: current_owner
    client.app.state.job_queue = _JobQueue()
    try:
        upload_a = client.post(
            "/api/v1/documents?owner_id=owner-b",
            files={"file": ("a.pdf", b"%PDF-1.7\na", "application/pdf")},
            headers={"x-owner-id": "owner-b"},
        )
        thread_a = client.post(
            "/api/v1/threads",
            json={"content": "Owner A question", "owner_id": "owner-b"},
            headers={"x-owner-id": "owner-b"},
        )
        assert upload_a.status_code == 201
        assert thread_a.status_code == 201
        document_a = upload_a.json()["document_id"]
        thread_id_a = thread_a.json()["thread"]["id"]

        current_owner = "owner-b"
        upload_b = client.post(
            "/api/v1/documents",
            files={"file": ("b.pdf", b"%PDF-1.7\nb", "application/pdf")},
        )
        thread_b = client.post("/api/v1/threads", json={"content": "Owner B question"})
        assert upload_b.status_code == 201
        assert thread_b.status_code == 201
        document_b = upload_b.json()["document_id"]
        thread_id_b = thread_b.json()["thread"]["id"]

        assert {
            item["document_id"]
            for item in client.get("/api/v1/documents?owner_id=owner-a").json()["items"]
        } == {document_b}
        assert client.get(f"/api/v1/documents/{document_a}").status_code == 404
        assert (
            client.get(f"/api/v1/documents/{document_a}").json()["error"]["code"]
            == "not_found"
        )
        assert {item["id"] for item in client.get("/api/v1/threads").json()} == {
            thread_id_b
        }
        assert client.get(f"/api/v1/threads/{thread_id_a}").status_code == 404
        denied_append = client.post(
            f"/api/v1/threads/{thread_id_a}/messages",
            json={"content": "Cross-owner query"},
        )
        assert denied_append.status_code == 404

        async def assert_persisted_owners() -> None:
            async with client.app.state.session_factory() as session:
                source_a = await session.get(Source, UUID(upload_a.json()["source_id"]))
                source_b = await session.get(Source, UUID(upload_b.json()["source_id"]))
                persisted_thread_a = await session.get(Thread, UUID(thread_id_a))
                persisted_thread_b = await session.get(Thread, UUID(thread_id_b))
                assert source_a is not None and source_a.owner_id == "owner-a"
                assert source_b is not None and source_b.owner_id == "owner-b"
                assert (
                    persisted_thread_a is not None
                    and persisted_thread_a.owner_id == "owner-a"
                )
                assert (
                    persisted_thread_b is not None
                    and persisted_thread_b.owner_id == "owner-b"
                )

        client.portal.call(assert_persisted_owners)
    finally:
        client.app.dependency_overrides.pop(get_owner_id, None)


class _JobQueue:
    async def enqueue_job(self, function_name: str, *args, **kwargs) -> None:
        return None
