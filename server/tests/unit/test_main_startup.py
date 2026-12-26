from __future__ import annotations

import asyncio
import threading
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

import app.infrastructure.messaging.outbox_dispatcher as outbox_module
import app.main as main_module
from tests.support.runtime_fakes import ApplicationRuntimeHarness
from tests.support.settings import build_runtime_settings

app = main_module.app


def _durable_settings():
    return build_runtime_settings()


class _FakeDispatchPublisher:
    def __init__(self) -> None:
        self.started = False
        self.closed = False

    async def start(self) -> None:
        self.started = True

    async def close(self) -> None:
        self.closed = True


class _FakeDispatcher:
    def __init__(self, dispatched: asyncio.Event) -> None:
        self._dispatched = dispatched
        self.calls = 0

    async def dispatch_once(self) -> int:
        self.calls += 1
        self._dispatched.set()
        return 0


@pytest.mark.asyncio
async def test_durable_dispatch_starts_publisher_and_runs_dispatcher(
    monkeypatch,
) -> None:
    dispatched = asyncio.Event()
    publisher = _FakeDispatchPublisher()
    dispatcher = _FakeDispatcher(dispatched)
    monkeypatch.setattr(main_module, "RabbitMQPublisher", lambda **_: publisher)
    monkeypatch.setattr(main_module, "OutboxDispatcher", lambda **_: dispatcher)

    handle = await main_module.start_outbox_dispatch(
        session_factory=cast(Any, object()),
        settings=_durable_settings(),
        redis=cast(Any, object()),
    )

    assert handle is not None
    await asyncio.wait_for(dispatched.wait(), timeout=1)
    assert publisher.started is True
    await handle.stop()
    assert publisher.closed is True


def test_lifespan_retries_outbox_dispatch_after_startup_failure(monkeypatch) -> None:
    runtime = ApplicationRuntimeHarness(settings=_durable_settings())
    runtime.patch_main(monkeypatch, main_module)
    calls = 0
    ready = threading.Event()

    class _RetryHandle:
        async def stop(self) -> None:
            return None

    handle = _RetryHandle()

    async def flaky_start(**_kwargs: Any):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("broker unavailable")
        ready.set()
        return handle

    monkeypatch.setattr(main_module, "start_outbox_dispatch", flaky_start)
    monkeypatch.setattr(
        main_module, "OUTBOX_DISPATCH_RETRY_SECONDS", 0.01, raising=False
    )
    configured_app = main_module.create_app(_durable_settings())

    with TestClient(configured_app):
        assert configured_app.state.outbox_dispatch is None
        assert ready.wait(1)
        for _ in range(100):
            if configured_app.state.outbox_dispatch is handle:
                break
            threading.Event().wait(0.01)
        assert configured_app.state.outbox_dispatch is handle

    assert calls >= 2


@pytest.mark.asyncio
async def test_ingestion_starts_outbox_dispatch(monkeypatch) -> None:
    dispatched = asyncio.Event()
    publisher = _FakeDispatchPublisher()
    dispatcher = _FakeDispatcher(dispatched)
    monkeypatch.setattr(main_module, "RabbitMQPublisher", lambda **_: publisher)
    monkeypatch.setattr(main_module, "OutboxDispatcher", lambda **_: dispatcher)

    handle = await main_module.start_outbox_dispatch(
        session_factory=cast(Any, object()),
        settings=build_runtime_settings(),
        redis=cast(Any, object()),
    )

    assert handle is not None
    await asyncio.wait_for(dispatched.wait(), timeout=1)
    assert publisher.started is True
    await handle.stop()
    assert publisher.closed is True


@pytest.mark.asyncio
async def test_outbox_wakes_coalesce_without_extra_reconciliation(monkeypatch) -> None:
    reconciliations = 0

    async def reconcile_jobs(*args: Any, **kwargs: Any) -> None:
        nonlocal reconciliations
        reconciliations += 1

    monkeypatch.setattr(outbox_module, "reconcile_jobs", reconcile_jobs)
    dispatched = asyncio.Event()
    dispatcher = _FakeDispatcher(dispatched)
    dispatch = outbox_module.OutboxDispatch(
        dispatcher=cast(Any, dispatcher),
        publisher=cast(Any, _FakeDispatchPublisher()),
        session_factory=cast(Any, object()),
        redis=cast(Any, object()),
        poll_seconds=60,
    )
    await dispatch.start()
    try:
        await asyncio.wait_for(dispatched.wait(), timeout=1)
        dispatched.clear()
        for _ in range(100):
            dispatch.wake()
        await asyncio.wait_for(dispatched.wait(), timeout=1)
        assert dispatcher.calls == 2
        assert reconciliations == 1
    finally:
        await dispatch.stop()


