import pytest


@pytest.mark.parametrize("workload", ["all", "query", "ingestion"])
def test_worker_workload_is_configurable(monkeypatch, workload: str) -> None:
    from app.worker import _worker_workload

    monkeypatch.setenv("WORKER_WORKLOAD", workload)

    assert _worker_workload() == workload


def test_worker_rejects_unknown_workload(monkeypatch) -> None:
    from app.worker import _worker_workload

    monkeypatch.setenv("WORKER_WORKLOAD", "other")

    with pytest.raises(ValueError, match="Unsupported WORKER_WORKLOAD"):
        _worker_workload()


@pytest.mark.parametrize(
    ("workload", "owns_maintenance"),
    [("all", True), ("query", True), ("ingestion", False)],
)
def test_maintenance_has_a_single_workload_owner(
    monkeypatch, workload: str, owns_maintenance: bool
) -> None:
    from app.worker import _owns_scheduled_maintenance

    monkeypatch.setenv("WORKER_WORKLOAD", workload)

    assert _owns_scheduled_maintenance() is owns_maintenance


@pytest.mark.parametrize(
    ("workload", "expected"),
    [("query", ["queries"]), ("ingestion", ["ingestion"])],
)
def test_consumer_factory_limits_subscriptions_to_worker_role(
    monkeypatch, workload: str, expected: list[str]
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.infrastructure.messaging import rabbitmq_consumer as consumer_module

    registrations: list[str] = []

    class Broker:
        def __init__(self, _url: str, **_kwargs) -> None:
            pass

        def subscriber(self, queue, *, exchange, ack_policy, channel):
            def register(_handler):
                registrations.append(queue.name)

            return register

    async def worker(*_args) -> None:
        pass

    monkeypatch.setattr(consumer_module, "RabbitBroker", Broker)
    handlers = consumer_module.RabbitMQConsumerHandlers(
        context={},
        session_factory=async_sessionmaker(),
        query_worker=worker,
        ingestion_worker=worker,
    )
    consumer_module.create_rabbitmq_consumers(
        consumer_module.RabbitMQConsumerSettings(
            url="amqp://broker",
            exchange="jobs",
            dead_letter_exchange="jobs.dead",
            workload=workload,
        ),
        handlers,
    )

    assert registrations == expected


async def test_ingestion_startup_skips_query_model_catalog(monkeypatch) -> None:
    from types import SimpleNamespace

    import app.worker as worker_module

    monkeypatch.setenv("WORKER_WORKLOAD", "ingestion")
    catalog_calls: list[object] = []
    runtime = SimpleNamespace(
        llm_client=object(),
        qdrant_store=SimpleNamespace(ensure_collection=lambda: _completed()),
    )

    async def create_runtime(_settings, _telemetry):
        return runtime

    async def load_catalog(*args):
        catalog_calls.append(args)

    class Broker:
        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    settings = SimpleNamespace(
        ingestion=SimpleNamespace(storage_path="unused"),
        messaging=SimpleNamespace(
            rabbitmq_url="amqp://broker",
            exchange="jobs",
            dead_letter_exchange="jobs.dead",
        ),
    )
    monkeypatch.setattr(worker_module, "_resolve_settings", lambda _ctx: settings)
    monkeypatch.setattr(worker_module, "configure_logging", lambda _settings: None)
    monkeypatch.setattr(
        worker_module, "startup_configuration_fields", lambda _settings: {}
    )
    monkeypatch.setattr(worker_module, "configure_telemetry", lambda *_args: None)
    monkeypatch.setattr(worker_module, "create_runtime", create_runtime)
    monkeypatch.setattr(worker_module, "load_model_catalog", load_catalog)
    monkeypatch.setattr(
        worker_module,
        "create_rabbitmq_consumers",
        lambda *_args: Broker(),
    )
    monkeypatch.setattr(
        worker_module.RabbitMQConsumerHandlers,
        "from_worker_context",
        classmethod(lambda _cls, _ctx: object()),
    )
    context: dict[str, object] = {}

    await worker_module.startup(context)

    assert catalog_calls == []
    assert "arag_router" not in context


async def _completed() -> None:
    return None


@pytest.mark.parametrize(
    ("workload", "expected"),
    [
        ("query", {"queries": 4}),
        ("ingestion", {"ingestion": 2}),
        ("all", {"queries": 4, "ingestion": 2}),
    ],
)
def test_consumer_factory_applies_prefetch_per_subscriber(
    monkeypatch, workload: str, expected: dict[str, int]
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.infrastructure.messaging import rabbitmq_consumer as consumer_module

    subscriber_channels = {}

    class Broker:
        def __init__(self, _url: str, **_kwargs) -> None:
            pass

        def subscriber(self, queue, *, channel, **_kwargs):
            subscriber_channels[queue.name] = channel
            return lambda _handler: None

    async def worker(*_args) -> None:
        pass

    monkeypatch.setattr(consumer_module, "RabbitBroker", Broker)
    handlers = consumer_module.RabbitMQConsumerHandlers(
        context={},
        session_factory=async_sessionmaker(),
        query_worker=worker,
        ingestion_worker=worker,
    )
    consumer_module.create_rabbitmq_consumers(
        consumer_module.RabbitMQConsumerSettings(
            url="amqp://broker",
            exchange="jobs",
            dead_letter_exchange="jobs.dead",
            workload=workload,
            query_prefetch_count=4,
            ingestion_prefetch_count=2,
        ),
        handlers,
    )

    assert {
        name: channel.prefetch_count for name, channel in subscriber_channels.items()
    } == expected


@pytest.mark.parametrize(
    ("workload", "environment", "expected"),
    [
        ("query", {"QUERY_WORKER_PREFETCH_COUNT": "8"}, 8),
        ("ingestion", {"INGESTION_WORKER_PREFETCH_COUNT": "2"}, 2),
    ],
)
def test_worker_prefetch_uses_role_specific_bounded_configuration(
    monkeypatch, workload: str, environment: dict[str, str], expected: int
) -> None:
    from app.worker import _worker_prefetch_count

    monkeypatch.delenv("QUERY_WORKER_PREFETCH_COUNT", raising=False)
    monkeypatch.delenv("INGESTION_WORKER_PREFETCH_COUNT", raising=False)
    for key, value in environment.items():
        monkeypatch.setenv(key, value)

    assert _worker_prefetch_count(workload) == expected


def test_worker_prefetch_rejects_unknown_workload() -> None:
    from app.worker import _worker_prefetch_count

    with pytest.raises(ValueError, match="Unsupported prefetch workload"):
        _worker_prefetch_count("other")


@pytest.mark.parametrize(
    ("field", "prefetch_count"),
    [
        ("query_prefetch_count", 0),
        ("query_prefetch_count", 257),
        ("ingestion_prefetch_count", 0),
        ("ingestion_prefetch_count", 257),
    ],
)
def test_consumer_settings_reject_unbounded_prefetch(
    field: str, prefetch_count: int
) -> None:
    from app.infrastructure.messaging.rabbitmq_consumer import RabbitMQConsumerSettings

    with pytest.raises(ValueError, match="prefetch_count must be between 1 and 256"):
        if field == "query_prefetch_count":
            RabbitMQConsumerSettings(
                url="amqp://broker",
                exchange="jobs",
                dead_letter_exchange="jobs.dead",
                query_prefetch_count=prefetch_count,
            )
        else:
            RabbitMQConsumerSettings(
                url="amqp://broker",
                exchange="jobs",
                dead_letter_exchange="jobs.dead",
                ingestion_prefetch_count=prefetch_count,
            )


def test_consumer_settings_reject_unknown_workload() -> None:
    from app.infrastructure.messaging.rabbitmq_consumer import RabbitMQConsumerSettings

    with pytest.raises(ValueError, match="Unsupported worker workload"):
        RabbitMQConsumerSettings(
            url="amqp://broker",
            exchange="jobs",
            dead_letter_exchange="jobs.dead",
            workload="other",
        )
