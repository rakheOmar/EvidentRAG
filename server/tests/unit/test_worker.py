from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.core.bootstrap import Runtime
from app.core.logging import enrich_wide_event, get_request_id
from tests.support.runtime_fakes import ApplicationRuntimeHarness


def _runtime_context(**pipeline_dependencies: object) -> dict[str, object]:
    runtime_fields: dict[str, object] = {
        "session_factory": object(),
        "redis": object(),
        "embedding_client": object(),
        "qdrant_store": object(),
        "llm_client": object(),
        "rerank_client": object(),
    }
    extra_ctx: dict[str, object] = {}
    for key, value in pipeline_dependencies.items():
        if key in runtime_fields:
            runtime_fields[key] = value
        else:
            extra_ctx[key] = value
    return {"runtime": SimpleNamespace(**runtime_fields), **extra_ctx}


@pytest.mark.asyncio
async def test_run_message_pipeline_builds_pipeline_from_ctx_and_runs_message(
    monkeypatch,
) -> None:
    from app import worker as worker_module

    captured: dict[str, object] = {}
    message_id = uuid.uuid4()

    class FakeQueryPipeline:
        def __init__(
            self,
            *,
            session_factory,
            redis,
            embedding_client,
            qdrant_store,
            rerank_client,
            llm_client,
            arag_router,
        ) -> None:
            captured["init_kwargs"] = {
                "session_factory": session_factory,
                "redis": redis,
                "embedding_client": embedding_client,
                "qdrant_store": qdrant_store,
                "rerank_client": rerank_client,
                "llm_client": llm_client,
                "arag_router": arag_router,
            }

        async def run(self, actual_message_id) -> None:
            captured["message_id"] = actual_message_id

    monkeypatch.setattr(worker_module, "QueryPipeline", FakeQueryPipeline)

    ctx = _runtime_context(rerank_client=object(), arag_router=object())
    runtime = cast(Any, ctx["runtime"])

    await worker_module.run_message_pipeline(ctx, message_id)

    assert captured["init_kwargs"] == {
        "session_factory": runtime.session_factory,
        "redis": runtime.redis,
        "embedding_client": runtime.embedding_client,
        "qdrant_store": runtime.qdrant_store,
        "rerank_client": runtime.rerank_client,
        "llm_client": runtime.llm_client,
        "arag_router": ctx["arag_router"],
    }
    assert captured["message_id"] == message_id


@pytest.mark.asyncio
async def test_run_message_pipeline_reraises_terminal_error_for_durable_attempt(
    monkeypatch,
) -> None:
    from app import worker as worker_module
    from app.application.query_pipeline.query_pipeline import NonRetryablePipelineError
    from app.infrastructure.db.job_lifecycle import JobLease

    leases: list[object] = []

    class FailingQueryPipeline:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def run(self, _message_id, *, lease=None) -> None:
            leases.append(lease)
            raise NonRetryablePipelineError("terminal")

    monkeypatch.setattr(worker_module, "QueryPipeline", FailingQueryPipeline)
    ctx = _runtime_context()
    lease = JobLease(
        job_id=uuid.uuid4(),
        token=uuid.uuid4(),
        attempt=1,
        lease_until=datetime.now(UTC),
        max_attempts=3,
        lease_seconds=60,
    )

    with pytest.raises(NonRetryablePipelineError):
        await worker_module.run_message_pipeline(ctx, uuid.uuid4(), lease=lease)

    await worker_module.run_message_pipeline(ctx, uuid.uuid4())

    assert leases == [lease, None]


