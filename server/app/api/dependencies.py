from __future__ import annotations

DEMO_OWNER_ID = "demo-owner"


def get_owner_id() -> str:
    """Resolve the trusted owner identity for API ownership checks."""
    return DEMO_OWNER_ID