@pytest.mark.asyncio
async def test_outbox_keeps_polling_without_local_commits(monkeypatch) -> None:
    polls = asyncio.Queue()

    async def reconcile_jobs(*args: Any, **kwargs: Any) -> None:
        polls.put_nowait(None)

    monkeypatch.setattr(outbox_module, "reconcile_jobs", reconcile_jobs)
    dispatcher = _FakeDispatcher(asyncio.Event())
    dispatch = outbox_module.OutboxDispatch(
        dispatcher=cast(Any, dispatcher),
        publisher=cast(Any, _FakeDispatchPublisher()),
        session_factory=cast(Any, object()),
        redis=cast(Any, object()),
        poll_seconds=0.01,
    )
    await dispatch.start()
    try:
        await asyncio.wait_for(polls.get(), timeout=1)
        await asyncio.wait_for(polls.get(), timeout=1)
        assert dispatcher.calls >= 2
    finally:
        await dispatch.stop()


class _FlakyDispatcher:
    def __init__(self) -> None:
        self.calls = 0
        self.failed = asyncio.Event()
        self.release = asyncio.Event()
        self.succeeded = asyncio.Event()

    async def dispatch_once(self) -> int:
        self.calls += 1
        if self.calls == 1:
            self.failed.set()
            raise ConnectionError("broker unavailable")
        if self.calls == 2:
            await self.release.wait()
        self.succeeded.set()
        return 0