@pytest.mark.asyncio
async def test_run_message_pipeline_preserves_request_context_for_job(
    monkeypatch,
) -> None:
    from app import worker as worker_module

    observed_request_ids: list[str | None] = []
    log_records: list[tuple[str, dict[str, Any]]] = []

    class FakeQueryPipeline:
        def __init__(self, **kwargs: object) -> None:
            pass

        async def run(self, actual_message_id) -> None:
            observed_request_ids.append(get_request_id())
            enrich_wide_event(pipeline={"route": "simple", "retrieval_count": 20})

    monkeypatch.setattr(worker_module, "QueryPipeline", FakeQueryPipeline)
    monkeypatch.setattr(
        worker_module.logger,
        "info",
        lambda message, **kwargs: log_records.append((message, kwargs)),
    )
    ctx = _runtime_context(rerank_client=object(), arag_router=object())

    await worker_module.run_message_pipeline(
        ctx,
        uuid.uuid4(),
        {"x-request-id": "request-123"},
    )

    assert observed_request_ids == ["request-123"]
    assert get_request_id() is None
    records = [record for record in log_records if record[0] == "run_message_pipeline"]
    assert len(records) == 1
    wide_event = records[0][1]["extra"]["wide_event"]
    assert wide_event["request_id"] == "request-123"
    assert wide_event["pipeline"] == {
        "route": "simple",
        "retrieval_count": 20,
    }


@pytest.mark.asyncio
async def test_run_message_pipeline_skips_non_retryable_errors(monkeypatch) -> None:
    from app import worker as worker_module
    from app.application.query_pipeline.query_pipeline import NonRetryablePipelineError

    class FakeQueryPipeline:
        def __init__(self, **kwargs: object) -> None:
            pass

        async def run(self, actual_message_id) -> None:
            raise NonRetryablePipelineError(
                f"Assistant message not found: {actual_message_id}"
            )

    monkeypatch.setattr(worker_module, "QueryPipeline", FakeQueryPipeline)

    ctx = _runtime_context(rerank_client=object(), arag_router=object())

    log_records: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        worker_module.logger,
        "info",
        lambda message, **kwargs: log_records.append((message, kwargs)),
    )

    await worker_module.run_message_pipeline(ctx, uuid.uuid4())

    records = [record for record in log_records if record[0] == "run_message_pipeline"]
    assert records[0][1]["extra"]["wide_event"]["outcome"] == "terminal"


@pytest.mark.asyncio
async def test_run_document_ingestion_marks_retryable_failure_and_reraises(
    monkeypatch,
) -> None:
    from app import worker as worker_module

    class FakeDocumentIngestionPipeline:
        def __init__(self, **kwargs: object) -> None:
            pass

        async def run(self, document_id: str) -> None:
            raise RuntimeError("temporary dependency failure")

    monkeypatch.setattr(
        worker_module, "DocumentIngestionPipeline", FakeDocumentIngestionPipeline
    )
    log_records: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        worker_module.logger,
        "error",
        lambda message, **kwargs: log_records.append((message, kwargs)),
    )

    with pytest.raises(RuntimeError, match="temporary dependency failure"):
        await worker_module.run_document_ingestion(
            _runtime_context(document_storage=object()), uuid.uuid4()
        )

    records = [
        record for record in log_records if record[0] == "run_document_ingestion"
    ]
    assert records[0][1]["extra"]["wide_event"]["outcome"] == "retryable_error"


@pytest.mark.asyncio
async def test_run_document_ingestion_preserves_context_and_emits_one_event(
    monkeypatch,
) -> None:
    from app import worker as worker_module

    observed_request_ids: list[str | None] = []
    log_records: list[tuple[str, dict[str, Any]]] = []

    class FakeDocumentIngestionPipeline:
        def __init__(self, **kwargs: object) -> None:
            pass

        async def run(self, document_id: str) -> None:
            observed_request_ids.append(get_request_id())
            enrich_wide_event(document={"id": document_id, "evidence_count": 42})

    monkeypatch.setattr(
        worker_module, "DocumentIngestionPipeline", FakeDocumentIngestionPipeline
    )
    monkeypatch.setattr(
        worker_module.logger,
        "info",
        lambda message, **kwargs: log_records.append((message, kwargs)),
    )
    ctx = _runtime_context(document_storage=object())
    document_id = uuid.uuid4()

    await worker_module.run_document_ingestion(
        ctx,
        document_id,
        {"x-request-id": "request-456"},
    )

    assert observed_request_ids == ["request-456"]
    assert get_request_id() is None
    records = [
        record for record in log_records if record[0] == "run_document_ingestion"
    ]
    assert len(records) == 1
    wide_event = records[0][1]["extra"]["wide_event"]
    assert wide_event["request_id"] == "request-456"
    assert wide_event["document"] == {
        "id": str(document_id),
        "evidence_count": 42,
    }


