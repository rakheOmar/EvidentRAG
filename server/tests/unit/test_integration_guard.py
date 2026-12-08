from __future__ import annotations

import pytest

from app.core.config import get_settings
from tests.conftest import _integration_settings
from tests.support.settings import (
    destructive_schema_reset_enabled,
    is_disposable_database,
    is_loopback_host,
)

settings = get_settings()


@pytest.mark.parametrize(
    ("database_name", "expected"),
    [
        pytest.param("evidentrag_test", True, id="test-suffix"),
        pytest.param("test_evidentrag", True, id="test-prefix"),
        pytest.param(
            "test_run_0123456789abcdef0123456789abcdef",
            True,
            id="run-specific-test-prefix",
        ),
        pytest.param("evidentrag", False, id="development-database"),
        pytest.param("production-test", False, id="hyphenated-production-name"),
        pytest.param("contest", False, id="test-substring-only"),
    ],
)
def test_disposable_database_name_requires_a_test_segment(
    database_name: str, expected: bool
) -> None:
    assert is_disposable_database(database_name) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("true", True, id="explicit-opt-in"),
        pytest.param("false", False, id="explicit-opt-out"),
        pytest.param("1", False, id="ambiguous-truthy-value"),
    ],
)
def test_destructive_schema_reset_requires_explicit_true(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    monkeypatch.setenv("TEST_ALLOW_DESTRUCTIVE_SCHEMA_RESET", value)

    assert destructive_schema_reset_enabled() is expected


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        pytest.param("127.0.0.1", True, id="ipv4-loopback"),
        pytest.param("localhost", True, id="localhost"),
        pytest.param("::1", True, id="ipv6-loopback"),
        pytest.param("10.0.0.5", False, id="remote-address"),
        pytest.param("db.internal", False, id="remote-name"),
    ],
)
def test_destructive_schema_reset_requires_a_loopback_host(
    host: str, expected: bool
) -> None:
    assert is_loopback_host(host) is expected


def test_integration_settings_use_the_explicit_test_database(monkeypatch) -> None:
    monkeypatch.setenv("TEST_POSTGRES_DB", "test_run_0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("TEST_POSTGRES_PORT", "55432")
    monkeypatch.setenv("TEST_ALLOW_DESTRUCTIVE_SCHEMA_RESET", "true")

    integration_settings = _integration_settings(settings)

    assert integration_settings is not settings
    assert integration_settings.db.db == "test_run_0123456789abcdef0123456789abcdef"
    assert integration_settings.db.port == 55432
    assert settings.db.db != integration_settings.db.db
