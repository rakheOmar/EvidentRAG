"""Inspect and reset failed outbox events; never starts a dispatcher.

Run ``python -m app.infrastructure.db.outbox_recovery --help`` for usage.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime
from uuid import UUID

from app.core.config import get_settings
from app.infrastructure.db.outbox import (
    MAX_FAILED_OUTBOX_LIMIT,
    FailedOutboxEvent,
    find_failed_outbox_event,
    list_failed_outbox_events,
    recover_failed_outbox_event,
)
from app.infrastructure.db.session import create_engine, create_session_factory


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Inspect or reset definitive outbox failures. Fix the broker problem first; "
            "delivery is at-least-once and consumers must deduplicate event IDs. "
            "This command does not start a dispatcher."
        )
    )
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser(
        "list", help="show failed events, or one event via --event-id"
    )
    listing.add_argument(
        "--limit",
        type=int,
        default=50,
        choices=range(1, MAX_FAILED_OUTBOX_LIMIT + 1),
    )
    listing.add_argument(
        "--event-id", type=UUID, help="look up one failed event beyond the list page"
    )
    recovery = commands.add_parser("recover", help="reset one observed failure")
    recovery.add_argument("event_id", type=UUID)
    recovery.add_argument("failed_at", type=datetime.fromisoformat)
    recovery.add_argument("retry_count", type=int)
    return parser


def _print_event(event: FailedOutboxEvent) -> None:
    print(
        json.dumps(
            {
                "event_id": str(event.event_id),
                "event_type": event.event_type,
                "failed_at": event.failed_at.isoformat(),
                "retry_count": event.retry_count,
                "last_error": event.last_error,
            }
        )
    )


async def _run(args: argparse.Namespace) -> int:
    if args.command == "recover" and (
        args.failed_at.utcoffset() is None or args.retry_count < 1
    ):
        raise ValueError(
            "failed_at must include a timezone and retry_count be positive"
        )
    engine = create_engine(get_settings().db)
    try:
        async with create_session_factory(engine)() as session:
            if args.command == "list":
                if args.event_id is not None:
                    event = await find_failed_outbox_event(
                        session, event_id=args.event_id
                    )
                    if event is None:
                        print(f"No failed event {args.event_id}.")
                        return 1
                    _print_event(event)
                    return 0
                for event in await list_failed_outbox_events(session, limit=args.limit):
                    _print_event(event)
                return 0
            recovered = await recover_failed_outbox_event(
                session,
                event_id=args.event_id,
                failed_at=args.failed_at,
                retry_count=args.retry_count,
            )
            await session.commit()
            if recovered:
                print(
                    "Recovered event for retry; it is not dispatched yet. "
                    "Start a dispatcher to deliver it."
                )
                return 0
            print("No matching failure reset.")
            return 1
    finally:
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
