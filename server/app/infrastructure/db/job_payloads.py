"""Typed access to the durable query job payload."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypedDict
from uuid import UUID

from sqlalchemy import ColumnElement

from app.infrastructure.db.models import JobRecord

MESSAGE_ID_KEY = "message_id"
JOB_ID_KEY = "job_id"


class QueryJobPayload(TypedDict):
    message_id: str
    trace_context: dict[str, str]


def query_job_payload(
    *, message_id: UUID, trace_context: Mapping[str, str]
) -> QueryJobPayload:
    return {"message_id": str(message_id), "trace_context": dict(trace_context)}


def message_id_from_payload(payload: Mapping[str, object]) -> UUID | None:
    raw = payload.get(MESSAGE_ID_KEY)
    if raw is None:
        return None
    try:
        return UUID(str(raw))
    except ValueError:
        return None


def message_id_column() -> ColumnElement[str]:
    return JobRecord.payload[MESSAGE_ID_KEY].astext


def job_id_from_payload(payload: Mapping[str, object]) -> UUID | None:
    raw = payload.get(JOB_ID_KEY)
    if raw is None:
        return None
    try:
        return UUID(str(raw))
    except ValueError:
        return None
