from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from base64 import b64encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

import httpx
import pytest


def test_embedding_request_exports_http_client_span(tmp_path: Path) -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    hostile_env = tmp_path / ".env"
    hostile_env.write_text("OTEL_SDK_DISABLED=true\nOTEL_TRACES_SAMPLER=always_off\n")
    exports: list[bytes] = []
    embedding_requests: list[tuple[str, bytes]] = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("/v1/traces"):
                exports.append(body)
                response = b""
            elif self.path.endswith("/v1/metrics"):
                response = b""
            else:
                embedding_requests.append((self.path, body))
                response = b'{"embeddings":[{"values":[0.25,0.75]}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
import os
from dotenv import load_dotenv
load_dotenv(os.environ["TEST_HOSTILE_ENV"])
from app.core.config import EmbeddingSettings, get_settings
from app.core.telemetry import configure_telemetry
from app.infrastructure.embeddings.embedding import EmbeddingClient
runtime = configure_telemetry(None, get_settings())
client = EmbeddingClient(EmbeddingSettings(
    api_base=os.environ["TEST_EMBEDDING_URL"], api_key="test-key",
    seed_demo_data=False, model="test-model", dimensions=2,
))
assert client.embed_texts(["hello"]) == [[0.25, 0.75]]
runtime.shutdown()
""",
            ],
            env={
                **{
                    k: v
                    for k, v in os.environ.items()
                    if not k.startswith(("OTEL_", "GOOGLE_GENAI_"))
                },
                "OTEL_ENABLED": "true",
                "TEST_HOSTILE_ENV": str(hostile_env),
                "PYTHON_DOTENV_DISABLED": "1",
                "GOOGLE_GENAI_HTTP_CLIENT": "httpx2",
                "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                "TEST_EMBEDDING_URL": f"http://127.0.0.1:{server.server_port}",
            },
            check=True,
            timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert len(embedding_requests) == 1
    path, body = embedding_requests[0]
    assert "embedContent" in path or "batchEmbedContents" in path
    assert b"hello" in body
    spans = [
        span
        for body in exports
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]
    assert any(
        span.kind == span.SPAN_KIND_CLIENT and span.name == "POST" for span in spans
    )


def test_sql_query_exports_database_span(tmp_path: Path) -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    hostile_env = tmp_path / ".env"
    hostile_env.write_text("OTEL_SDK_DISABLED=true\nOTEL_TRACES_SAMPLER=always_off\n")
    exports: list[bytes] = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("/v1/traces"):
                exports.append(body)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
from types import SimpleNamespace
import os
from dotenv import load_dotenv
load_dotenv(os.environ["TEST_HOSTILE_ENV"])
from sqlalchemy import create_engine, text
from app.core.config import get_settings
from app.core.telemetry import configure_telemetry
runtime = configure_telemetry(None, get_settings())
engine = create_engine("sqlite://")
runtime.instrument_sqlalchemy(SimpleNamespace(sync_engine=engine))
with engine.connect() as connection:
    assert connection.execute(text("SELECT 42")).scalar_one() == 42
engine.dispose()
runtime.shutdown()
""",
            ],
            env={
                **{k: v for k, v in os.environ.items() if not k.startswith("OTEL_")},
                "OTEL_ENABLED": "true",
                "TEST_HOSTILE_ENV": str(hostile_env),
                "PYTHON_DOTENV_DISABLED": "1",
                "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
            },
            check=True,
            timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    spans = [
        span
        for body in exports
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]
    assert any(
        span.kind == span.SPAN_KIND_CLIENT and "SELECT" in span.name for span in spans
    )


@pytest.mark.parametrize("signal_overrides", [False, True])
def test_application_exports_traces_and_metrics_to_otlp_http_receiver(
    signal_overrides: bool,
) -> None:
    requests: list[tuple[str, str | None, bytes]] = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, self.headers.get("Authorization"), body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        **{
            k: v
            for k, v in os.environ.items()
            if not k.startswith("OTEL_EXPORTER_OTLP_")
        },
        "OTEL_ENABLED": "true",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{server.server_port}/api/default",
        "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic%20dXNlcjpwYXNz",
    }
    if signal_overrides:
        env.update(
            OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=f"http://127.0.0.1:{server.server_port}/custom/traces",
            OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=f"http://127.0.0.1:{server.server_port}/custom/metrics",
            OTEL_EXPORTER_OTLP_TRACES_HEADERS="Authorization=Basic%20trace",
            OTEL_EXPORTER_OTLP_METRICS_HEADERS="Authorization=Basic%20metric",
        )
    try:
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
from opentelemetry import metrics, trace
from app.core.config import get_settings
from app.core.telemetry import configure_telemetry
runtime = configure_telemetry(None, get_settings())
with trace.get_tracer("test").start_as_current_span("otlp-test-span"):
    metrics.get_meter("test").create_counter("otlp.test.counter").add(1)
