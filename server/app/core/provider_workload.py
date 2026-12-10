"""Context propagated to provider-call boundaries for workload admission."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_provider_workload: ContextVar[str] = ContextVar("provider_workload", default="other")


def current_provider_workload() -> str:
    """Return the active workload label; unknown callers are conservative."""
    return _provider_workload.get()


@contextmanager
def query_provider_workload() -> Iterator[None]:
    """Mark provider calls made by the Query pipeline as Query workload."""
    token = _provider_workload.set("query")
    try:
        yield
    finally:
        _provider_workload.reset(token)
