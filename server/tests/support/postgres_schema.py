from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, Table, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import DatabaseSettings
from app.infrastructure.db.session import build_database_url
from tests.support.settings import integration_database_settings, is_loopback_host

_SCHEMA_TEST_DATABASE = DatabaseSettings(
    host="127.0.0.1",
    port=15432,
    user="evidentrag_test",
    password="evidentrag_test",
    db="test_ownership",
)


def _test_database_settings(*, purpose: str) -> DatabaseSettings:
    return integration_database_settings(
        purpose=purpose, fallback=_SCHEMA_TEST_DATABASE
    )


@asynccontextmanager
async def postgres_schema_session_factory(
    *, purpose: str, prefix: str, tables: Sequence[Table]
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Create a disposable schema holding only ``tables`` and drop it after."""
    settings = _test_database_settings(purpose=purpose)
    if not is_loopback_host(settings.host):
        pytest.fail(
            "refusing destructive schema setup: TEST_POSTGRES_HOST must be "
            f"loopback, got {settings.host!r}"
        )
    schema = f"{prefix}_{uuid4().hex}"
    admin_engine = create_async_engine(build_database_url(settings))
    async with admin_engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        build_database_url(settings),
        connect_args={"server_settings": {"search_path": schema}},
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            metadata = MetaData()
            for table in tables:
                table.to_metadata(metadata, schema=schema)
            await connection.run_sync(metadata.create_all)
        yield session_factory
    finally:
        await engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin_engine.dispose()