runtime.shutdown()
""",
            ],
            env=env,
            check=True,
            timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
        ExportMetricsServiceRequest,
    )
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    by_path = {path: (auth, body) for path, auth, body in requests}
    trace_path = "/custom/traces" if signal_overrides else "/api/default/v1/traces"
    metric_path = "/custom/metrics" if signal_overrides else "/api/default/v1/metrics"
    assert by_path[trace_path][0] == (
        "Basic trace" if signal_overrides else "Basic dXNlcjpwYXNz"
    )
    assert by_path[metric_path][0] == (
        "Basic metric" if signal_overrides else "Basic dXNlcjpwYXNz"
    )
    traces = ExportTraceServiceRequest.FromString(by_path[trace_path][1])
    metrics = ExportMetricsServiceRequest.FromString(by_path[metric_path][1])
    assert any(
        span.name == "otlp-test-span"
        for resource in traces.resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    )
    assert any(
        metric.name == "otlp.test.counter"
        for resource in metrics.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    )


def test_real_openobserve_ingests_trace_and_metric() -> None:
    endpoint = os.getenv("TEST_OPENOBSERVE_URL")
    email = os.getenv("TEST_OPENOBSERVE_EMAIL")
    password = os.getenv("TEST_OPENOBSERVE_PASSWORD")
    if not endpoint or not email or not password:
        pytest.skip(
            "set TEST_OPENOBSERVE_URL, TEST_OPENOBSERVE_EMAIL and TEST_OPENOBSERVE_PASSWORD"
        )
    token = b64encode(f"{email}:{password}".encode()).decode()
    run_id = uuid4().hex
    env = {
        **{
            k: v
            for k, v in os.environ.items()
            if not k.startswith("OTEL_EXPORTER_OTLP_")
        },
        "OTEL_ENABLED": "true",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"{endpoint}/api/default",
        "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Basic%20{token}",
        "TEST_TELEMETRY_RUN_ID": run_id,
    }
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
from opentelemetry import metrics, trace
from app.core.config import get_settings
from app.core.telemetry import configure_telemetry
runtime = configure_telemetry(None, get_settings())
run_id = os.environ["TEST_TELEMETRY_RUN_ID"]
with trace.get_tracer("test").start_as_current_span("evidentrag-openobserve-" + run_id):
    metrics.get_meter("test").create_counter("evidentrag.openobserve.test").add(1, {"run_id": run_id})
runtime.shutdown()
""",
        ],
        env=env,
        check=True,
        timeout=30,
    )
    now = int(time.time() * 1_000_000)
    with httpx.Client(auth=(email, password), timeout=3) as client:
        for stream_type, stream, field, value in [
            ("traces", "default", "operation_name", f"evidentrag-openobserve-{run_id}"),
            ("metrics", "evidentrag_openobserve_test", "run_id", run_id),
        ]:
            deadline = time.monotonic() + 20
            while True:
                response = client.post(
                    f"{endpoint}/api/default/_search",
                    params={"type": stream_type},
                    json={
                        "query": {
                            "sql": f"""SELECT * FROM "{stream}" WHERE "{field}" = '{value}'""",
                            "start_time": now - 300_000_000,
                            "end_time": now + 60_000_000,
                            "from": 0,
                            "size": 1,
                        }
                    },
                )
                response.raise_for_status()
                if any(hit.get(field) == value for hit in response.json()["hits"]):
                    break
                assert time.monotonic() < deadline, (
                    f"{stream_type} not visible for {run_id}"
                )
                time.sleep(0.5)


def test_openobserve_search_waits_for_run_specific_results() -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    run_ids: list[str] = []
    searches: dict[str, int] = {"traces": 0, "metrics": 0}

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            result: dict[str, object] = {}
            if self.path.endswith("/v1/traces"):
                traces = ExportTraceServiceRequest.FromString(body)
                span = traces.resource_spans[0].scope_spans[0].spans[0]
                run_ids.append(span.name.removeprefix("evidentrag-openobserve-"))
            elif "_search" in self.path:
                stream_type = "traces" if "type=traces" in self.path else "metrics"
                searches[stream_type] += 1
                sql = json.loads(body)["query"]["sql"]
                matches = (
                    bool(run_ids)
                    and " WHERE " in sql.upper()
                    and run_ids[0] in sql
                    and searches[stream_type] > 1
                )
                result = {
                    "hits": [
                        {
                            "run_id": run_ids[0],
                            "operation_name": f"evidentrag-openobserve-{run_ids[0]}",
                        }
                    ]
                    if matches
                    else []
                }
            data = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                f"{__file__}::test_real_openobserve_ingests_trace_and_metric",
                "-q",
            ],
            env={
                **os.environ,
                "TEST_OPENOBSERVE_URL": f"http://127.0.0.1:{server.server_port}",
                "TEST_OPENOBSERVE_EMAIL": "test@example.com",
                "TEST_OPENOBSERVE_PASSWORD": "test",
            },
            check=True,
            timeout=45,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert searches["traces"] >= 2
    assert searches["metrics"] >= 2


