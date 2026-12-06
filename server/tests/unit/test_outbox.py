from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.db.models import OutboxEvent
from app.infrastructure.db.outbox import (
    DefinitivePublishError,
    FailedOutboxEvent,
    dispatch_outbox_batch,
    enqueue_outbox_event,
    find_failed_outbox_event,
    list_failed_outbox_events,
    sanitize_outbox_error,
)


class Session:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, instance: object) -> None:
        self.added.append(instance)


@pytest.mark.asyncio
async def test_enqueue_outbox_event_adds_stable_dispatch_intent() -> None:
    session = Session()
    event_id = uuid4()
    aggregate_id = uuid4()

    event = enqueue_outbox_event(
        cast(AsyncSession, session),
        event_id=event_id,
        event_type="query.submitted",
        aggregate_type="message",
        aggregate_id=aggregate_id,
        payload={"message_id": str(aggregate_id)},
    )

    assert session.added == [event]
    assert isinstance(event, OutboxEvent)
    assert event.id == UUID(str(event_id))
    assert event.aggregate_type == "message"
    assert event.aggregate_id == aggregate_id
    assert event.event_type == "query.submitted"
    assert event.payload == {"message_id": str(aggregate_id)}
    assert event.dispatched_at is None


class Result:
    def __init__(self, rows: list[dict] | None = None, rowcount: int = 1) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def mappings(self) -> Result:
        return self

    def __iter__(self) -> Iterator[dict]:
        return iter(self._rows)

    def all(self) -> list[dict]:
        return self._rows

    def one_or_none(self) -> dict | None:
        return self._rows[0] if self._rows else None


class LookupSession:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.statements: list[str] = []
        self.parameters: list[dict | None] = []

    async def execute(self, statement: object, params: dict | None = None) -> Result:
        self.statements.append(str(statement))
        self.parameters.append(params)
        return Result(self.rows)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        (
            "DefinitivePublishError: unroutable",
            "DefinitivePublishError: unroutable",
        ),
        ("password=hunter2", "[redacted]=[redacted]"),
        (
            "postgresql://user:hunter2@db:5432/evidentrag",
            "postgresql://[redacted]@db:5432/evidentrag",
        ),
        ("Authorization: Bearer abc.def", "[redacted]: [redacted]"),
        (
            "credential-secret and message-secret",
            "[redacted]-[redacted] and message-[redacted]",
        ),
    ],
)
def test_sanitize_outbox_error_strips_credentials(
    raw: str | None, expected: str
) -> None:
    assert sanitize_outbox_error(raw) == expected


@pytest.mark.asyncio
async def test_list_failed_outbox_events_never_returns_raw_diagnostics() -> None:
    event_id = uuid4()
    failed_at = datetime(2020, 1, 1, tzinfo=UTC)
    session = LookupSession(
        [
            {
                "id": event_id,
                "event_type": "query.submitted",
                "failed_at": failed_at,
                "retry_count": 2,
                "last_error": "password=hunter2",
            }
        ]
    )

    events = await list_failed_outbox_events(cast(AsyncSession, session), limit=5)

    assert events == [
        FailedOutboxEvent(
            event_id=event_id,
            event_type="query.submitted",
            failed_at=failed_at,
            retry_count=2,
            last_error="[redacted]=[redacted]",
        )
    ]
    assert "LIMIT :limit" in session.statements[0]


@pytest.mark.asyncio
async def test_find_failed_outbox_event_looks_up_by_id_and_sanitizes() -> None:
    event_id = uuid4()
    failed_at = datetime(2020, 1, 1, tzinfo=UTC)
    session = LookupSession(
        [
            {
                "id": event_id,
                "event_type": "query.submitted",
                "failed_at": failed_at,
                "retry_count": 1,
                "last_error": "credential-secret",
            }
        ]
    )

    event = await find_failed_outbox_event(
        cast(AsyncSession, session), event_id=event_id
    )

    assert event is not None
    assert event.event_id == event_id
    assert event.last_error == "[redacted]-[redacted]"
    assert "id = :event_id" in session.statements[0]
    assert session.parameters[0] == {"event_id": event_id}