@pytest.mark.asyncio
async def test_worker_startup_populates_runtime_dependencies(monkeypatch) -> None:
    from app import worker as worker_module

    runtime = ApplicationRuntimeHarness(qdrant_degradation=True)
    runtime.patch_worker(monkeypatch, worker_module)

    class _Broker:
        started = False
        stopped = False

        async def start(self) -> None:
            self.started = True

        async def stop(self) -> None:
            self.stopped = True

    broker = _Broker()
    monkeypatch.setattr(
        worker_module, "create_rabbitmq_consumers", lambda *_args, **_kwargs: broker
    )
    log_records: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        worker_module.logger,
        "info",
        lambda message, **kwargs: log_records.append((message, kwargs)),
    )

    ctx: dict[str, object] = {}

    await worker_module.startup(ctx)
    assert broker.started is True

    assert runtime.created_db_settings is runtime.settings.db
    assert runtime.session_engine is runtime.engine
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
    assert runtime.redis_url == runtime.settings.redis.url
    assert runtime.arag_router is not None
    assert runtime.arag_router.llm_client is runtime.llm_client
    assert runtime.telemetry_app is None
    assert runtime.telemetry_settings is runtime.settings
    assert runtime.telemetry.instrumented_engine is runtime.engine
    assert runtime.embedding_client.scheduler is runtime.llm_client.scheduler
    assert runtime.embedding_client.scheduler is runtime.rerank_client.scheduler

    document_storage = ctx.pop("document_storage")
    assert document_storage.__class__.__name__ == "LocalDocumentStorage"
    bootstrap_runtime = cast(Runtime, ctx["runtime"])
    assert bootstrap_runtime.redis is runtime.redis
    assert bootstrap_runtime.qdrant_store is runtime.qdrant_store
    assert bootstrap_runtime.engine is runtime.engine
    assert bootstrap_runtime.session_factory is runtime.session_factory
    assert bootstrap_runtime.embedding_client is runtime.embedding_client
    assert bootstrap_runtime.llm_client is runtime.llm_client
    assert bootstrap_runtime.rerank_client is runtime.rerank_client
    assert ctx == {
        "runtime": bootstrap_runtime,
        "settings": runtime.settings,
        "arag_router": runtime.arag_router,
        "telemetry": runtime.telemetry,
        "rabbitmq_broker": broker,
    }
    startup_records = [
        record for record in log_records if record[0] == "worker_startup"
    ]
    assert len(startup_records) == 1
    startup_event = startup_records[0][1]["extra"]["wide_event"]
    assert "model_catalog" not in startup_event
    assert startup_event["degradations"] == [
        {"stage": "qdrant_payload_index", "field": "source_id"}
    ]
    await worker_module.shutdown(ctx)
    assert broker.stopped is True
    assert "embedding_closed" in runtime.lifecycle


class _FakeConsumerBroker:
    def __init__(self, *, start_error: Exception | None = None) -> None:
        self.started = False
        self.stopped = False
        self._start_error = start_error

    async def start(self) -> None:
        self.started = True
        if self._start_error is not None:
            raise self._start_error

    async def stop(self) -> None:
        self.stopped = True


@pytest.mark.asyncio
async def test_worker_reconciles_leases_unconditionally(monkeypatch) -> None:
    from app import worker as worker_module
    from tests.support.settings import build_runtime_settings

    base = build_runtime_settings()
    reconciled: list[object] = []

    async def fake_reconcile_jobs(session_factory: object, *, redis: object) -> None:
        reconciled.append((session_factory, redis))

    monkeypatch.setattr(worker_module, "reconcile_jobs", fake_reconcile_jobs)
    ctx = _runtime_context(settings=base)

    await worker_module.reconcile_job_leases(ctx)

    runtime = cast(Any, ctx["runtime"])
    assert reconciled == [(runtime.session_factory, runtime.redis)]


