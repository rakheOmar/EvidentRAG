from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from sqlalchemy import text

from app import main as main_module
from app.core.config import Settings, get_settings
from app.infrastructure.db.session import create_engine
from tests.support.settings import integration_database_settings


@pytest.fixture
def rabbitmq_test_url() -> str:
    url = os.environ.get("RABBITMQ_TEST_URL")
    if not url:
        pytest.skip("set RABBITMQ_TEST_URL to run RabbitMQ integration tests")
    return url


def _integration_settings(settings: Settings) -> Settings:
    database = integration_database_settings(
        purpose="integration tests", fallback=settings.db
    )
    return replace(settings, db=database)


def _test_client(*, reset_schema: bool) -> Iterator[TestClient]:
    original_settings = main_module.settings
    resolved_settings = _integration_settings(original_settings or get_settings())
    main_module.settings = resolved_settings
    try:
        if reset_schema:

            async def _reset_schema() -> None:
                engine = create_engine(resolved_settings.db)
                try:
                    async with engine.begin() as conn:
                        await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
                        await conn.execute(text("CREATE SCHEMA public"))
                finally:
                    await engine.dispose()

            asyncio.run(_reset_schema())
        with TestClient(main_module.app) as test_client:
            yield test_client
    except (ConnectionRefusedError, RedisError) as exc:
        pytest.skip(f"integration stack unavailable: {exc}")
    finally:
        main_module.settings = original_settings


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield from _test_client(reset_schema=True)


@pytest.fixture
def service_client() -> Iterator[TestClient]:
    yield from _test_client(reset_schema=False)
