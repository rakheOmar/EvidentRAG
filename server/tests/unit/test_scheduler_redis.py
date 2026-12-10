from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from typing import Any, cast

import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import RateLimitSettings
from app.core.provider_workload import query_provider_workload
from app.infrastructure.ai.scheduler import _RENEW_SCRIPT, AIRequestScheduler


def _settings() -> RateLimitSettings:
    return RateLimitSettings(
        retry_window_seconds=1,
        generation_requests_per_minute=0,
        utility_requests_per_minute=0,
        embedding_requests_per_minute=0,
        rerank_requests_per_minute=0,
        generation_concurrency=1,
        utility_concurrency=1,
        embedding_concurrency=1,
        rerank_concurrency=1,
        embedding_reservation_limit=1,
        reservation_ttl_seconds=0.15,
    )


async def _connect_dev_redis() -> Redis:
    # Match the host-published development endpoint, without invoking the
    # service-test wrapper or touching its shared Redis keys.
    redis = Redis.from_url("redis://127.0.0.1:16379/1", socket_connect_timeout=0.5)
    try:
        await redis.ping()
    except RedisError as exc:
        await redis.aclose()
        pytest.skip(f"development Redis is unavailable: {exc}")
    return redis


def _isolated_proxy(redis: Redis) -> tuple[Any, set[str]]:
    namespace = uuid.uuid4().hex
    keys: set[str] = set()

    class IsolatedRedis:
        async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
            redis_keys = [
                f"evidentrag:test:reservation:{namespace}:{key}"
                for key in args[:numkeys]
            ]
            keys.update(redis_keys)
            return await cast(Any, redis).eval(
                script, numkeys, *redis_keys, *args[numkeys:]
            )

    return IsolatedRedis(), keys


async def test_real_redis_reservations_contention_renewal_expiry_and_failure() -> None:
    redis = await _connect_dev_redis()
    wrapped, keys = _isolated_proxy(redis)
    settings = _settings()
    first = AIRequestScheduler(redis=wrapped, settings=settings)  # type: ignore[arg-type]
    second = AIRequestScheduler(redis=wrapped, settings=settings)  # type: ignore[arg-type]

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()

    async def hold_first() -> str:
        first_started.set()
        await release_first.wait()
        return "first"

    async def start_second() -> str:
        second_started.set()
        return "second"

    try:
        first_task = asyncio.create_task(first.run("embeddings", hold_first))
        await asyncio.wait_for(first_started.wait(), timeout=1)
        second_task = asyncio.create_task(second.run("embeddings", start_second))

        # Keep the first provider call alive beyond its original TTL. Renewal
        # must preserve ownership and block the second scheduler until release.
        await asyncio.sleep(0.35)
        assert not second_started.is_set()
        release_first.set()
        assert await first_task == "first"
        assert await second_task == "second"
        assert second_started.is_set()

        # Simulate a process lost after acquiring (no heartbeat): expired tokens
        # cannot renew, and stale-token release cannot remove the next owner.
        old_reservation = await first._acquire_reservation("embeddings")
        assert old_reservation is not None
        await asyncio.sleep(settings.reservation_ttl_seconds * 1.5)
        isolated_key = next(key for key in keys if not key.endswith(":config"))
        renew_expired = await cast(Any, redis).eval(
            _RENEW_SCRIPT,
            2,
            isolated_key,
            f"{isolated_key}:config",
            old_reservation[1],
            round(settings.reservation_ttl_seconds * 1000),
            "1:0",
        )
        assert renew_expired == 0
        new_reservation = await second._acquire_reservation("embeddings")
        assert new_reservation is not None
        await first._release_reservation(old_reservation)
        assert await redis.zscore(isolated_key, new_reservation[1]) is not None
        await second._release_reservation(new_reservation)

        class FailingRedis:
            async def eval(self, *_args: Any) -> Any:
                raise ConnectionError("Redis unavailable")

        failing = AIRequestScheduler(
            redis=FailingRedis(),  # type: ignore[arg-type]
            settings=settings,
        )
        called = False

        async def must_not_call_provider() -> str:
            nonlocal called
            called = True
            return "unexpected"

        with pytest.raises(ConnectionError, match="Redis unavailable"):
            await failing.run("embeddings", must_not_call_provider)
        assert not called
    finally:
        release_first.set()
        if keys:
            await redis.delete(*keys)
        await redis.aclose()


async def test_real_redis_mixed_ttls_keep_longer_reservation_key_alive() -> None:
    redis = await _connect_dev_redis()
    redis_proxy, keys = _isolated_proxy(redis)
    common = replace(_settings(), embedding_reservation_limit=3)
    long_ttl = AIRequestScheduler(
        redis_proxy,
        replace(common, reservation_ttl_seconds=1.2),  # type: ignore[arg-type]
    )
    another_long_ttl = AIRequestScheduler(
        redis_proxy,
        replace(common, reservation_ttl_seconds=1.2),  # type: ignore[arg-type]
    )
    short_ttl = AIRequestScheduler(
        redis_proxy,
        replace(common, reservation_ttl_seconds=0.1),  # type: ignore[arg-type]
    )
    long_calls_started = [asyncio.Event(), asyncio.Event()]
    release_long_calls = asyncio.Event()
    first_task: asyncio.Task[str] | None = None
    second_task: asyncio.Task[str] | None = None

    async def hold_long_reservation(started: asyncio.Event) -> str:
        started.set()
        await release_long_calls.wait()
        return "long"

    async def acquire_short_reservation() -> str:
        return "short"

    try:
        first_task = asyncio.create_task(
            long_ttl.run(
                "embeddings", lambda: hold_long_reservation(long_calls_started[0])
            )
        )
        second_task = asyncio.create_task(
            another_long_ttl.run(
                "embeddings", lambda: hold_long_reservation(long_calls_started[1])
            )
        )
        await asyncio.wait_for(
            asyncio.gather(*(event.wait() for event in long_calls_started)), timeout=1
        )
        assert await short_ttl.run("embeddings", acquire_short_reservation) == "short"

        isolated_key = next(iter(keys))
        remaining_key_ttl = await redis.pttl(isolated_key)
        assert remaining_key_ttl >= 700, (
            "short-TTL reservation shortened the Redis key below the longer "
            f"members' validity (remaining key TTL: {remaining_key_ttl} ms)"
        )

        release_long_calls.set()
        assert await first_task == "long"
        assert await second_task == "long"
    finally:
        release_long_calls.set()
        pending = [task for task in (first_task, second_task) if task is not None]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if keys:
            await redis.delete(*keys)
        await redis.aclose()