def test_standalone_schedule_preserves_maintenance_cadence() -> None:
    from datetime import UTC, datetime

    from app.infrastructure.messaging.scheduler import _due_actions
    from tests.support.settings import build_runtime_settings

    base = build_runtime_settings()
    base_ctx = {"settings": base}

    at_hourly_boundary = datetime(2026, 12, 8, 4, 0, tzinfo=UTC)
    assert [name for name, _ in _due_actions(base_ctx, at_hourly_boundary)] == [
        "document_eligibility_reconciliation",
        "job_lease_reconciliation",
    ]
    assert [
        name
        for name, _ in _due_actions(base_ctx, datetime(2026, 12, 8, 3, 0, tzinfo=UTC))
    ] == [
        "document_eligibility_reconciliation",
        "deleted_document_cleanup",
        "job_lease_reconciliation",
    ]


@pytest.mark.asyncio
async def test_worker_startup_starts_and_stops_consumers_in_durable_mode(
    monkeypatch,
) -> None:
    from app import worker as worker_module
    from tests.support.settings import build_runtime_settings

    runtime = ApplicationRuntimeHarness(settings=build_runtime_settings())
    runtime.patch_worker(monkeypatch, worker_module)
    broker = _FakeConsumerBroker()
    monkeypatch.setattr(
        worker_module,
        "create_rabbitmq_consumers",
        lambda _settings, _handlers: broker,
    )

    ctx: dict[str, object] = {}
    await worker_module.startup(ctx)

    assert broker.started is True
    await worker_module.shutdown(ctx)
    assert broker.stopped is True


@pytest.mark.asyncio
async def test_worker_startup_stops_partially_started_consumers(
    monkeypatch,
) -> None:
    from app import worker as worker_module
    from tests.support.settings import build_runtime_settings

    runtime = ApplicationRuntimeHarness(settings=build_runtime_settings())
    runtime.patch_worker(monkeypatch, worker_module)
    broker = _FakeConsumerBroker(start_error=ConnectionError("broker unavailable"))
    monkeypatch.setattr(
        worker_module,
        "create_rabbitmq_consumers",
        lambda _settings, _handlers: broker,
    )

    with pytest.raises(ConnectionError):
        await worker_module.startup({})

    assert broker.started is True
    assert broker.stopped is True