@pytest.mark.asyncio
async def test_find_failed_outbox_event_returns_none_when_absent() -> None:
    session = LookupSession([])

    assert (
        await find_failed_outbox_event(cast(AsyncSession, session), event_id=uuid4())
        is None
    )


class DispatchSession:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.statements: list[str] = []
        self.parameters: list[dict | None] = []
        self.commits = 0

    async def execute(self, statement: object, params: dict | None = None) -> Result:
        sql = str(statement)
        self.statements.append(sql)
        self.parameters.append(params)
        if "FOR UPDATE SKIP LOCKED" in sql:
            return Result(self.rows)
        return Result()

    async def commit(self) -> None:
        self.commits += 1


class SessionContext:
    def __init__(self, session: DispatchSession) -> None:
        self.session = session

    async def __aenter__(self) -> DispatchSession:
        return self.session

    async def __aexit__(self, *_: object) -> None:
        return None


class Publisher:
    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure
        self.published: list[tuple[str, str, dict]] = []

    async def publish(self, *, event_type: str, message_id: str, payload: dict) -> None:
        self.published.append((message_id, event_type, payload))
        if self.failure:
            raise self.failure


@pytest.mark.asyncio
async def test_dispatch_confirms_before_marking_delivered_and_preserves_trace() -> None:
    event_id = uuid4()
    payload = {"traceparent": "00-trace-span-01", "message_id": "m-1"}
    claim = DispatchSession(
        [
            {
                "id": event_id,
                "event_type": "query.submitted",
                "aggregate_type": "message",
                "aggregate_id": uuid4(),
                "payload": payload,
                "attempts": 1,
                "retry_count": 0,
                "lease_token": uuid4(),
            }
        ]
    )
    completion = DispatchSession([])
    sessions = iter((claim, completion))
    publisher = Publisher()

    count = await dispatch_outbox_batch(
        cast(async_sessionmaker, lambda: SessionContext(next(sessions))),
        publisher,
        batch_size=1,
    )

    assert count == 1
    assert publisher.published == [(str(event_id), "query.submitted", payload)]
    assert claim.commits == 1
    assert completion.commits == 1
    assert "FOR UPDATE SKIP LOCKED" in claim.statements[0]
    assert "LIMIT 1" in claim.statements[0]
    assert "attempts = attempts + 1" not in claim.statements[0]
    assert "dispatched_at" in completion.statements[0]


@pytest.mark.asyncio
async def test_dispatch_records_bounded_retry_diagnostic_after_publish_error() -> None:
    event_id = uuid4()
    claim = DispatchSession(
        [
            {
                "id": event_id,
                "event_type": "query.submitted",
                "aggregate_type": "message",
                "aggregate_id": uuid4(),
                "payload": {"traceparent": "trace"},
                "attempts": 1,
                "retry_count": 3,
                "lease_token": uuid4(),
            }
        ]
    )
    failure_update = DispatchSession([])
    sessions = iter((claim, failure_update))

    count = await dispatch_outbox_batch(
        cast(
            async_sessionmaker,
            lambda: SessionContext(next(sessions, DispatchSession([]))),
        ),
        Publisher(DefinitivePublishError("broker rejected message")),
        batch_size=1,
        base_backoff_seconds=4.0,
        max_backoff_seconds=30.0,
    )

    assert count == 0
    assert claim.commits == 1
    assert failure_update.commits == 1
    assert "last_error" in failure_update.statements[0]
    assert "available_at" in failure_update.statements[0]
    assert "CASE WHEN :definitive THEN 1 ELSE 0 END" in failure_update.statements[0]
    assert "retry_count = retry_count + 1" in failure_update.statements[0]
    params = failure_update.parameters[0]
    assert params is not None
    assert 15 <= params["delay"] <= 30