async def test_real_redis_query_reserve_protects_capacity_from_untagged_calls() -> None:
    redis = await _connect_dev_redis()
    redis_proxy, keys = _isolated_proxy(redis)
    settings = replace(
        _settings(),
        embedding_reservation_limit=2,
        embedding_query_reserved_limit=1,
    )
    first_worker = AIRequestScheduler(redis_proxy, settings)  # type: ignore[arg-type]
    second_worker = AIRequestScheduler(redis_proxy, settings)  # type: ignore[arg-type]
    query_worker = AIRequestScheduler(redis_proxy, settings)  # type: ignore[arg-type]
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()
    query_started = asyncio.Event()
    release_query = asyncio.Event()

    async def hold_first() -> str:
        first_started.set()
        await release_first.wait()
        return "first"

    async def start_second() -> str:
        second_started.set()
        return "second"

    async def start_query() -> str:
        query_started.set()
        await release_query.wait()
        return "query"

    async def run_query() -> str:
        with query_provider_workload():
            return await query_worker.run("embeddings", start_query)

    first_task = asyncio.create_task(first_worker.run("embeddings", hold_first))
    second_task: asyncio.Task[str] | None = None
    query_task: asyncio.Task[str] | None = None
    try:
        await asyncio.wait_for(first_started.wait(), timeout=1)
        second_task = asyncio.create_task(second_worker.run("embeddings", start_second))
        await asyncio.sleep(0.05)
        assert not second_started.is_set(), "untagged call consumed query-reserved slot"

        query_task = asyncio.create_task(run_query())
        await asyncio.wait_for(query_started.wait(), timeout=1)
        assert not second_started.is_set()

        release_first.set()
        assert await first_task == "first"
        # A non-query call may use the remaining non-reserved slot while the
        # Query call is still using its reserved slot.
        await asyncio.wait_for(second_started.wait(), timeout=1)
        release_query.set()
        assert await asyncio.wait_for(second_task, timeout=1) == "second"
        assert await query_task == "query"
    finally:
        release_first.set()
        release_query.set()
        pending = [task for task in (first_task, second_task, query_task) if task]
        await asyncio.gather(*pending, return_exceptions=True)
        if keys:
            await redis.delete(*keys)
        await redis.aclose()


async def test_real_redis_rejects_mixed_reservation_config_until_old_slots_release() -> (
    None
):
    redis = await _connect_dev_redis()
    redis_proxy, keys = _isolated_proxy(redis)
    old_settings = replace(
        _settings(), embedding_reservation_limit=2, embedding_query_reserved_limit=1
    )
    new_settings = replace(
        _settings(), embedding_reservation_limit=3, embedding_query_reserved_limit=0
    )
    old_worker = AIRequestScheduler(redis_proxy, old_settings)  # type: ignore[arg-type]
    old_query_worker = AIRequestScheduler(redis_proxy, old_settings)  # type: ignore[arg-type]
    new_worker = AIRequestScheduler(redis_proxy, new_settings)  # type: ignore[arg-type]
    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    changed_config_started = asyncio.Event()
    old_tasks: list[asyncio.Task[str]] = []
    changed_config_task: asyncio.Task[str] | None = None

    async def hold(index: int) -> str:
        started[index].set()
        await release[index].wait()
        return f"old-{index}"

    async def use_new_config() -> str:
        changed_config_started.set()
        return "new"

    async def run_old_query() -> str:
        with query_provider_workload():
            return await old_query_worker.run("embeddings", lambda: hold(1))

    try:
        old_tasks = [
            asyncio.create_task(old_worker.run("embeddings", lambda: hold(0))),
            asyncio.create_task(run_old_query()),
        ]
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started)), 1)

        changed_config_task = asyncio.create_task(
            new_worker.run("embeddings", use_new_config)
        )
        await asyncio.sleep(0.1)
        assert not changed_config_started.is_set(), (
            "replica with a different total/query reserve entered the provider"
        )

        for event in release:
            event.set()
        assert await asyncio.gather(*old_tasks) == ["old-0", "old-1"]
        assert await asyncio.wait_for(changed_config_started.wait(), 1)
        assert await asyncio.wait_for(changed_config_task, 1) == "new"
    finally:
        for event in release:
            event.set()
        pending = [*old_tasks]
        if changed_config_task is not None:
            pending.append(changed_config_task)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if keys:
            await redis.delete(*keys)
        await redis.aclose()