@pytest.mark.asyncio
async def test_worker_startup_cancellation_closes_embedding_client(monkeypatch) -> None:
    from app import worker as worker_module
    from tests.support.runtime_fakes import FakeLLMClient

    runtime = ApplicationRuntimeHarness()
    runtime.patch_worker(monkeypatch, worker_module)

    async def cancelled(_self):
        raise asyncio.CancelledError()

    monkeypatch.setattr(FakeLLMClient, "list_models", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await worker_module.startup({})

    assert "embedding_closed" in runtime.lifecycle
    assert "telemetry_shutdown" in runtime.lifecycle


@pytest.mark.asyncio
async def test_worker_runtime_signal_fallback_triggers_orderly_shutdown(
    monkeypatch,
) -> None:
    import signal

    from app import worker as worker_module

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop,
        "add_signal_handler",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(NotImplementedError()),
    )
    previous_handlers = {
        signal.SIGTERM: object(),
        signal.SIGINT: object(),
    }
    installed_handlers = {}
    signal_calls = []

    def fake_signal(signum, handler):
        signal_calls.append((signum, handler))
        if signum in installed_handlers:
            installed_handlers[signum] = handler
            return previous_handlers[signum]
        installed_handlers[signum] = handler
        return previous_handlers[signum]

    monkeypatch.setattr(worker_module.signal, "signal", fake_signal)

    lifecycle = []
    ready = asyncio.Event()
    stopped = asyncio.Event()

    async def fake_startup(_ctx):
        lifecycle.append("startup")

    async def fake_shutdown(_ctx):
        lifecycle.append("shutdown")

    async def fake_scheduler(_ctx):
        lifecycle.append("scheduler_started")
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            lifecycle.append("scheduler_stopped")
            stopped.set()

    monkeypatch.setattr(worker_module, "startup", fake_startup)
    monkeypatch.setattr(worker_module, "shutdown", fake_shutdown)
    monkeypatch.setattr(
        "app.infrastructure.messaging.scheduler.run_scheduled_maintenance",
        fake_scheduler,
    )

    runtime = asyncio.create_task(worker_module.run_worker_runtime())
    await ready.wait()
    installed_handlers[signal.SIGTERM](signal.SIGTERM, None)
    await asyncio.wait_for(runtime, timeout=1)

    assert lifecycle == [
        "startup",
        "scheduler_started",
        "scheduler_stopped",
        "shutdown",
    ]
    assert stopped.is_set()
    assert [signum for signum, _ in signal_calls] == [
        signal.SIGTERM,
        signal.SIGINT,
        signal.SIGINT,
        signal.SIGTERM,
    ]
    assert signal_calls[-2][1] is previous_handlers[signal.SIGINT]
    assert signal_calls[-1][1] is previous_handlers[signal.SIGTERM]


@pytest.mark.asyncio
async def test_worker_runtime_scheduler_failure_still_shuts_down_and_restores_signals(
    monkeypatch,
) -> None:
    from app import worker as worker_module

    lifecycle = []

    async def fake_startup(_ctx):
        lifecycle.append("startup")

    async def fake_shutdown(_ctx):
        lifecycle.append("shutdown")
        raise RuntimeError("shutdown failure")

    async def failing_scheduler(_ctx):
        lifecycle.append("scheduler")
        raise ValueError("scheduler failure")

    def restore_handlers():
        lifecycle.append("restore_signals")

    monkeypatch.setattr(worker_module, "startup", fake_startup)
    monkeypatch.setattr(worker_module, "shutdown", fake_shutdown)
    monkeypatch.setattr(
        worker_module,
        "_install_shutdown_signal_handlers",
        lambda _loop, _event: restore_handlers,
    )
    monkeypatch.setattr(
        "app.infrastructure.messaging.scheduler.run_scheduled_maintenance",
        failing_scheduler,
    )

    with pytest.raises(ValueError, match="scheduler failure") as raised:
        await worker_module.run_worker_runtime()

    assert lifecycle == ["startup", "scheduler", "shutdown", "restore_signals"]
    assert any("shutdown failure" in note for note in raised.value.__notes__)


@pytest.mark.asyncio
async def test_worker_startup_records_model_catalog_degradation(monkeypatch) -> None:
    from app import worker as worker_module

    runtime = ApplicationRuntimeHarness(
        model_catalog_error=RuntimeError("model service unavailable")
    )
    runtime.patch_worker(monkeypatch, worker_module)
    monkeypatch.setattr(
        worker_module,
        "create_rabbitmq_consumers",
        lambda *_args, **_kwargs: _FakeConsumerBroker(),
    )
    log_records: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        worker_module.logger,
        "info",
        lambda message, **kwargs: log_records.append((message, kwargs)),
    )

    await worker_module.startup({})

    assert runtime.llm_client is not None
    assert runtime.llm_client.list_models_calls == 1
    assert runtime.llm_client.catalog is None
    startup_records = [
        record for record in log_records if record[0] == "worker_startup"
    ]
    assert len(startup_records) == 1
    assert startup_records[0][1]["extra"]["wide_event"]["model_catalog"] == {
        "outcome": "degraded",
        "error_type": "RuntimeError",
        "error_message": "model service unavailable",
    }