def test_http_request_trace_is_parent_of_queued_worker_span() -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    exports: list[bytes] = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("/v1/traces"):
                exports.append(body)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
import asyncio
from types import SimpleNamespace
from fastapi.testclient import TestClient
from app import main as main_module
from app.main import app
from app.worker import run_message_pipeline
from tests.unit.test_thread_routes import _FakeSession, _FakeSessionFactory, _FakeJobQueue

class _FakeAsyncResource:
    async def aclose(self) -> None:
        return None

class _FakeQdrantStore:
    async def ensure_collection(self) -> None:
        return None

    async def close(self) -> None:
        return None

class _FakeLLMClient:
    async def list_models(self) -> list[dict[str, object]]:
        return []

    async def generate(self, messages, model=None) -> str:
        return "Trace thread"

    async def close(self) -> None:
        return None

async def fake_create_runtime(_settings, _telemetry=None):
    return SimpleNamespace(
        engine=SimpleNamespace(dispose=_FakeAsyncResource().aclose),
        session_factory=_FakeSessionFactory(_FakeSession()),
        qdrant_store=_FakeQdrantStore(),
        redis=_FakeAsyncResource(),
        embedding_client=SimpleNamespace(close=lambda: None),
        llm_client=_FakeLLMClient(),
        rerank_client=_FakeLLMClient(),
    )

class _ClosableFakeJobQueue(_FakeJobQueue):
    async def aclose(self) -> None:
        return None

main_module.upgrade_database = lambda _db: None
main_module.create_runtime = fake_create_runtime
main_module.ArqRedis.from_url = staticmethod(lambda _url: _ClosableFakeJobQueue())

with TestClient(app) as client:
    assert app.state.telemetry is not None
    response = client.post("/api/v1/threads", json={"content": "trace this request"})
    assert response.status_code == 201, response.text
    function, message_id, carrier = app.state.job_queue.calls[0]
    assert function == "run_message_pipeline"
    try:
        asyncio.run(run_message_pipeline({}, message_id, carrier))
    except KeyError:
        pass  # Missing external worker dependencies after the consumer span starts.
    else:
        raise AssertionError("expected missing worker dependencies")
assert not hasattr(app.state, "telemetry")
""",
            ],
            env={
                **{
                    k: v
                    for k, v in os.environ.items()
                    if not k.startswith("OTEL_EXPORTER_OTLP_")
                },
                "OTEL_ENABLED": "true",
                "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                "DURABLE_QUERY_DISPATCH": "false",
            },
            check=True,
            timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    spans = [
        span
        for body in exports
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]
    request = next(span for span in spans if span.kind == span.SPAN_KIND_SERVER)
    worker = next(span for span in spans if span.name == "run_message_pipeline")
    assert worker.kind == worker.SPAN_KIND_CONSUMER
    assert worker.trace_id == request.trace_id
    assert worker.parent_span_id == request.span_id


def test_worker_startup_activates_telemetry_in_separate_process() -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    exports: list[bytes] = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("/v1/traces"):
                exports.append(body)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
import asyncio
from pytest import MonkeyPatch
from app import worker
from app.core import bootstrap
from tests.support.runtime_fakes import ApplicationRuntimeHarness

settings, configure, create_engine = worker.settings, worker.configure_telemetry, bootstrap.create_engine
patch = MonkeyPatch()
ApplicationRuntimeHarness().patch_worker(patch, worker)
worker.settings = settings
worker.configure_telemetry = configure
bootstrap.create_engine = create_engine

async def main():
    ctx = {}
    await worker.startup(ctx)
    assert ctx["telemetry"] is not None
    try:
        await worker.run_message_pipeline(
            {}, "test-message",
            {"traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"},
        )
    except KeyError:
        pass
    else:
        raise AssertionError("expected missing worker dependencies")
    await worker.shutdown(ctx)

asyncio.run(main())
""",
            ],
            env={
                **{
                    k: v
                    for k, v in os.environ.items()
                    if not k.startswith("OTEL_EXPORTER_OTLP_")
                },
                "OTEL_ENABLED": "true",
                "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
            },
            check=True,
            timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    spans = [
        span
        for body in exports
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]
    worker_span = next(span for span in spans if span.name == "run_message_pipeline")
    assert worker_span.kind == worker_span.SPAN_KIND_CONSUMER
    assert worker_span.trace_id.hex() == "0123456789abcdef0123456789abcdef"
    assert worker_span.parent_span_id.hex() == "0123456789abcdef"
