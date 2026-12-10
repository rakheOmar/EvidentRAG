from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory

from app.infrastructure.db.migrations import _adoption_revision
from app.infrastructure.db.models import Base


def test_empty_database_runs_migrations_from_base() -> None:
    assert _adoption_revision(set(), set()) is None


def test_unversioned_legacy_schema_is_adopted_at_initial_revision() -> None:
    assert _adoption_revision({"documents", "evidence"}, {"id", "title"}) == (
        "20260630_00"
    )


def test_unversioned_current_schema_is_adopted_before_constraint_migration() -> None:
    assert (
        _adoption_revision(
            {"documents", "evidence", "sources"},
            {"id", "source_id", "version_number", "status", "is_current"},
        )
        == "20260711_01"
    )


def test_versioned_schema_is_never_restamped() -> None:
    assert (
        _adoption_revision(
            {"alembic_version", "documents", "sources"},
            {"id", "source_id"},
        )
        is None
    )


def test_message_cancellation_downgrade_refuses_cancelled_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_root = Path(__file__).resolve().parents[2]
    migration_path = (
        server_root / "migrations" / "versions" / "20261207_10_message_cancellation.py"
    )
    spec = importlib.util.spec_from_file_location(
        "test_message_cancellation_migration", migration_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class _Result:
        def scalar_one(self) -> int:
            return 1

    class _Bind:
        def execute(self, _statement: object) -> _Result:
            return _Result()

    monkeypatch.setattr(module.op, "get_bind", lambda: _Bind())
    monkeypatch.setattr(
        module.op,
        "drop_index",
        lambda *args, **kwargs: pytest.fail("downgrade dropped the index"),
    )

    with pytest.raises(RuntimeError, match="cancelled"):
        module.downgrade()


def test_alembic_env_targets_base_metadata_with_linear_head() -> None:
    server_root = Path(__file__).resolve().parents[2]
    cfg = Config(str(server_root / "alembic.ini"))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_heads() == ["20261209_12"]

    with EnvironmentContext(
        cfg,
        script,
        as_sql=True,
        output_buffer=io.StringIO(),
        fn=lambda _rev, _ctx: [],
    ):
        env_path = server_root / "migrations" / "env.py"
        spec = importlib.util.spec_from_file_location("test_alembic_env", env_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        assert module.target_metadata is Base.metadata
        assert {"job_records", "outbox_events", "documents"}.issubset(
            module.target_metadata.tables
        )
