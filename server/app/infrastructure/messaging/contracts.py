from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID


@dataclass(frozen=True)
class JobDeliverySpec:
    """Routing and consumer identity contract for a job type."""

    event_type: str
    identity_key: str


JOB_DELIVERY_CONTRACTS: dict[str, JobDeliverySpec] = {
    "query": JobDeliverySpec(
        event_type="query.submitted",
        identity_key="message_id",
    ),
    "ingestion": JobDeliverySpec(
        event_type="document.ingestion_requested",
        identity_key="document_id",
    ),
}


def get_job_delivery_spec(job_type: str) -> JobDeliverySpec:
    try:
        return JOB_DELIVERY_CONTRACTS[job_type]
    except KeyError as exc:
        raise ValueError(f"unsupported job_type: {job_type}") from exc


def validate_trace_context(trace_context: object) -> dict[str, str] | None:
    if trace_context is None:
        return None
    if not isinstance(trace_context, Mapping) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in trace_context.items()
    ):
        raise ValueError("trace_context must map strings to strings")
    return dict(trace_context)


def parse_job_delivery_payload(
    job_type: str, payload: Mapping[str, Any]
) -> tuple[str, str, dict[str, str] | None]:
    """Validate consumer-facing identity and optional trace_context for a job."""
    spec = get_job_delivery_spec(job_type)
    identity = payload.get(spec.identity_key)
    if not isinstance(identity, str) or not identity:
        raise ValueError(f"{job_type} job payload requires {spec.identity_key}")
    trace_context = validate_trace_context(payload.get("trace_context"))
    return spec.event_type, identity, trace_context


def build_job_delivery_envelope(
    *, job_id: UUID, job_type: str, payload: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Construct the outbound event type and payload envelope for a job delivery."""
    spec = get_job_delivery_spec(job_type)
    event_type, identity, trace_context = parse_job_delivery_payload(job_type, payload)
    envelope: dict[str, Any] = {
        "job_id": str(job_id),
        "job_type": job_type,
        spec.identity_key: identity,
    }
    if trace_context is not None:
        envelope["trace_context"] = trace_context
    return event_type, envelope
