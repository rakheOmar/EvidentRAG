from __future__ import annotations

import asyncio
import random
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from time import monotonic, time
from typing import Any, TypeVar, cast

import httpx
from redis.asyncio import Redis

from app.core.config import RateLimitSettings
from app.core.provider_workload import current_provider_workload

T = TypeVar("T")

_RESERVE_SCRIPT = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local ttl = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
local config = redis.call('GET', KEYS[2])
local count = redis.call('ZCARD', KEYS[1])
if config and config ~= ARGV[6] then
  if count > 0 then return 0 end
elseif not config then
  if count > 0 then return 0 end
end
if count >= tonumber(ARGV[3]) then return 0 end
if ARGV[4] ~= 'query' then
  local members = redis.call('ZRANGE', KEYS[1], 0, -1)
  local other_count = 0
  for _, member in ipairs(members) do
    if string.sub(member, 1, 2) ~= 'q:' then other_count = other_count + 1 end
  end
  if other_count >= tonumber(ARGV[3]) - tonumber(ARGV[5]) then return 0 end
end
redis.call('ZADD', KEYS[1], now + ttl, ARGV[1])
redis.call('SET', KEYS[2], ARGV[6])
local latest = redis.call('ZREVRANGE', KEYS[1], 0, 0, 'WITHSCORES')
redis.call('PEXPIREAT', KEYS[1], tonumber(latest[2]) + 1)
redis.call('PEXPIREAT', KEYS[2], tonumber(latest[2]) + 1000)
return 1
"""
_RENEW_SCRIPT = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local score = redis.call('ZSCORE', KEYS[1], ARGV[1])
if score == false or tonumber(score) <= now then
  redis.call('ZREM', KEYS[1], ARGV[1])
  return 0
end
if redis.call('GET', KEYS[2]) ~= ARGV[3] then return 0 end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[1])
local latest = redis.call('ZREVRANGE', KEYS[1], 0, 0, 'WITHSCORES')
redis.call('PEXPIREAT', KEYS[1], tonumber(latest[2]) + 1)
redis.call('PEXPIREAT', KEYS[2], tonumber(latest[2]) + 1000)
return 1
"""
_RELEASE_SCRIPT = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
local removed = redis.call('ZREM', KEYS[1], ARGV[1])
if redis.call('ZCARD', KEYS[1]) == 0 then
  redis.call('DEL', KEYS[1], KEYS[2])
