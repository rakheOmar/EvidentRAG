from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import cast
from uuid import UUID, uuid4

import pytest
from redis.asyncio import Redis
from sqlalchemy import func, select

from app.application.query_pipeline.query_pipeline import CLIENT_ERROR_MESSAGE
from app.infrastructure.db.models import JobRecord, Message, OutboxEvent, Thread
from app.infrastructure.messaging.outbox_dispatcher import reconcile_jobs


class _FakeJobQueue:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    async def enqueue_job(
        self,
        function_name: str,
        message_id: str,
        trace_context: dict[str, str],
    ) -> None:
        self.calls.append((function_name, message_id, trace_context))


class _FakeDispatch:
    def __init__(self, *, available: bool = True) -> None:
        self.available = available


@pytest.fixture(autouse=True)
def _restore_app_state(client):
    state = client.app.state
    settings = state.settings
    job_queue = state.job_queue
    outbox_dispatch = getattr(state, "outbox_dispatch", None)
    yield
    state.settings = settings
    state.job_queue = job_queue
    state.outbox_dispatch = outbox_dispatch


def _query_intent(client, assistant_message_id: str) -> dict[str, object] | None:
    async def _load_intent() -> dict[str, object] | None:
        async with client.app.state.session_factory() as session:
            job = await session.scalar(
                select(JobRecord).where(
                    JobRecord.job_type == "query",
                    JobRecord.payload["message_id"].astext == assistant_message_id,
                )
            )
            if job is None:
                return None
            event = await session.scalar(
                select(OutboxEvent).where(OutboxEvent.aggregate_id == job.id)
            )
            assert event is not None, "submission did not persist its outbox event"
            return {
                "job_status": job.status,
                "event_type": event.event_type,
                "dispatched_at": event.dispatched_at,
            }

    return client.portal.call(_load_intent)


@pytest.mark.integration
def test_thread_submission_default_path_enqueues_arq_without_stranding_turn(
    client,
) -> None:
    queue = _FakeJobQueue()
    client.app.state.job_queue = queue

    created = client.post(
        "/api/v1/threads", json={"content": "What is durable dispatch?"}
    )
    assert created.status_code == 201, created.text
    created_body = created.json()

    appended = client.post(
        f"/api/v1/threads/{created_body['thread']['id']}/messages",
        json={"content": "And how does retry work?"},
    )
    assert appended.status_code == 201, appended.text
    appended_body = appended.json()

    assistant_message_ids = [
        created_body["assistant_message"]["id"],
        appended_body["assistant_message"]["id"],
    ]
    assert [call[:2] for call in queue.calls] == [
        ("run_message_pipeline", assistant_message_id)
        for assistant_message_id in assistant_message_ids
    ]
    for assistant_message_id in assistant_message_ids:
        assert _query_intent(client, assistant_message_id) is None


@pytest.mark.integration
def test_thread_submission_with_durable_dispatch_persists_job_and_outbox(
    client,
) -> None:
    settings = client.app.state.settings
    client.app.state.settings = replace(
        settings,
        messaging=replace(settings.messaging, durable_query_dispatch=True),
    )
    client.app.state.job_queue = None
    client.app.state.outbox_dispatch = _FakeDispatch()
    try:
        created = client.post(
            "/api/v1/threads", json={"content": "What is durable dispatch?"}
        )
        assert created.status_code == 201, created.text
        created_body = created.json()

        appended = client.post(
            f"/api/v1/threads/{created_body['thread']['id']}/messages",
            json={"content": "And how does retry work?"},
        )
        assert appended.status_code == 201, appended.text
        appended_body = appended.json()
    finally:
        client.app.state.settings = settings
        client.app.state.outbox_dispatch = None

    for assistant_message_id in (
        created_body["assistant_message"]["id"],
        appended_body["assistant_message"]["id"],
    ):
        assert _query_intent(client, assistant_message_id) == {
            "job_status": "queued",
            "event_type": "query.submitted",
            "dispatched_at": None,
        }


