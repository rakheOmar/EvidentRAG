from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Literal, cast
from uuid import UUID

from app.api.schemas.threads import AnswerResponse, EvidenceResponse
from app.application.query_pipeline.content_parts import answer_content_parts
from app.infrastructure.db.models import Evidence


def format_evidence_asset_url(
    document_id: UUID | str, asset_key: str | None
) -> str | None:
    """Build the API asset URL for a visual evidence item's stored asset key."""
    if not asset_key:
        return None
    asset_name = str(asset_key).rsplit("/", 1)[-1]
    return f"/api/v1/documents/{document_id}/assets/{asset_name}"


def build_evidence_response(
    evidence: Evidence,
    *,
    metadata: Mapping[str, object] | None = None,
) -> EvidenceResponse:
    """Hydrate a persisted ``Evidence`` ORM row into an API ``EvidenceResponse``."""
    extra = evidence.extra or {}
    asset_key = extra.get("asset_key")
    erm_meta = metadata or {}
    document = evidence.document
    return EvidenceResponse(
        id=evidence.id,
        content=evidence.content,
        context_header=evidence.context_header or "",
        document_title=(document.title if document is not None else None) or "",
        document_slug=(document.slug if document is not None else None) or "",
        page=evidence.page,
        erm_state=cast(Literal["boost", "penalty"] | None, erm_meta.get("erm_state")),
        erm_multiplier=cast(float | None, erm_meta.get("erm_multiplier")),
        kind=extra.get("kind", "text"),
        asset_key=asset_key,
        asset_url=format_evidence_asset_url(evidence.document_id, asset_key),
        bounding_box=extra.get("bounding_box"),
    )


def evidence_response_to_content_dict(ev: EvidenceResponse) -> dict[str, object]:
    """Project an ``EvidenceResponse`` to the canonical dict shape."""
    return cast(dict[str, object], ev.model_dump(mode="json"))


def build_live_evidence_dict(
    evidence: Evidence,
    *,
    metadata: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Assemble the live pipeline evidence dict emitted during answer streaming."""
    return evidence_response_to_content_dict(
        build_evidence_response(evidence, metadata=metadata)
    )


def build_sse_event(event: str, data: Mapping[str, object]) -> str:
    """Serialize one SSE pub/sub message in the shape the stream consumes."""
    return json.dumps({"event": event, "data": data})


def build_done_sse_payload(
    *,
    thread_id: UUID | str,
    message_id: UUID | str,
    answer: AnswerResponse | Mapping[str, object] | None = None,
    error: bool = False,
    error_message: str | None = None,
    cancelled: bool = False,
) -> dict[str, object]:
    """Build the terminal ``done`` SSE event payload for live and replayed turns."""
    base: dict[str, object] = {
        "thread_id": str(thread_id),
        "message_id": str(message_id),
    }
    if cancelled:
        return {
            **base,
            "content_parts": [],
            "error": False,
            "cancelled": True,
        }
    if error or error_message is not None:
        return {
            **base,
            "content_parts": [],
            "error": True,
            "error_message": error_message or "Message failed",
        }
    if answer is None:
        return {
            **base,
            "content_parts": [],
            "error": False,
        }
    if isinstance(answer, AnswerResponse):
        return {
            **answer.model_dump(mode="json"),
            **base,
            "error": False,
        }
    evidence = cast(list[dict[str, object]], answer["evidence"])
    full_text = cast(str, answer["full_text"])
    return {
        **base,
        "content_parts": answer_content_parts(full_text, evidence),
        "reasoning_trace": answer["reasoning_trace"],
        "segments": answer["segments"],
        "evidence": evidence,
        "context_usage": answer["context_usage"],
        "full_text": full_text,
        "id": answer["id"],
        "error": False,
    }


def build_done_sse_event(
    *,
    thread_id: UUID | str,
    message_id: UUID | str,
    answer: AnswerResponse | Mapping[str, object] | None = None,
    error: bool = False,
    error_message: str | None = None,
    cancelled: bool = False,
) -> str:
    """Build the terminal ``done`` SSE message for live, replayed, and reconciled turns."""
    return build_sse_event(
        "done",
        build_done_sse_payload(
            thread_id=thread_id,
            message_id=message_id,
            answer=answer,
            error=error,
            error_message=error_message,
            cancelled=cancelled,
        ),
    )
