from __future__ import annotations

import logging
from typing import cast

from app.core.config import get_settings
from app.core.logging import ContextFilter, JsonFormatter, configure_logging


def test_context_filter_adds_shared_deployment_context(monkeypatch) -> None:
    monkeypatch.setenv("SERVICE_VERSION", "1.2.3")
    monkeypatch.setenv("COMMIT_SHA", "abc123")
    monkeypatch.setenv("SERVICE_INSTANCE_ID", "instance-7")
    monkeypatch.setenv("REGION", "ap-south-1")
    settings = get_settings()
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="test_event",
        args=(),
        exc_info=None,
    )

    ContextFilter(settings).filter(record)

    deployment_context = cast("dict[str, str]", record.__dict__)
    assert deployment_context["service_name"] == settings.otel.service_name
    assert deployment_context["environment"] == settings.app.environment
    assert deployment_context["version"] == "1.2.3"
    assert deployment_context["commit_hash"] == "abc123"
    assert deployment_context["instance_id"] == "instance-7"
    assert deployment_context["region"] == "ap-south-1"


def test_configure_logging_suppresses_duplicate_framework_events() -> None:
    configure_logging(get_settings())

    root_handler = logging.getLogger().handlers[0]
    assert isinstance(root_handler.formatter, JsonFormatter)

    for logger_name in (
        "uvicorn",
        "uvicorn.access",
        "uvicorn.error",
        "httpx",
        "httpcore",
        "arq",
        "arq.worker",
    ):
        assert logging.getLogger(logger_name).level == logging.ERROR
