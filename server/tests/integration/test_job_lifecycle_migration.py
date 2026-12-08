from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import DatabaseSettings
from app.infrastructure.db.session import build_database_url
from tests.support.settings import is_disposable_database


@pytest.mark.integration
async def test_retry_migration_adds_available_at_and_updates_queue_index() -> None:
    database_name = os.getenv("TEST_POSTGRES_DB", "")
    if not is_disposable_database(database_name):
        pytest.skip(
            "set TEST_POSTGRES_DB to a disposable database to run PostgreSQL integration tests"
        )
    if os.getenv("TEST_POSTGRES_HOST", "127.0.0.1") != "127.0.0.1":
        pytest.fail("job lifecycle migration test only permits PostgreSQL at 127.0.0.1")
    if os.getenv("TEST_POSTGRES_PORT", "15432") != "15432":
        pytest.fail("job lifecycle migration test only permits PostgreSQL port 15432")

    schema = f"job_retry_migration_{uuid4().hex}"
    settings = DatabaseSettings(
        host="127.0.0.1",
        port=int(os.getenv("TEST_POSTGRES_PORT", "15432")),
        user=os.getenv("TEST_POSTGRES_USER", "evidentrag_test"),
        password=os.getenv("TEST_POSTGRES_PASSWORD", "evidentrag_test"),
        db=database_name,
    )
    url = build_database_url(settings)
    admin_engine = create_async_engine(url)
    await _create_schema(admin_engine, schema)
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    CREATE TABLE job_records (
                        id uuid PRIMARY KEY,
                        status text NOT NULL,
                        created_at timestamptz NOT NULL DEFAULT now()
                    )
                    """
                )
            )
            await connection.execute(
                text(
                    "CREATE INDEX ix_job_records_queued ON job_records "
                    "(created_at, id) WHERE status = 'queued'"
                )
            )
            await connection.run_sync(_apply_retry_migration)

            columns = await connection.execute(
                text(
                    "SELECT column_default, is_nullable FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = 'job_records' "
                    "AND column_name = 'available_at'"
                ),
                {"schema": schema},
            )
            column = columns.mappings().one()
            assert column["is_nullable"] == "NO"
            assert "now()" in column["column_default"]

            index_definition = (
                await connection.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE schemaname = :schema "
                        "AND indexname = 'ix_job_records_queued'"
                    ),
                    {"schema": schema},
                )
            ).scalar_one()
            assert "available_at" in index_definition
    finally:
        await engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin_engine.dispose()


async def _create_schema(engine: AsyncEngine, schema: str) -> None:
    async with engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))


def _apply_retry_migration(connection: Connection) -> None:
    revision_path = (
        Path(__file__).parents[2]
        / "migrations"
        / "versions"
        / "20261206_08_job_retries.py"
    )
    spec = importlib.util.spec_from_file_location(
        "revision_20261206_08_job_retries", revision_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    context = MigrationContext.configure(connection)
    with Operations.context(context):
        module.upgrade()