@pytest.mark.asyncio
async def test_worker_shutdown_closes_runtime_and_disposes_engine() -> None:
    from app import worker as worker_module

    runtime = ApplicationRuntimeHarness()
    qdrant_store = runtime.create_qdrant_store(runtime.settings.qdrant)
    ctx = {
        "runtime": SimpleNamespace(
            llm_client=runtime.create_llm_client(runtime.settings.llm),
            rerank_client=runtime.create_rerank_client(runtime.settings.reranker),
            embedding_client=SimpleNamespace(
                close=lambda: runtime.lifecycle.append("embedding_closed")
            ),
            redis=runtime.redis,
            qdrant_store=qdrant_store,
            engine=runtime.engine,
        ),
        "telemetry": runtime.telemetry,
    }

    await worker_module.shutdown(ctx)

    assert runtime.redis.closed is True
    assert qdrant_store.closed is True
    assert runtime.engine.disposed is True
    assert runtime.telemetry.shutdown_calls == 1
    assert runtime.lifecycle == [
        "rerank_closed",
        "llm_closed",
        "embedding_closed",
        "redis_closed",
        "qdrant_closed",
        "engine_disposed",
        "telemetry_shutdown",
    ]


@pytest.mark.asyncio
async def test_worker_shutdown_flushes_telemetry_when_runtime_close_fails(
    monkeypatch,
) -> None:
    from app import worker as worker_module

    runtime = ApplicationRuntimeHarness()

    async def fail_close(_runtime):
        raise RuntimeError("runtime close failed")

    monkeypatch.setattr(worker_module, "close_runtime", fail_close)
    with pytest.raises(RuntimeError, match="runtime close failed"):
        await worker_module.shutdown(
            {"runtime": object(), "telemetry": runtime.telemetry}
        )
    assert runtime.telemetry.shutdown_calls == 1


@pytest.mark.asyncio
async def test_worker_startup_cancellation_flushes_telemetry_when_close_fails(
    monkeypatch,
) -> None:
    from app import worker as worker_module
    from tests.support.runtime_fakes import FakeLLMClient

    runtime = ApplicationRuntimeHarness()
    runtime.patch_worker(monkeypatch, worker_module)

    async def cancelled(_self):
        raise asyncio.CancelledError()

    async def fail_close(_runtime):
        raise RuntimeError("runtime close failed")

    monkeypatch.setattr(FakeLLMClient, "list_models", cancelled)
    monkeypatch.setattr(worker_module, "close_runtime", fail_close)
    with pytest.raises(asyncio.CancelledError):
        await worker_module.startup({})
    assert runtime.telemetry.shutdown_calls == 1


@pytest.mark.asyncio
async def test_worker_shutdown_keeps_first_failure_and_reports_telemetry_failure(
    monkeypatch,
):
    from app import worker as worker_module

    first = RuntimeError("runtime failed")

    async def fail_close(_runtime):
        raise first

    def fail_telemetry():
        raise RuntimeError("telemetry failed")

    monkeypatch.setattr(worker_module, "close_runtime", fail_close)
    with pytest.raises(RuntimeError) as caught:
        await worker_module.shutdown(
            {"runtime": object(), "telemetry": SimpleNamespace(shutdown=fail_telemetry)}
        )
    assert caught.value is first
    assert "telemetry failed" in "\n".join(first.__notes__)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "primary", [RuntimeError("startup failed"), asyncio.CancelledError("cancelled")]
)
async def test_worker_startup_preserves_primary_and_both_cleanup_failures(
    monkeypatch, primary
):
    from app import worker as worker_module
    from tests.support.runtime_fakes import FakeQdrantStore

    runtime = ApplicationRuntimeHarness()
    runtime.patch_worker(monkeypatch, worker_module)

    async def fail_startup(_self):
        raise primary

    async def fail_close(_runtime):
        raise RuntimeError("runtime failed")

    def fail_telemetry():
        raise RuntimeError("telemetry failed")

    monkeypatch.setattr(FakeQdrantStore, "ensure_collection", fail_startup)
    monkeypatch.setattr(worker_module, "close_runtime", fail_close)
    monkeypatch.setattr(runtime.telemetry, "shutdown", fail_telemetry)
    with pytest.raises(type(primary)) as caught:
        await worker_module.startup({})
    assert caught.value is primary
    notes = "\n".join(primary.__notes__)
    assert "runtime failed" in notes and "telemetry failed" in notes


