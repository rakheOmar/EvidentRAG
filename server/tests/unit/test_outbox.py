from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import ClauseElement

from app.infrastructure.db.models import OutboxEvent
from app.infrastructure.db.outbox import (
    MAX_FAILED_OUTBOX_LIMIT,
    MAX_STORED_ERROR_LENGTH,
    DefinitivePublishError,
    FailedOutboxEvent,
    _retry_delay,
    dispatch_outbox_batch,
    enqueue_outbox_event,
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
    assert event.id == event_id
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

    async def execute(
        self, statement: ClauseElement, params: dict[str, Any] | None = None
    ) -> Result:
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
    raw: str | None, expected: str | None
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


@pytest.mark.asyncio
async def test_list_failed_outbox_events_enforces_shared_max_limit() -> None:
    session = LookupSession([])

    with pytest.raises(ValueError, match=str(MAX_FAILED_OUTBOX_LIMIT)):
        await list_failed_outbox_events(
            cast(AsyncSession, session), limit=MAX_FAILED_OUTBOX_LIMIT + 1
        )


class DispatchSession:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.statements: list[str] = []
        self.parameters: list[dict[str, Any]] = []
        self.commits = 0

    async def execute(
        self, statement: ClauseElement, params: dict[str, Any] | None = None
    ) -> Result:
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = compiled.string
        self.statements.append(sql)
        self.parameters.append(dict(compiled.params or {}) | (params or {}))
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
async def test_dispatch_records_bounded_retry_diagnostic_after_publish_error() -> None:
    event_id = uuid4()
    claim = DispatchSession(
        [
            {
                "id": event_id,
                "event_type": "query.submitted",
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
        Publisher(DefinitivePublishError("broker rejected message " + "x" * 2500)),
        batch_size=1,
        base_backoff_seconds=4.0,
        max_backoff_seconds=30.0,
    )

    assert count == 0
    assert claim.commits == 1
    assert failure_update.commits == 1
    params = failure_update.parameters[0]
    assert params["definitive"] is True
    assert len(params["last_error"]) == MAX_STORED_ERROR_LENGTH
    delay_values = [
        v for k, v in params.items() if isinstance(v, float) and k != "definitive"
    ]
    assert any(15 <= delay <= 30 for delay in delay_values)


@pytest.mark.asyncio
async def test_dispatch_outbox_batch_processes_multiple_events_and_stops_when_empty() -> (
    None
):
    first_id, second_id = uuid4(), uuid4()
    sessions = iter(
        (
            DispatchSession(
                [
                    {
                        "id": first_id,
                        "event_type": "query.submitted",
                        "payload": {"message_id": "m-1"},
                        "attempts": 0,
                        "retry_count": 0,
                    }
                ]
            ),
            DispatchSession([]),
            DispatchSession(
                [
                    {
                        "id": second_id,
                        "event_type": "query.submitted",
                        "payload": {"message_id": "m-2"},
                        "attempts": 0,
                        "retry_count": 0,
                    }
                ]
            ),
            DispatchSession([]),
            DispatchSession([]),
        )
    )
    publisher = Publisher()

    delivered = await dispatch_outbox_batch(
        cast(
            async_sessionmaker,
            lambda: SessionContext(next(sessions, DispatchSession([]))),
        ),
        publisher,
        batch_size=5,
    )

    assert delivered == 2
    assert publisher.published == [
        (str(first_id), "query.submitted", {"message_id": "m-1"}),
        (str(second_id), "query.submitted", {"message_id": "m-2"}),
    ]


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

    assert "%(definitive)s" in retry.statements[0]
    assert "failed_at=CASE" in retry.statements[0]
    assert "retry_count=(outbox_events.retry_count +" in retry.statements[0]
    params = retry.parameters[0]
    assert params["definitive"] is False


@pytest.mark.asyncio
async def test_large_retry_count_keeps_backoff_within_cap() -> None:
    claim = DispatchSession(
        [
            {
                "id": uuid4(),
                "event_type": "query.submitted",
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
    delay_values = [
        v for k, v in params.items() if isinstance(v, float) and k != "definitive"
    ]
    assert any(15 <= delay <= 30 for delay in delay_values)


def test_retry_delay_returns_zero_when_backoff_disabled() -> None:
    assert (
        _retry_delay(
            {"retry_count": 0},
            base_backoff_seconds=0,
            max_backoff_seconds=30,
        )
        == 0
    )
    assert (
        _retry_delay(
            {"retry_count": 0},
            base_backoff_seconds=4,
            max_backoff_seconds=0,
        )
        == 0
    )


@pytest.mark.asyncio
async def test_dispatch_outbox_batch_validates_arguments() -> None:
    session_factory = cast(
        async_sessionmaker, lambda: SessionContext(DispatchSession([]))
    )
    publisher = Publisher()

    with pytest.raises(ValueError, match="batch_size"):
        await dispatch_outbox_batch(session_factory, publisher, batch_size=0)
    with pytest.raises(ValueError, match="lease_seconds"):
        await dispatch_outbox_batch(session_factory, publisher, lease_seconds=0)
    with pytest.raises(ValueError, match="max_attempts"):
        await dispatch_outbox_batch(session_factory, publisher, max_attempts=0)
    with pytest.raises(ValueError, match="backoff"):
        await dispatch_outbox_batch(session_factory, publisher, base_backoff_seconds=-1)
