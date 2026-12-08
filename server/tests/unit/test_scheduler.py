from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx
import pytest

from app.application.query_pipeline.query_pipeline import QueryPipeline
from app.core.config import RateLimitSettings
from app.core.provider_workload import (
    current_provider_workload,
    query_provider_workload,
)
from app.infrastructure.ai.scheduler import AIRequestScheduler


def _settings() -> RateLimitSettings:
    return RateLimitSettings(
        retry_window_seconds=1,
        generation_requests_per_minute=20,
        utility_requests_per_minute=20,
        embedding_requests_per_minute=20,
        rerank_requests_per_minute=20,
        generation_concurrency=1,
        utility_concurrency=1,
        embedding_concurrency=1,
        rerank_concurrency=1,
    )


async def test_run_retries_transient_provider_failure(monkeypatch) -> None:
    scheduler = AIRequestScheduler(redis=None, settings=_settings())
    attempts = 0

    async def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.HTTPStatusError(
                "rate limited",
                request=httpx.Request("POST", "https://provider.test"),
                response=httpx.Response(429),
            )
        return "ok"

    async def no_wait(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.infrastructure.ai.scheduler.asyncio.sleep", no_wait)

    assert await scheduler.run("rerank", operation) == "ok"
    assert attempts == 2


async def test_embedding_bucket_uses_distributed_request_limit() -> None:
    class FakeRedis:
        def __init__(self) -> None:
            self.keys: list[str] = []

        async def incr(self, key: str) -> int:
            self.keys.append(key)
            return 1

        async def expire(self, key: str, seconds: int) -> None:
            return None

    redis = FakeRedis()
    settings = replace(
        _settings(),
        embedding_requests_per_minute=1,
        rerank_requests_per_minute=0,
    )
    scheduler = AIRequestScheduler(redis=redis, settings=settings)  # type: ignore[arg-type]

    assert await scheduler.run("embeddings", _return_ok) == "ok"
    assert len(redis.keys) == 1
    assert redis.keys[0].startswith("evidentrag:ai-rate:embeddings:")


async def test_waiting_requests_use_each_new_minutes_quota(monkeypatch) -> None:
    now = 59.0
    counts: dict[str, int] = {}
    expires_at: dict[str, float] = {}

    class FakeRedis:
        async def incr(self, key: str) -> int:
            if key in expires_at and expires_at[key] <= now:
                counts.pop(key, None)
            counts[key] = counts.get(key, 0) + 1
            return counts[key]

        async def expire(self, key: str, seconds: int) -> None:
            expires_at[key] = now + seconds

        async def decr(self, key: str) -> int:
            counts[key] -= 1
            return counts[key]

        async def ttl(self, key: str) -> int:
            return int(expires_at[key] - now)

    async def advance_clock(delay: float) -> None:
        nonlocal now
        now += delay

    async def admission_minute() -> int:
        return int(now // 60)

    monkeypatch.setattr("app.infrastructure.ai.scheduler.time", lambda: now)
    monkeypatch.setattr("app.infrastructure.ai.scheduler.asyncio.sleep", advance_clock)
    settings = replace(_settings(), embedding_requests_per_minute=1)
    scheduler = AIRequestScheduler(redis=FakeRedis(), settings=settings)  # type: ignore[arg-type]

    minutes = [await scheduler.run("embeddings", admission_minute) for _ in range(3)]
    assert minutes == [0, 1, 2]


async def test_embedding_bucket_uses_configured_concurrency() -> None:
    settings = replace(
        _settings(),
        embedding_concurrency=1,
        rerank_concurrency=2,
    )
    scheduler = AIRequestScheduler(redis=None, settings=settings)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()

    async def first_operation() -> str:
        first_started.set()
        await release_first.wait()
        return "first"

    async def second_operation() -> str:
        second_started.set()
        return "second"

    first = asyncio.create_task(scheduler.run("embeddings", first_operation))
    await first_started.wait()
    second = asyncio.create_task(scheduler.run("embeddings", second_operation))
    await asyncio.sleep(0)

    assert second_started.is_set() is False
    release_first.set()
    assert await asyncio.gather(first, second) == ["first", "second"]
    assert second_started.is_set() is True


async def test_reservations_contend_across_scheduler_instances_and_release() -> None:
    class RedisState:
        def __init__(self) -> None:
            self.members: dict[str, set[str]] = {}

        async def eval(self, script: str, _keys: int, key: str, *args: object) -> int:
            members = self.members.setdefault(key, set())
            if "local ttl = tonumber(ARGV[2])" in script:
                _config_key, token, _ttl_ms, limit, *_workload_args = args
                if len(members) >= int(str(limit)):
                    return 0
                members.add(str(token))
                return 1
            if "ZSCORE" in script:
                _config_key, token, _ttl_ms, *_signature = args
                if str(token) not in members:
                    return 0
                return 1
            if "local removed = redis.call('ZREM'" in script:
                token = args[1]
                if str(token) in members:
                    members.remove(str(token))
                    return 1
                return 0
            if str(args[1]) in members:
                members.remove(str(args[1]))
                return 1
            return 0

    redis = RedisState()
    settings = replace(
        _settings(), embedding_requests_per_minute=0, embedding_reservation_limit=1
    )
    first_scheduler = AIRequestScheduler(redis=redis, settings=settings)  # type: ignore[arg-type]
    second_scheduler = AIRequestScheduler(redis=redis, settings=settings)  # type: ignore[arg-type]
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()

    async def first_operation() -> str:
        first_started.set()
        await release_first.wait()
        return "first"

    async def second_operation() -> str:
        second_started.set()
        return "second"

    first = asyncio.create_task(first_scheduler.run("embeddings", first_operation))
    await first_started.wait()
    second = asyncio.create_task(second_scheduler.run("embeddings", second_operation))
    await asyncio.sleep(0)
    assert not second_started.is_set()
    release_first.set()
    assert await asyncio.gather(first, second) == ["first", "second"]
    assert second_started.is_set()
    assert not redis.members["evidentrag:ai-reservation:embeddings"]


async def test_reservation_waiter_does_not_consume_local_provider_slot() -> None:
    first_waiting = asyncio.Event()

    class RedisState:
        attempts = 0

        async def eval(self, script: str, *_args: object) -> int:
            if "local ttl = tonumber(ARGV[2])" in script:
                self.attempts += 1
                if self.attempts == 1:
                    first_waiting.set()
                    return 0
                return 1
            return 1

    settings = replace(
        _settings(), embedding_requests_per_minute=0, embedding_reservation_limit=2
    )
    scheduler = AIRequestScheduler(redis=RedisState(), settings=settings)  # type: ignore[arg-type]
    second_started = asyncio.Event()

    first = asyncio.create_task(scheduler.run("embeddings", _return_ok))
    await first_waiting.wait()

    async def second_operation() -> str:
        second_started.set()
        return "second"

    second = asyncio.create_task(scheduler.run("embeddings", second_operation))
    await asyncio.wait_for(second_started.wait(), timeout=0.1)
    assert await asyncio.gather(first, second) == ["ok", "second"]


async def test_local_wait_does_not_hold_reservation_or_spend_rpm() -> None:
    class RedisState:
        def __init__(self) -> None:
            self.reservation_attempts = 0
            self.rpm_tokens = 0

        async def eval(self, script: str, *_args: object) -> int:
            if "local ttl = tonumber(ARGV[2])" in script:
                self.reservation_attempts += 1
                return 1
            return 1

        async def incr(self, _key: str) -> int:
            self.rpm_tokens += 1
            return self.rpm_tokens

        async def expire(self, _key: str, _seconds: int) -> None:
            return None

    redis = RedisState()
    settings = replace(
        _settings(),
        embedding_concurrency=1,
        embedding_requests_per_minute=10,
        embedding_reservation_limit=2,
        reservation_ttl_seconds=0.03,
    )
    scheduler = AIRequestScheduler(redis=redis, settings=settings)  # type: ignore[arg-type]
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()

    async def hold_first() -> str:
        first_started.set()
        await release_first.wait()
        return "first"

    async def second_operation() -> str:
        second_started.set()
        return "second"

    first = asyncio.create_task(scheduler.run("embeddings", hold_first))
    await first_started.wait()
    second = asyncio.create_task(scheduler.run("embeddings", second_operation))
    await asyncio.sleep(0.06)  # Longer than the lease TTL; the first is renewed.
    assert redis.reservation_attempts == 1
    assert redis.rpm_tokens == 1
    assert not second_started.is_set()

    release_first.set()
    assert await asyncio.gather(first, second) == ["first", "second"]
    assert redis.reservation_attempts == 2
    assert redis.rpm_tokens == 2


async def test_rpm_wait_releases_capacity_for_competing_query() -> None:
    rpm_contention = asyncio.Event()
    query_checked_rpm = asyncio.Event()
    members: set[str] = set()

    class RedisState:
        async def eval(self, script: str, _keys: int, _key: str, *args: object) -> int:
            if "local ttl = tonumber(ARGV[2])" in script:
                member = str(args[1])
                if len(members) >= 1:
                    return 0
                members.add(member)
                return 1
            if "ZSCORE" in script:
                return 1
            if "local removed = redis.call('ZREM'" in script:
                members.discard(str(args[1]))
                return 1
            members.discard(str(args[1]))
            return 1

        async def incr(self, key: str) -> int:
            if current_provider_workload() == "query":
                query_checked_rpm.set()
                return 2
            rpm_contention.set()
            return 2

        async def decr(self, _key: str) -> int:
            return 1

        async def expire(self, _key: str, _seconds: int) -> None:
            return None

        async def ttl(self, _key: str) -> int:
            return 1

    settings = replace(
        _settings(),
        retry_window_seconds=0.25,
        embedding_requests_per_minute=1,
        embedding_reservation_limit=1,
        reservation_ttl_seconds=1,
    )
    scheduler = AIRequestScheduler(redis=RedisState(), settings=settings)  # type: ignore[arg-type]
    first_started = asyncio.Event()
    query_started = asyncio.Event()

    async def other_operation() -> str:
        first_started.set()
        return "other"

    async def query_operation() -> str:
        query_started.set()
        return "query"

    async def other_call() -> str:
        return await scheduler.run("embeddings", other_operation)

    async def query_call() -> str:
        with query_provider_workload():
            return await scheduler.run("embeddings", query_operation)

    other = asyncio.create_task(other_call())
    await rpm_contention.wait()
    query = asyncio.create_task(query_call())
    await asyncio.wait_for(query_checked_rpm.wait(), timeout=0.1)
    assert not first_started.is_set()
    with pytest.raises(TimeoutError, match="Timed out waiting for AI rate limit"):
        await query
    with pytest.raises(TimeoutError, match="Timed out waiting for AI rate limit"):
        await other
    assert not members


async def test_local_semaphore_wait_respects_admission_deadline() -> None:
    settings = replace(_settings(), retry_window_seconds=0.03)
    scheduler = AIRequestScheduler(redis=None, settings=settings)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()

    async def hold_first() -> str:
        first_started.set()
        await release_first.wait()
        return "first"

    async def second_operation() -> str:
        second_started.set()
        return "second"

    first = asyncio.create_task(scheduler.run("embeddings", hold_first))
    await first_started.wait()
    second = asyncio.create_task(scheduler.run("embeddings", second_operation))
    await asyncio.sleep(0.06)
    release_first.set()
    assert await first == "first"
    with pytest.raises(TimeoutError, match="Timed out waiting for AI admission"):
        await second
    assert not second_started.is_set()


async def test_zero_retry_window_allows_immediate_local_admission() -> None:
    settings = replace(_settings(), retry_window_seconds=0)
    scheduler = AIRequestScheduler(redis=None, settings=settings)

    assert await scheduler.run("embeddings", _return_ok) == "ok"


async def test_query_pipeline_marks_provider_calls_as_query(monkeypatch) -> None:
    observed: list[str] = []

    async def run_query(self, _message_id, *, lease=None) -> None:
        observed.append(current_provider_workload())

    monkeypatch.setattr(QueryPipeline, "_run", run_query)
    pipeline = object.__new__(QueryPipeline)

    await pipeline.run("message-id")

    assert observed == ["query"]
    assert current_provider_workload() == "other"


async def test_reservation_acquisition_failure_fails_closed() -> None:
    class BrokenRedis:
        async def eval(self, *_args: object) -> int:
            raise ConnectionError("Redis unavailable")

    settings = replace(
        _settings(), embedding_requests_per_minute=0, embedding_reservation_limit=1
    )
    scheduler = AIRequestScheduler(redis=BrokenRedis(), settings=settings)  # type: ignore[arg-type]
    called = False

    async def operation() -> str:
        nonlocal called
        called = True
        return "unexpected"

    try:
        await scheduler.run("embeddings", operation)
    except ConnectionError:
        pass
    else:
        raise AssertionError("reservation failures must fail closed")
    assert not called


async def test_reservation_renewal_failure_cancels_local_call() -> None:
    class RedisState:
        acquired = False

        async def eval(self, script: str, *_args: object) -> int:
            if "ZREMRANGEBYSCORE" in script:
                self.acquired = True
                return 1
            if "ZSCORE" in script:
                return 0
            return 1

    settings = replace(
        _settings(),
        embedding_requests_per_minute=0,
        embedding_reservation_limit=1,
        reservation_ttl_seconds=0.03,
    )
    scheduler = AIRequestScheduler(redis=RedisState(), settings=settings)  # type: ignore[arg-type]
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def operation() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("cancelled operation unexpectedly resumed")

    task = asyncio.create_task(scheduler.run("embeddings", operation))
    await started.wait()
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("lost reservation must cancel the local operation")
    assert cancelled.is_set()


async def _return_ok() -> str:
    return "ok"


async def test_reservation_wait_is_bounded_by_retry_window() -> None:
    class ContendedRedis:
        async def eval(self, *_args: object) -> int:
            return 0

    settings = replace(
        _settings(),
        retry_window_seconds=0.03,
        embedding_requests_per_minute=0,
        embedding_reservation_limit=1,
        reservation_ttl_seconds=1,
    )
    scheduler = AIRequestScheduler(redis=ContendedRedis(), settings=settings)  # type: ignore[arg-type]

    with pytest.raises(TimeoutError, match="Timed out waiting for AI reservation"):
        await asyncio.wait_for(scheduler.run("embeddings", _return_ok), timeout=0.2)
