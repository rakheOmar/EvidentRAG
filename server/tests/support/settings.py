from __future__ import annotations

import os

import pytest

from app.core.config import (
    AppSettings,
    DatabaseSettings,
    EmbeddingSettings,
    LLMSettings,
    LogSettings,
    OtelSettings,
    QdrantSettings,
    RedisSettings,
    RerankerSettings,
    Settings,
)


def build_runtime_settings(
    *,
    seed_demo_data: bool = False,
    otel_enabled: bool = False,
    otel_protocol: str = "grpc",
) -> Settings:
    return Settings(
        app=AppSettings(
            app_name="EvidentRAG",
            environment="test",
            client_dist_path="../client/dist",
        ),
        log=LogSettings(level="INFO"),
        otel=OtelSettings(
            enabled=otel_enabled,
            service_name="evidentrag-test",
            exporter_otlp_endpoint="http://collector:4317",
            exporter_otlp_headers="authorization=token",
            exporter_otlp_protocol=otel_protocol,
            excluded_urls="/health",
        ),
        embeddings=EmbeddingSettings(
            api_base="http://embedding.test/v1",
            api_key=None,
            seed_demo_data=seed_demo_data,
            model="embed-test",
            dimensions=768,
        ),
        llm=LLMSettings(
            api_base="http://llm.test/v1",
            api_key=None,
            generation_model="llm-generation-test",
            utility_model="llm-utility-test",
        ),
        reranker=RerankerSettings(
            api_base="http://reranker.test/v2",
            api_key=None,
            model="rerank-test",
        ),
        db=DatabaseSettings(
            host="localhost",
            port=5432,
            user="evidentrag",
            password="evidentrag",
            db="evidentrag",
        ),
        qdrant=QdrantSettings(
            url="http://qdrant.test:6333",
            evidence_collection="evidentrag_evidence",
        ),
        redis=RedisSettings(url="redis://localhost:6379/0"),
    )


def is_disposable_database(database_name: str) -> bool:
    normalized = database_name.casefold()
    return normalized.startswith("test_") or normalized.endswith("_test")


def destructive_schema_reset_enabled() -> bool:
    return os.getenv("TEST_ALLOW_DESTRUCTIVE_SCHEMA_RESET", "").casefold() == "true"


def is_loopback_host(host: str) -> bool:
    return host.casefold() in {"127.0.0.1", "localhost", "::1"}


def integration_database_settings(
    *, purpose: str, fallback: DatabaseSettings
) -> DatabaseSettings:
    """Validate the destructive-test opt-in and build the TEST_POSTGRES settings."""
    database_name = os.getenv("TEST_POSTGRES_DB")
    if database_name is None:
        pytest.skip(f"{purpose} require TEST_POSTGRES_DB to name a disposable database")
    if not is_disposable_database(database_name):
        pytest.fail(
            "refusing destructive integration setup: TEST_POSTGRES_DB must "
            "start with 'test_' or end with '_test'"
        )
    if not destructive_schema_reset_enabled():
        pytest.skip(f"{purpose} require TEST_ALLOW_DESTRUCTIVE_SCHEMA_RESET=true")
    return DatabaseSettings(
        host=os.getenv("TEST_POSTGRES_HOST", fallback.host),
        port=int(os.getenv("TEST_POSTGRES_PORT", str(fallback.port))),
        user=os.getenv("TEST_POSTGRES_USER", fallback.user),
        password=os.getenv("TEST_POSTGRES_PASSWORD", fallback.password),
        db=database_name,
    )