@pytest.mark.asyncio
async def test_cleanup_deleted_documents_removes_expired_source_documents(
    monkeypatch,
) -> None:
    from app import worker as worker_module

    source_id = uuid.uuid4()
    document_id = uuid.uuid4()
    source = SimpleNamespace(id=source_id)
    document = SimpleNamespace(
        id=document_id,
        source_id=source_id,
        storage_key="documents/example.pdf",
    )
    deleted_objects: list[object] = []
    qdrant_document_ids: list[str] = []
    storage_keys: list[str] = []
    committed = False
    observability_call: tuple[str, dict[str, object], object] | None = None

    class FakeJobObservability:
        def __init__(
            self,
            job_name: str,
            identity: dict[str, object],
            trace_context: object,
        ) -> None:
            nonlocal observability_call
            observability_call = (job_name, identity, trace_context)
            self.wide_event = {"event": job_name, **identity}

        def __enter__(self) -> dict[str, object]:
            return self.wide_event

        def __exit__(self, exc_type, exc, traceback) -> None:
            return None

    class FakeScalarResult:
        def __init__(self, values: list[object]) -> None:
            self.values = values

        def __iter__(self):
            return iter(self.values)

    class FakeSession:
        scalars_calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def scalars(self, statement):
            self.scalars_calls += 1
            if self.scalars_calls == 1:
                return FakeScalarResult([source])
            return FakeScalarResult([document])

        async def delete(self, item) -> None:
            deleted_objects.append(item)

        async def commit(self) -> None:
            nonlocal committed
            committed = True

    class FakeSessionFactory:
        def __call__(self):
            return FakeSession()

    class FakeQdrantStore:
        async def delete_document_points(self, actual_document_id: str) -> None:
            qdrant_document_ids.append(actual_document_id)

    class FakeStorage:
        def delete(self, storage_key: str) -> None:
            storage_keys.append(storage_key)

        def delete_tree(self, storage_key: str) -> None:
            storage_keys.append(storage_key)

    test_settings = SimpleNamespace(
        ingestion=SimpleNamespace(audit_retention_days=7),
    )
    monkeypatch.setattr(worker_module, "settings", test_settings)
    monkeypatch.setattr(worker_module, "_job_observability", FakeJobObservability)

    await worker_module.cleanup_deleted_documents(
        {
            **_runtime_context(
                session_factory=FakeSessionFactory(),
                qdrant_store=FakeQdrantStore(),
            ),
            "document_storage": FakeStorage(),
        }
    )

    assert qdrant_document_ids == [str(document_id)]
    assert storage_keys == [
        "documents/example.pdf",
        f"assets/{document_id}",
    ]
    assert deleted_objects == [document, source]
    assert committed is True
    assert observability_call == (
        "deleted_document_cleanup",
        {"retention_days": 7},
        None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("drop_batch", [False, True])
async def test_reconcile_document_eligibility_excludes_deleted_sources(
    monkeypatch,
    drop_batch: bool,
) -> None:
    from datetime import UTC, datetime

    from app import worker as worker_module

    live_source = SimpleNamespace(id=uuid.uuid4(), deleted_at=None)
    deleted_source = SimpleNamespace(id=uuid.uuid4(), deleted_at=datetime.now(UTC))
    current_doc = SimpleNamespace(id=uuid.uuid4(), status="ready", is_current=True)
    stale_doc = SimpleNamespace(id=uuid.uuid4(), status="ready", is_current=False)
    deleted_source_doc = SimpleNamespace(
        id=uuid.uuid4(), status="ready", is_current=True
    )
    batches: list[tuple[list[str], bool]] = []
    retries: list[tuple[str, bool]] = []
    event: dict[str, object] = {}

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def execute(self, statement):
            return [
                (current_doc, live_source),
                (stale_doc, live_source),
                (deleted_source_doc, deleted_source),
            ]

    class FakeQdrantStore:
        async def set_documents_eligibility(
            self, document_ids: list[str], eligible: bool
        ) -> None:
            batches.append((document_ids, eligible))
            if drop_batch and not eligible:
                raise ConnectionError

        async def set_document_eligibility(
            self, document_id: str, eligible: bool
        ) -> None:
            retries.append((document_id, eligible))
            if document_id == str(stale_doc.id):
                raise ConnectionError

    class FakeJobObservability:
        def __init__(self, job_name, identity, trace_context) -> None:
            self.wide_event = event

        def __enter__(self):
            return self.wide_event

        def __exit__(self, exc_type, exc, traceback):
            return None

    monkeypatch.setattr(worker_module, "_job_observability", FakeJobObservability)

    await worker_module.reconcile_document_eligibility(
        _runtime_context(
            session_factory=lambda: FakeSession(),
            qdrant_store=FakeQdrantStore(),
        )
    )

    assert batches == [
        ([str(stale_doc.id), str(deleted_source_doc.id)], False),
        ([str(current_doc.id)], True),
    ]
    if drop_batch:
        assert retries == [
            (str(stale_doc.id), False),
            (str(deleted_source_doc.id), False),
        ]
        assert event["reconciled_documents"] == 2
        assert event["failed_documents"] == 1
        assert event["outcome"] == "degraded"
    else:
        assert retries == []
        assert event["reconciled_documents"] == 3
        assert event["failed_documents"] == 0


def test_importing_worker_has_no_settings_or_logging_side_effects(
    monkeypatch,
) -> None:
    import importlib
    import sys

    import app.core.config as config_module
    import app.core.logging as logging_module

    def fail(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("import-time configuration must not run")

    monkeypatch.setattr(config_module, "get_settings", fail)
    monkeypatch.setattr(logging_module, "configure_logging", fail)
    monkeypatch.delitem(sys.modules, "app.worker", raising=False)

    worker_module = importlib.import_module("app.worker")
    assert callable(worker_module.run_message_pipeline)
    assert callable(worker_module.reconcile_job_leases)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_cleanup_batches_across_sources_and_preserves_failures(
    monkeypatch, cancel
):
    from app import worker as worker_module

    sources = [SimpleNamespace(id=uuid.uuid4()) for _ in range(40)]
    documents = [SimpleNamespace(id=uuid.uuid4(), storage_key=None) for _ in sources]
    deleted = []
    active = 0
    peak = 0
    committed = False
    degradations = []

    class Session:
        calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def scalars(self, statement):
            self.calls += 1
            return sources if self.calls == 1 else [documents[self.calls - 2]]

        async def delete(self, item):
            deleted.append(item)

        async def commit(self):
            nonlocal committed
            committed = True

    class Store:
        async def delete_document_points(self, document_id):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0)
                if document_id == str(documents[0].id):
                    if cancel:
                        raise asyncio.CancelledError()
                    raise ConnectionError()
            finally:
                active -= 1

    class Storage:
        def delete_tree(self, key):
            pass

    monkeypatch.setattr(
        worker_module,
        "record_degradation",
        lambda *args, **kwargs: degradations.append(kwargs),
    )
    context = {
        **_runtime_context(session_factory=Session, qdrant_store=Store()),
        "settings": SimpleNamespace(ingestion=SimpleNamespace(audit_retention_days=7)),
        "document_storage": Storage(),
    }
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await worker_module.cleanup_deleted_documents(context)
        assert not committed
        assert not deleted
    else:
        await worker_module.cleanup_deleted_documents(context)
        assert committed
        assert documents[0] not in deleted and sources[0] not in deleted
        assert all(document in deleted for document in documents[1:])
        assert all(source in deleted for source in sources[1:])
        assert len(degradations) == 1
    assert peak == 32
    assert active == 0