@pytest.mark.integration
def test_durable_submission_is_busy_without_a_running_dispatcher(client) -> None:
    settings = client.app.state.settings
    client.app.state.settings = replace(
        settings,
        messaging=replace(settings.messaging, durable_query_dispatch=True),
    )
    client.app.state.job_queue = None
    client.app.state.outbox_dispatch = None
    try:
        response = client.post(
            "/api/v1/threads", json={"content": "What is durable dispatch?"}
        )
    finally:
        client.app.state.settings = settings

    assert response.status_code == 503

    async def _thread_count() -> int:
        async with client.app.state.session_factory() as session:
            return (await session.scalar(select(func.count()).select_from(Thread))) or 0

    assert client.portal.call(_thread_count) == 0


@pytest.mark.integration
def test_durable_submission_is_busy_when_dispatch_loop_is_unavailable(client) -> None:
    settings = client.app.state.settings
    client.app.state.settings = replace(
        settings,
        messaging=replace(settings.messaging, durable_query_dispatch=True),
    )
    client.app.state.job_queue = None
    client.app.state.outbox_dispatch = _FakeDispatch(available=False)
    try:
        response = client.post(
            "/api/v1/threads", json={"content": "What is durable dispatch?"}
        )
    finally:
        client.app.state.settings = settings
        client.app.state.outbox_dispatch = None

    assert response.status_code == 503

    async def _thread_count() -> int:
        async with client.app.state.session_factory() as session:
            return (await session.scalar(select(func.count()).select_from(Thread))) or 0

    assert client.portal.call(_thread_count) == 0


class _RecordingRedis:
    def __init__(self, redis) -> None:
        self._redis = redis
        self.published: list[tuple[str, str]] = []

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return await self._redis.publish(channel, message)


def _enable_durable_mode(client) -> None:
    settings = client.app.state.settings
    client.app.state.settings = replace(
        settings, messaging=replace(settings.messaging, durable_query_dispatch=True)
    )
    client.app.state.job_queue = None
    client.app.state.outbox_dispatch = _FakeDispatch()


@pytest.mark.integration
def test_exhausted_lease_terminates_message_and_sse_replay(client) -> None:
    _enable_durable_mode(client)
    created = client.post(
        "/api/v1/threads", json={"content": "What is durable dispatch?"}
    )
    assert created.status_code == 201, created.text
    body = created.json()
    thread_id = body["thread"]["id"]
    message_id = body["assistant_message"]["id"]

    async def _exhaust_job() -> None:
        async with client.app.state.session_factory() as session:
            job = await session.scalar(
                select(JobRecord).where(
                    JobRecord.payload["message_id"].astext == message_id
                )
            )
            assert job is not None
            job.status = "running"
            job.attempts = job.max_attempts
            job.lease_token = uuid4()
            job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()

    client.portal.call(_exhaust_job)
    recorder = _RecordingRedis(client.app.state.redis)
    reconciliation = client.portal.call(
        partial(
            reconcile_jobs,
            client.app.state.session_factory,
            redis=cast(Redis, recorder),
        )
    )
    second = client.portal.call(
        partial(
            reconcile_jobs,
            client.app.state.session_factory,
            redis=cast(Redis, recorder),
        )
    )

    assert reconciliation.finalized == 1
    assert reconciliation.terminated_messages == 1
    assert second.finalized == 0
    published = [
        json.loads(message)["data"]
        for channel, message in recorder.published
        if channel == f"message:{message_id}:events"
    ]
    assert len(published) == 1
    assert published[0]["error"] is True
    assert published[0]["error_message"] == CLIENT_ERROR_MESSAGE

    async def _message_status() -> str:
        async with client.app.state.session_factory() as session:
            message = await session.get(Message, UUID(message_id))
            assert message is not None
            return message.status

    assert client.portal.call(_message_status) == "failed"

    stream = client.get(f"/api/v1/threads/{thread_id}/messages/{message_id}/events")
    assert stream.status_code == 200
    assert stream.text.count("event: done") == 1
    assert '"error":true' in stream.text