@pytest.mark.asyncio
async def test_outbox_dispatch_reports_unavailable_after_a_broker_failure(
    monkeypatch,
) -> None:
    async def reconcile_jobs(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(outbox_module, "reconcile_jobs", reconcile_jobs)
    dispatcher = _FlakyDispatcher()
    dispatch = outbox_module.OutboxDispatch(
        dispatcher=cast(Any, dispatcher),
        publisher=cast(Any, _FakeDispatchPublisher()),
        session_factory=cast(Any, object()),
        redis=cast(Any, object()),
        poll_seconds=0.01,
    )

    await dispatch.start()
    try:
        await asyncio.wait_for(dispatcher.failed.wait(), timeout=1)
        assert dispatch.available is False
        dispatcher.release.set()
        await asyncio.wait_for(dispatcher.succeeded.wait(), timeout=1)
        assert dispatch.available is True
    finally:
        await dispatch.stop()


class _FailingDispatchPublisher:
    def __init__(self) -> None:
        self.closed = False

    async def start(self) -> None:
        raise ConnectionError("broker unavailable")

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_outbox_dispatch_startup_failure_is_propagated(monkeypatch) -> None:
    publisher = _FailingDispatchPublisher()
    monkeypatch.setattr(main_module, "RabbitMQPublisher", lambda **_: publisher)
    monkeypatch.setattr(
        main_module, "OutboxDispatcher", lambda **_: _FakeDispatcher(asyncio.Event())
    )

    with pytest.raises(ConnectionError):
        await main_module.start_outbox_dispatch(
            session_factory=cast(Any, object()),
            settings=_durable_settings(),
            redis=cast(Any, object()),
        )

    assert publisher.closed is True


@pytest.mark.asyncio
async def test_outbox_dispatch_startup_cancellation_closes_publisher(
    monkeypatch,
) -> None:
    class _CancellablePublisher:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.closed = False

        async def start(self) -> None:
            self.started.set()
            await asyncio.Event().wait()

        async def close(self) -> None:
            self.closed = True

    publisher = _CancellablePublisher()
    monkeypatch.setattr(main_module, "RabbitMQPublisher", lambda **_: publisher)
    monkeypatch.setattr(
        main_module, "OutboxDispatcher", lambda **_: _FakeDispatcher(asyncio.Event())
    )

    startup = asyncio.create_task(
        main_module.start_outbox_dispatch(
            session_factory=cast(Any, object()),
            settings=_durable_settings(),
            redis=cast(Any, object()),
        )
    )
    await publisher.started.wait()
    startup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await startup

    assert publisher.closed is True


def test_shutdown_flushes_telemetry_after_runtime_close_failure(monkeypatch) -> None:
    runtime = ApplicationRuntimeHarness()
    runtime.patch_main(monkeypatch, main_module)
    app.state.telemetry = runtime.telemetry

    async def fail_close(_runtime):
        raise RuntimeError("runtime close failed")

    monkeypatch.setattr(main_module, "close_runtime", fail_close)
    with pytest.raises(RuntimeError, match="runtime close failed"), TestClient(app):
        pass

    assert runtime.lifecycle == ["telemetry_shutdown"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "primary", [RuntimeError("startup failed"), asyncio.CancelledError("cancelled")]
)
async def test_startup_keeps_primary_error_when_cleanup_fails(
    monkeypatch, primary
) -> None:
    runtime = ApplicationRuntimeHarness()
    runtime.patch_main(monkeypatch, main_module)
    app.state.telemetry = runtime.telemetry

    async def fail_startup(_self):
        raise primary

    from tests.support.runtime_fakes import FakeQdrantStore

    monkeypatch.setattr(FakeQdrantStore, "ensure_collection", fail_startup)
    with pytest.raises(type(primary)) as caught:
        async with main_module.lifespan(app):
            pass
    assert caught.value is primary
    assert "telemetry_shutdown" in runtime.lifecycle


def test_shutdown_keeps_first_failure_and_reports_later_failure(monkeypatch) -> None:
    runtime = ApplicationRuntimeHarness()
    runtime.patch_main(monkeypatch, main_module)
    app.state.telemetry = runtime.telemetry
    first = RuntimeError("runtime failed")

    async def fail_runtime(_runtime):
        raise first

    telemetry_shutdown: list[str] = []

    def fail_telemetry() -> None:
        telemetry_shutdown.append("called")
        raise RuntimeError("telemetry failed")

    class _DispatchHandle:
        async def stop(self) -> None:
            return None

    async def start_dispatch(**_kwargs: Any):
        return _DispatchHandle()

    monkeypatch.setattr(main_module, "close_runtime", fail_runtime)
    monkeypatch.setattr(runtime.telemetry, "shutdown", fail_telemetry)
    monkeypatch.setattr(main_module, "start_outbox_dispatch", start_dispatch)
    with pytest.raises(RuntimeError) as caught, TestClient(app):
        pass
    assert caught.value is first
    assert "telemetry failed" in "\n".join(first.__notes__)
    assert telemetry_shutdown == ["called"]


def test_startup_initializes_runtime_seeds_and_cleans_up(monkeypatch) -> None:
    runtime = ApplicationRuntimeHarness(
        settings=build_runtime_settings(seed_demo_data=True),
        qdrant_degradation=True,
    )
    runtime.patch_main(monkeypatch, main_module)
    seed_calls: list[dict[str, object]] = []
    log_records: list[tuple[str, dict[str, Any]]] = []

    async def fake_seed_demo_data(**kwargs: object) -> int:
        seed_calls.append(kwargs)
        return 1

    monkeypatch.setattr(main_module, "seed_demo_data", fake_seed_demo_data)
    monkeypatch.setattr(
        main_module.logger,
        "info",
        lambda message, **kwargs: log_records.append((message, kwargs)),
    )
    app.state.telemetry = runtime.telemetry

    with TestClient(app):
        assert app.state.session_factory is runtime.session_factory
        assert app.state.qdrant_store is runtime.qdrant_store
        assert app.state.embedding_client is runtime.embedding_client
        assert app.state.llm_client is runtime.llm_client
        assert app.state.rerank_client is runtime.rerank_client
        assert app.state.redis is runtime.redis
        assert app.state.model_catalog == ["model-test"]

    assert runtime.created_db_settings is runtime.settings.db
    assert runtime.session_engine is runtime.engine
    assert runtime.telemetry.instrumented_engine is runtime.engine
    assert runtime.migration_settings is runtime.settings.db
    assert runtime.engine_begin_calls == 0
    assert runtime.schema_callback is None
    assert runtime.qdrant_store is not None
    assert runtime.qdrant_store.settings is runtime.settings.qdrant
    assert runtime.qdrant_store.collection_ensured is True
    assert runtime.embedding_client is not None
    assert runtime.embedding_client.settings is runtime.settings.embeddings
    assert runtime.llm_client is not None
    assert runtime.llm_client.settings is runtime.settings.llm
    assert runtime.llm_client.list_models_calls == 1
    assert runtime.llm_client.catalog == ["model-test"]
    assert runtime.rerank_client is not None
    assert runtime.rerank_client.settings is runtime.settings.reranker
    assert runtime.embedding_client.scheduler is runtime.llm_client.scheduler
    assert runtime.embedding_client.scheduler is runtime.rerank_client.scheduler
    assert runtime.redis_url == runtime.settings.redis.url
    assert seed_calls == [
        {
            "session_factory": runtime.session_factory,
            "qdrant_store": runtime.qdrant_store,
            "embedding_client": runtime.embedding_client,
        }
    ]
    assert runtime.lifecycle == [
        "rerank_closed",
        "llm_closed",
        "embedding_closed",
        "redis_closed",
        "qdrant_closed",
        "engine_disposed",
        "telemetry_shutdown",
    ]

    startup_records = [record for record in log_records if record[0] == "app_startup"]
    assert len(startup_records) == 1
    startup_event = startup_records[0][1]["extra"]["wide_event"]
    assert startup_event["seeded_documents"] == 1
    assert startup_event["degradations"] == [
        {"stage": "qdrant_payload_index", "field": "source_id"}
    ]
    assert "seed_demo_data_starting" not in [message for message, _ in log_records]


def test_startup_skips_demo_seeding_when_disabled(monkeypatch) -> None:
    runtime = ApplicationRuntimeHarness(
        settings=build_runtime_settings(seed_demo_data=False)
    )
    runtime.patch_main(monkeypatch, main_module)

    async def fail_if_called(**kwargs: object) -> int:
        raise AssertionError("seed_demo_data should not be called")

    monkeypatch.setattr(main_module, "seed_demo_data", fail_if_called)
    app.state.telemetry = None

    with TestClient(app):
        assert app.state.session_factory is runtime.session_factory
        assert app.state.embedding_client is runtime.embedding_client
        assert app.state.llm_client is runtime.llm_client
        assert app.state.rerank_client is runtime.rerank_client

    assert runtime.migration_settings is runtime.settings.db
    assert runtime.engine_begin_calls == 0
    assert runtime.schema_callback is None
    assert runtime.qdrant_store is not None
    assert runtime.qdrant_store.collection_ensured is True
    assert runtime.llm_client is not None
    assert runtime.llm_client.catalog == ["model-test"]
    assert runtime.lifecycle == [
        "rerank_closed",
        "llm_closed",
        "embedding_closed",
        "redis_closed",
        "qdrant_closed",
        "engine_disposed",
    ]


def test_startup_records_model_catalog_degradation_and_continues(monkeypatch) -> None:
    runtime = ApplicationRuntimeHarness(
        model_catalog_error=RuntimeError("model service unavailable")
    )
    runtime.patch_main(monkeypatch, main_module)
    log_records: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        main_module.logger,
        "info",
        lambda message, **kwargs: log_records.append((message, kwargs)),
    )
    app.state.telemetry = None

    with TestClient(app):
        assert app.state.model_catalog == []
        assert app.state.llm_client is runtime.llm_client

    assert runtime.llm_client is not None
    assert runtime.llm_client.list_models_calls == 1
    assert runtime.llm_client.catalog == []
    startup_records = [record for record in log_records if record[0] == "app_startup"]
    assert len(startup_records) == 1
    assert startup_records[0][1]["extra"]["wide_event"]["model_catalog"] == {
        "outcome": "degraded",
        "error_type": "RuntimeError",
        "error_message": "model service unavailable",
    }