else
  local latest = redis.call('ZREVRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  redis.call('PEXPIREAT', KEYS[1], tonumber(latest[2]) + 1)
  redis.call('PEXPIREAT', KEYS[2], tonumber(latest[2]) + 1000)
end
return removed
"""


class AIRequestScheduler:
    """Coordinates local slots and optional renewable Redis reservations.

    Reservations expire if a process disappears. Renewal failures cancel local
    async work where possible, but provider calls or embedding threads that
    ignore cancellation may outlive their reservation and overlap later work;
    this is admission coordination, not a hard in-flight provider bound.
    """

    def __init__(self, redis: Redis | None, settings: RateLimitSettings) -> None:
        self._redis = redis
        self._settings = settings
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        if settings.reservation_ttl_seconds <= 0:
            raise ValueError("AI reservation TTL must be positive")

    async def run(
        self,
        bucket: str,
        operation: Callable[[], Awaitable[T]],
        *,
        retry_window_seconds: float | None = None,
    ) -> T:
        deadline = monotonic() + (
            retry_window_seconds
            if retry_window_seconds is not None
            else self._settings.retry_window_seconds
        )
        attempt = 0

        while True:
            try:
                async with self.slot(bucket):
                    return await operation()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in {408, 429, 500, 502, 503, 504}:
                    raise
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise
                await asyncio.sleep(_retry_delay(exc, attempt, remaining))
                attempt += 1

    async def stream(
        self,
        bucket: str,
        operation: Callable[[], AbstractAsyncContextManager[httpx.Response]],
        *,
        retry_window_seconds: float | None = None,
    ) -> AsyncIterator[str]:
        deadline = monotonic() + (
            retry_window_seconds
            if retry_window_seconds is not None
            else self._settings.retry_window_seconds
        )
        attempt = 0

        while True:
            emitted = False
            try:
                async with self.slot(bucket), operation() as response:
                    response.raise_for_status()
                    async for chunk in response.aiter_text():
                        emitted = True
                        yield chunk
                return
            except httpx.HTTPStatusError as exc:
                if emitted or exc.response.status_code not in {
                    408,
                    429,
                    500,
                    502,
                    503,
                    504,
                }:
                    raise
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise
                await asyncio.sleep(_retry_delay(exc, attempt, remaining))
                attempt += 1

    @asynccontextmanager
    async def slot(self, bucket: str) -> AsyncIterator[None]:
        semaphore = self._semaphores.get(bucket)
        if semaphore is None:
            semaphore = asyncio.Semaphore(_concurrency_for(bucket, self._settings))
            self._semaphores[bucket] = semaphore

        reservation: tuple[str, str] | None = None
        heartbeat: asyncio.Task[None] | None = None
        local_slot_acquired = False
        reservation_enabled = _reservation_limit_for(bucket, self._settings) != 0
        reservation_deadline: float | None = None
        rate_deadline = monotonic() + self._settings.retry_window_seconds
        try:
            while True:
                # Only attempt a reservation while holding a local slot. On
                # contention, immediately give the slot back before retrying.
                if not semaphore.locked():
                    # A zero retry window disables waiting, not an available
                    # permit. Avoid wait_for's scheduling overhead on this path.
                    await semaphore.acquire()
                else:
                    local_wait_deadline = (
                        monotonic() + self._settings.retry_window_seconds
                    )
                    remaining = local_wait_deadline - monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"Timed out waiting for AI admission: {bucket}"
                        )
                    try:
                        await asyncio.wait_for(semaphore.acquire(), timeout=remaining)
                    except TimeoutError as exc:
                        raise TimeoutError(
                            f"Timed out waiting for AI admission: {bucket}"
                        ) from exc
                local_slot_acquired = True
                reservation = await self._acquire_reservation(bucket)
                if reservation is not None or not reservation_enabled:
                    if await self._acquire_distributed(bucket):
                        break
                    # RPM contention can outlast the reservation TTL. Release
                    # both permits before waiting, then re-enter admission.
                    if heartbeat is not None:
                        heartbeat.cancel()
                        try:
                            await heartbeat
                        except asyncio.CancelledError:
                            pass
                        heartbeat = None
                    if reservation is not None:
                        await self._release_reservation(reservation)
                        reservation = None
                    semaphore.release()
                    local_slot_acquired = False
                    remaining = rate_deadline - monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"Timed out waiting for AI rate limit: {bucket}"
                        )
                    await self._wait_for_rate_window(bucket, remaining)
                    continue
                semaphore.release()
                local_slot_acquired = False
                if reservation_deadline is None:
                    reservation_deadline = (
                        monotonic() + self._settings.retry_window_seconds
                    )
                remaining = reservation_deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for AI reservation: {bucket}"
                    )
                await asyncio.sleep(
                    min(self._settings.reservation_ttl_seconds / 4, 1.0, remaining)
                )
            if reservation is not None:
                heartbeat = asyncio.create_task(
                    self._renew_reservation(reservation, asyncio.current_task())
                )
            yield
        finally:
            try:
                if heartbeat is not None:
                    heartbeat.cancel()
                    try:
                        await heartbeat
                    except asyncio.CancelledError:
                        pass
                if reservation is not None:
                    await self._release_reservation(reservation)
            finally:
                if local_slot_acquired:
                    semaphore.release()

    async def _acquire_reservation(self, bucket: str) -> tuple[str, str] | None:
        limit = _reservation_limit_for(bucket, self._settings)
        if limit == 0:
            return None
        if limit < 0:
            raise ValueError("AI reservation limits must be zero or positive")
        if self._redis is None:
            raise RuntimeError("Redis is required when AI reservations are enabled")
        key = f"evidentrag:ai-reservation:{bucket}"
        token = uuid.uuid4().hex
        workload = current_provider_workload()
        member = f"{'q' if workload == 'query' else 'w'}:{token}"
        ttl_ms = max(1, round(self._settings.reservation_ttl_seconds * 1000))
        acquired = await cast(Any, self._redis).eval(
            _RESERVE_SCRIPT,
            2,
            key,
            f"{key}:config",
            member,
            ttl_ms,
            limit,
            workload,
            _query_reservation_limit_for(bucket, self._settings),
            f"{limit}:{_query_reservation_limit_for(bucket, self._settings)}",
        )
        return (key, member) if acquired else None

    async def _renew_reservation(
        self, reservation: tuple[str, str], owner: asyncio.Task[object] | None
    ) -> None:
        key, token = reservation
        interval = self._settings.reservation_ttl_seconds / 3
        try:
            while True:
                await asyncio.sleep(interval)
                renewed = await cast(Any, self._redis).eval(
                    _RENEW_SCRIPT,
                    2,
                    key,
                    f"{key}:config",
                    token,
                    max(1, round(self._settings.reservation_ttl_seconds * 1000)),
                    _reservation_config_for_key(key, self._settings),
                )
                if not renewed:
                    raise RuntimeError("AI reservation expired before renewal")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - any renewal failure must cancel admission
            # Cancellation stops local async work where possible. Blocking provider
            # threads or remote calls may outlive it and overlap a later reservation.
            if owner is not None:
                owner.cancel()

    async def _release_reservation(self, reservation: tuple[str, str]) -> None:
        if self._redis is None:
            return
        key, token = reservation
        await cast(Any, self._redis).eval(
            _RELEASE_SCRIPT, 2, key, f"{key}:config", token
        )

    async def _acquire_distributed(self, bucket: str) -> bool:
        if self._redis is None:
            return True

        limit = _requests_per_minute_for(bucket, self._settings)
        if limit <= 0:
            return True

        key = f"evidentrag:ai-rate:{bucket}:{int(time() // 60)}"
        count = await self._redis.incr(key)
        if count == 1:
            await self._redis.expire(key, 120)
        if count <= limit:
            return True

        await self._redis.decr(key)
        return False

    async def _wait_for_rate_window(self, bucket: str, remaining: float) -> None:
        key = f"evidentrag:ai-rate:{bucket}:{int(time() // 60)}"
        ttl = await cast(Any, self._redis).ttl(key)
        await asyncio.sleep(
            min(remaining, max(0.1, min(float(ttl if ttl > 0 else 1), 5.0)))
        )


def _retry_delay(exc: httpx.HTTPStatusError, attempt: int, remaining: float) -> float:
    retry_after = exc.response.headers.get("Retry-After")
    if retry_after is not None:
        try:
            return min(max(float(retry_after), 0.1), remaining)
        except ValueError:
            pass
    return min(max(0.25, (2**attempt) + random.uniform(0, 0.25)), remaining)


def _concurrency_for(bucket: str, settings: RateLimitSettings) -> int:
    if bucket == "llm:generation":
        return settings.generation_concurrency
    if bucket == "llm:utility":
        return settings.utility_concurrency
    if bucket == "embeddings":
        return settings.embedding_concurrency
    return settings.rerank_concurrency


def _requests_per_minute_for(bucket: str, settings: RateLimitSettings) -> int:
    if bucket == "llm:generation":
        return settings.generation_requests_per_minute
    if bucket == "llm:utility":
        return settings.utility_requests_per_minute
    if bucket == "embeddings":
        return settings.embedding_requests_per_minute
    return settings.rerank_requests_per_minute


def _reservation_limit_for(bucket: str, settings: RateLimitSettings) -> int:
    if bucket == "llm:generation":
        return settings.generation_reservation_limit
    if bucket == "llm:utility":
        return settings.utility_reservation_limit
    if bucket == "embeddings":
        return settings.embedding_reservation_limit
    return settings.rerank_reservation_limit


def _query_reservation_limit_for(bucket: str, settings: RateLimitSettings) -> int:
    if bucket == "llm:generation":
        return settings.generation_query_reserved_limit
    if bucket == "llm:utility":
        return settings.utility_query_reserved_limit
    if bucket == "embeddings":
        return settings.embedding_query_reserved_limit
    return settings.rerank_query_reserved_limit


def _reservation_config_for_key(key: str, settings: RateLimitSettings) -> str:
    bucket = key.removeprefix("evidentrag:ai-reservation:")
    return (
        f"{_reservation_limit_for(bucket, settings)}:"
        f"{_query_reservation_limit_for(bucket, settings)}"
    )