@pytest.mark.integration
def test_stop_cancels_outstanding_durable_job_and_returns_message_state(client) -> None:
    _enable_durable_mode(client)
    created = client.post(
        "/api/v1/threads", json={"content": "What is durable dispatch?"}
    )
    assert created.status_code == 201, created.text
    body = created.json()
    thread_id = body["thread"]["id"]
    message_id = body["assistant_message"]["id"]

    stopped = client.post(f"/api/v1/threads/{thread_id}/messages/{message_id}/stop")
    assert stopped.status_code == 200, stopped.text
    stopped_body = stopped.json()
    assert stopped_body["id"] == message_id
    assert stopped_body["status"] == "cancelled"
    assert stopped_body["completed_at"] is not None

    async def _job_state() -> tuple[str, object, object]:
        async with client.app.state.session_factory() as session:
            job = await session.scalar(
                select(JobRecord).where(
                    JobRecord.payload["message_id"].astext == message_id
                )
            )
            assert job is not None
            return job.status, job.lease_token, job.lease_until

    assert client.portal.call(_job_state) == ("cancelled", None, None)

    repeated = client.post(f"/api/v1/threads/{thread_id}/messages/{message_id}/stop")
    assert repeated.status_code == 409

    missing = client.post(f"/api/v1/threads/{thread_id}/messages/{uuid4()}/stop")
    assert missing.status_code == 404

    unknown_thread = client.post(
        f"/api/v1/threads/{uuid4()}/messages/{message_id}/stop"
    )
    assert unknown_thread.status_code == 404


@pytest.mark.integration
def test_stop_is_rejected_when_durable_dispatch_is_disabled(client) -> None:
    created = client.post(
        "/api/v1/threads", json={"content": "What is durable dispatch?"}
    )
    assert created.status_code == 201, created.text
    body = created.json()

    response = client.post(
        f"/api/v1/threads/{body['thread']['id']}"
        f"/messages/{body['assistant_message']['id']}/stop"
    )

    assert response.status_code == 409
    assert response.json()["error"]["message"] == (
        "Stopping a message requires durable query dispatch"
    )


@pytest.mark.integration
def test_stop_succeeds_while_durable_dispatch_is_unavailable(client) -> None:
    _enable_durable_mode(client)
    created = client.post(
        "/api/v1/threads", json={"content": "What is durable dispatch?"}
    )
    assert created.status_code == 201, created.text
    body = created.json()
    client.app.state.outbox_dispatch = _FakeDispatch(available=False)

    response = client.post(
        f"/api/v1/threads/{body['thread']['id']}"
        f"/messages/{body['assistant_message']['id']}/stop"
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"


@pytest.mark.integration
def test_stop_replays_single_terminal_cancelled_event(client) -> None:
    _enable_durable_mode(client)
    created = client.post(
        "/api/v1/threads", json={"content": "What is durable dispatch?"}
    )
    assert created.status_code == 201, created.text
    body = created.json()
    thread_id = body["thread"]["id"]
    message_id = body["assistant_message"]["id"]

    stopped = client.post(f"/api/v1/threads/{thread_id}/messages/{message_id}/stop")
    assert stopped.status_code == 200, stopped.text

    detail = client.get(f"/api/v1/threads/{thread_id}")
    assert detail.status_code == 200, detail.text
    assistant = next(
        message for message in detail.json()["messages"] if message["id"] == message_id
    )
    assert assistant["status"] == "cancelled"

    stream = client.get(f"/api/v1/threads/{thread_id}/messages/{message_id}/events")
    assert stream.status_code == 200
    assert stream.text.count("event: done") == 1
    data = json.loads(stream.text.split("data: ", 1)[1].splitlines()[0])
    assert data["cancelled"] is True
    assert data["error"] is False


@pytest.mark.integration
def test_failed_message_replays_single_terminal_error_event(client) -> None:
    _enable_durable_mode(client)
    created = client.post(
        "/api/v1/threads", json={"content": "What is durable dispatch?"}
    )
    assert created.status_code == 201, created.text
    body = created.json()
    thread_id = body["thread"]["id"]
    message_id = body["assistant_message"]["id"]

    async def fail_message() -> None:
        async with client.app.state.session_factory() as session:
            assistant = await session.get(Message, UUID(message_id))
            assert assistant is not None
            assistant.status = "failed"
            assistant.error_message = CLIENT_ERROR_MESSAGE
            await session.commit()

    client.portal.call(fail_message)

    stream = client.get(f"/api/v1/threads/{thread_id}/messages/{message_id}/events")
    assert stream.status_code == 200
    assert stream.text.count("event: done") == 1
    data = json.loads(stream.text.split("data: ", 1)[1].splitlines()[0])
    assert data["error"] is True
    assert data["error_message"] == CLIENT_ERROR_MESSAGE