def test_importing_main_has_no_settings_or_logging_side_effects(monkeypatch) -> None:
    import importlib
    import sys

    import app.core.config as config_module
    import app.core.logging as logging_module

    def fail(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("import-time configuration must not run")

    monkeypatch.setattr(config_module, "get_settings", fail)
    monkeypatch.setattr(logging_module, "configure_logging", fail)
    monkeypatch.delitem(sys.modules, "app.main", raising=False)

    imported_main = importlib.import_module("app.main")
    assert imported_main.app is not None


def _patch_fake_otel_exporters(monkeypatch) -> None:
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from app.core import telemetry as telemetry_module

    class FakeNoopInstrumentor:
        def instrument(self, **_kwargs: object) -> None:
            return None

        def uninstrument(self) -> None:
            return None

    monkeypatch.setattr(telemetry_module, "HttpOTLPSpanExporter", InMemorySpanExporter)
    monkeypatch.setattr(telemetry_module, "HttpOTLPMetricExporter", object)
    monkeypatch.setattr(
        telemetry_module,
        "PeriodicExportingMetricReader",
        lambda _exporter: InMemoryMetricReader(),
    )
    monkeypatch.setattr(
        telemetry_module.trace, "set_tracer_provider", lambda _provider: None
    )
    monkeypatch.setattr(
        telemetry_module.metrics, "set_meter_provider", lambda _provider: None
    )
    monkeypatch.setattr(
        telemetry_module, "HTTPXClientInstrumentor", FakeNoopInstrumentor
    )
    monkeypatch.setattr(telemetry_module, "RedisInstrumentor", FakeNoopInstrumentor)
    monkeypatch.setattr(
        telemetry_module, "SQLAlchemyInstrumentor", FakeNoopInstrumentor
    )


def test_default_app_mounts_otel_middleware_and_resets_between_lifespans(
    monkeypatch,
) -> None:
    from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware

    from app.core import telemetry as telemetry_module

    _patch_fake_otel_exporters(monkeypatch)

    def _has_otel_middleware(stack: object) -> bool:
        current = stack
        while current is not None:
            if isinstance(current, OpenTelemetryMiddleware):
                return True
            current = getattr(current, "app", None)
        return False

    otel_settings = build_runtime_settings(
        otel_enabled=True, otel_protocol="http/protobuf"
    )
    fresh_app = main_module.create_app()
    telemetry_calls = 0
    real_configure_telemetry = telemetry_module.configure_telemetry

    def spy_configure_telemetry(target_app, target_settings):
        nonlocal telemetry_calls
        telemetry_calls += 1
        return real_configure_telemetry(target_app, target_settings)

    monkeypatch.setattr(main_module, "configure_telemetry", spy_configure_telemetry)

    for _ in range(2):
        runtime = ApplicationRuntimeHarness(settings=otel_settings)
        runtime.patch_main(monkeypatch, main_module)
        monkeypatch.setattr(runtime.engine, "sync_engine", object(), raising=False)
        with TestClient(fresh_app):
            assert fresh_app.state.telemetry is not None
            assert fresh_app.state.settings is otel_settings
            assert _has_otel_middleware(fresh_app.middleware_stack)
        assert not hasattr(fresh_app.state, "telemetry")
        assert not hasattr(fresh_app.state, "settings")
        assert not _has_otel_middleware(fresh_app.middleware_stack)

    assert telemetry_calls == 2


def test_configured_create_app_re_instruments_across_repeated_lifespans(
    monkeypatch,
) -> None:
    from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware

    _patch_fake_otel_exporters(monkeypatch)

    def _has_otel_middleware(stack: object) -> bool:
        current = stack
        while current is not None:
            if isinstance(current, OpenTelemetryMiddleware):
                return True
            current = getattr(current, "app", None)
        return False

    otel_settings = build_runtime_settings(
        otel_enabled=True, otel_protocol="http/protobuf"
    )
    configured_app = main_module.create_app(otel_settings)

    for _ in range(2):
        runtime = ApplicationRuntimeHarness(settings=otel_settings)
        runtime.patch_main(monkeypatch, main_module)
        monkeypatch.setattr(main_module, "settings", None)
        monkeypatch.setattr(runtime.engine, "sync_engine", object(), raising=False)
        with TestClient(configured_app):
            assert configured_app.state.telemetry is not None
            assert configured_app.state.settings is otel_settings
            assert _has_otel_middleware(configured_app.middleware_stack)
        assert not hasattr(configured_app.state, "telemetry")
        assert not hasattr(configured_app.state, "settings")
        assert not _has_otel_middleware(configured_app.middleware_stack)


def test_lifespan_clears_app_state_even_when_shutdown_fails(monkeypatch) -> None:
    runtime = ApplicationRuntimeHarness()
    runtime.patch_main(monkeypatch, main_module)
    app.state.telemetry = None

    async def fail_close(_runtime):
        raise RuntimeError("runtime close failed")

    monkeypatch.setattr(main_module, "close_runtime", fail_close)
    with pytest.raises(RuntimeError, match="runtime close failed"), TestClient(app):
        pass

    assert not hasattr(app.state, "telemetry")
    assert not hasattr(app.state, "settings")
    assert not hasattr(app.state, "session_factory")
