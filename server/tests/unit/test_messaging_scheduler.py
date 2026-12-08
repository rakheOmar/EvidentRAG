from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from app.infrastructure.messaging.scheduler import _run_once


class _Connection:
    def __init__(self, *, acquire: bool = True, unlock_error: Exception | None = None):
        self.acquire = acquire
        self.unlock_error = unlock_error
        self.invalidated = False
        self.unlocked = False

    async def scalar(self, statement: Any, _parameters: Any = None) -> bool:
        sql = str(statement)
        if "pg_try_advisory_lock" in sql:
            return self.acquire
        if "pg_advisory_unlock" in sql:
            if self.unlock_error is not None:
                raise self.unlock_error
            self.unlocked = True
            return True
        raise AssertionError(f"unexpected SQL: {sql}")

    async def invalidate(self) -> None:
        self.invalidated = True


class _Engine:
    def __init__(self, connection: _Connection):
        self.connection = connection

    @asynccontextmanager
    async def connect(self):
        yield self.connection


@pytest.mark.asyncio
async def test_run_once_invalidates_connection_when_unlock_fails() -> None:
    unlock_error = RuntimeError("unlock failed")
    connection = _Connection(unlock_error=unlock_error)
    calls = 0

    async def action(_ctx: Any) -> None:
        nonlocal calls
        calls += 1

    with pytest.raises(RuntimeError, match="unlock failed") as caught:
        await _run_once(
            {"runtime": type("Runtime", (), {"engine": _Engine(connection)})()},
            "job_lease_reconciliation",
            action,
        )

    assert caught.value is unlock_error
    assert connection.invalidated is True
    assert calls == 1


@pytest.mark.asyncio
async def test_run_once_preserves_action_error_when_unlock_also_fails() -> None:
    action_error = ValueError("maintenance failed")
    connection = _Connection(unlock_error=RuntimeError("unlock failed"))

    async def action(_ctx: Any) -> None:
        raise action_error

    with pytest.raises(ValueError, match="maintenance failed") as caught:
        await _run_once(
            {"runtime": type("Runtime", (), {"engine": _Engine(connection)})()},
            "job_lease_reconciliation",
            action,
        )

    assert caught.value is action_error
    assert any("unlock failed" in note for note in caught.value.__notes__)
    assert connection.invalidated is True


@pytest.mark.asyncio
async def test_run_once_skips_action_when_another_replica_holds_lock() -> None:
    connection = _Connection(acquire=False)
    calls = 0

    async def action(_ctx: Any) -> None:
        nonlocal calls
        calls += 1

    await _run_once(
        {"runtime": type("Runtime", (), {"engine": _Engine(connection)})()},
        "job_lease_reconciliation",
        action,
    )

    assert calls == 0
    assert connection.unlocked is False
