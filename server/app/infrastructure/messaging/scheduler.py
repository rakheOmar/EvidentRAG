"""PostgreSQL-coordinated maintenance schedule for the durable worker."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

logger = logging.getLogger(__name__)

# Stable, application-specific PostgreSQL advisory lock keys. A session lock is
# held for the complete maintenance action, so separate worker replicas cannot
# run the same scheduled action concurrently.
_LOCK_KEYS = {
    "deleted_document_cleanup": 741_029_001,
    "document_eligibility_reconciliation": 741_029_002,
    "job_lease_reconciliation": 741_029_003,
}


async def _run_once(ctx: Mapping[str, Any], name: str, action: Callable) -> None:
    engine = ctx["runtime"].engine
    async with engine.connect() as connection:
        acquired = await connection.scalar(
            text("SELECT pg_try_advisory_lock(:lock_key)"),
            {"lock_key": _LOCK_KEYS[name]},
        )
        if not acquired:
            return
        try:
            await action(ctx)
        except BaseException as action_error:
            try:
                await _unlock(connection, name)
            except BaseException as unlock_error:  # noqa: BLE001 - cancellation must not return a locked connection to the pool
                await _invalidate(connection, unlock_error)
                action_error.add_note(
                    f"Failed to release maintenance lock {name}: {unlock_error!r}"
                )
            raise
        else:
            try:
                await _unlock(connection, name)
            except BaseException as unlock_error:
                await _invalidate(connection, unlock_error)
                raise


async def _unlock(connection: Any, name: str) -> None:
    released = await connection.scalar(
        text("SELECT pg_advisory_unlock(:lock_key)"),
        {"lock_key": _LOCK_KEYS[name]},
    )
    if not released:
        raise RuntimeError(f"Maintenance lock {name} was not held at release")


async def _invalidate(connection: Any, cause: BaseException) -> None:
    """Keep a possibly lock-owning session out of the connection pool."""
    try:
        await connection.invalidate()
    except BaseException as invalidate_error:  # noqa: BLE001 - preserve the original failure
        cause.add_note(f"Connection invalidation also failed: {invalidate_error!r}")


def _due_actions(ctx: Mapping[str, Any], now: datetime) -> list[tuple[str, Callable]]:
    # ARQ's minute=0 schedule is hourly; cron(unique=True) defaults to each
    # minute. Cleanup retains its original daily 03:00 UTC schedule.
    from app.worker import (
        cleanup_deleted_documents,
        reconcile_document_eligibility,
        reconcile_job_leases,
    )

    actions: list[tuple[str, Callable]] = []
    if now.minute == 0:
        actions.append(
            ("document_eligibility_reconciliation", reconcile_document_eligibility)
        )
    if now.hour == 3 and now.minute == 0:
        actions.append(("deleted_document_cleanup", cleanup_deleted_documents))
    messaging = ctx["settings"].messaging
    if messaging.durable_query_dispatch or messaging.durable_ingestion_dispatch:
        actions.append(("job_lease_reconciliation", reconcile_job_leases))
    return actions


async def run_scheduled_maintenance(ctx: Mapping[str, Any]) -> None:
    """Check UTC cron boundaries and run tasks under shared DB locks.

    PostgreSQL locks prevent overlapping runs across replicas, but are not a
    once-per-slot ledger: restarts or delayed replicas may repeat a slot.
    The cleanup, eligibility reconciliation, and durable lease reconciliation
    actions are designed as repeatable maintenance, and must tolerate
    at-least-once invocation.
    """
    last_slot: datetime | None = None
    while True:
        now = datetime.now(UTC)
        slot = now.replace(second=0, microsecond=0)
        if slot != last_slot:
            last_slot = slot
            for name, action in _due_actions(ctx, now):
                try:
                    await _run_once(ctx, name, action)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "scheduled_maintenance_failed", extra={"job": name}
                    )
        next_minute = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        await asyncio.sleep(
            max(0.01, (next_minute - datetime.now(UTC)).total_seconds())
        )