@pytest.mark.asyncio
async def test_expired_lease_is_claimable_again() -> None:
    event_id = uuid4()
    # A claim query returns any eligible row, including a row whose prior
    # lease expired; the stable event id makes the retry idempotency key.
    claim = DispatchSession(
        [
            {
                "id": event_id,
                "event_type": "query.submitted",
                "aggregate_type": "message",
                "aggregate_id": uuid4(),
                "payload": {},
                "attempts": 10,
                "retry_count": 1,
                "lease_token": uuid4(),
            }
        ]
    )
    completion = DispatchSession([])
    sessions = iter((claim, completion))

    await dispatch_outbox_batch(
        cast(
            async_sessionmaker,
            lambda: SessionContext(next(sessions, DispatchSession([]))),
        ),
        Publisher(),
        batch_size=1,
    )

    assert claim.commits == 1
    assert completion.commits == 1
    assert "lease_until <= now()" in claim.statements[0]
    assert "attempts <" not in claim.statements[0]


@pytest.mark.asyncio
async def test_dispatch_claims_one_event_at_a_time_for_long_batches() -> None:
    event_id = uuid4()
    claim = DispatchSession(
        [
            {
                "id": event_id,
                "event_type": "query.submitted",
                "aggregate_type": "message",
                "aggregate_id": uuid4(),
                "payload": {},
                "attempts": 0,
                "retry_count": 0,
                "lease_token": uuid4(),
            }
        ]
    )
    completion = DispatchSession([])
    sessions = iter((claim, completion))
    publisher = Publisher()

    await dispatch_outbox_batch(
        cast(
            async_sessionmaker,
            lambda: SessionContext(next(sessions, DispatchSession([]))),
        ),
        publisher,
        batch_size=25,
        lease_seconds=1,
    )

    assert "LIMIT 1" in claim.statements[0]
    assert len(publisher.published) == 1


@pytest.mark.asyncio
async def test_ambiguous_publish_error_does_not_consume_definitive_retry_budget() -> (
    None
):
    event_id = uuid4()
    claim = DispatchSession(
        [
            {
                "id": event_id,
                "event_type": "query.submitted",
                "aggregate_type": "message",
                "aggregate_id": uuid4(),
                "payload": {},
                "attempts": 9,
                "retry_count": 0,
                "lease_token": uuid4(),
            }
        ]
    )
    retry = DispatchSession([])
    sessions = iter((claim, retry))

    await dispatch_outbox_batch(
        cast(
            async_sessionmaker,
            lambda: SessionContext(next(sessions, DispatchSession([]))),
        ),
        Publisher(TimeoutError("confirmation outcome unknown")),
        batch_size=1,
        max_attempts=10,
    )

    assert ":definitive" in retry.statements[0]
    assert "failed_at = CASE" in retry.statements[0]
    assert "retry_count = retry_count + 1" in retry.statements[0]
    params = retry.parameters[0]
    assert params is not None
    assert params["definitive"] is False


@pytest.mark.asyncio
async def test_large_retry_count_keeps_backoff_within_cap() -> None:
    claim = DispatchSession(
        [
            {
                "id": uuid4(),
                "event_type": "query.submitted",
                "aggregate_type": "message",
                "aggregate_id": uuid4(),
                "payload": {},
                "attempts": 0,
                "retry_count": 2048,
                "lease_token": uuid4(),
            }
        ]
    )
    retry = DispatchSession([])
    sessions = iter((claim, retry))

    await dispatch_outbox_batch(
        cast(
            async_sessionmaker,
            lambda: SessionContext(next(sessions, DispatchSession([]))),
        ),
        Publisher(TimeoutError("confirmation outcome unknown")),
        batch_size=1,
        base_backoff_seconds=4.0,
        max_backoff_seconds=30.0,
    )

    params = retry.parameters[0]
    assert params is not None
    assert 15 <= params["delay"] <= 30
