"""Async Redis cache with in-process single-flight and circuit breaker.

Shared cache keys include environment, tenant, business type and format
version; inputs are canonicalized and hashed so raw text and credentials never
appear in key names. Redis is only an optimization: authorization is always
checked against the caller's primary source per request, origin loads are
coalesced per key and bounded in concurrency, and the circuit breaker stops
connection attempts while the cache is unavailable.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Generic,
    Mapping,
    Protocol,
    TypeVar,
)

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

K = TypeVar("K")
V = TypeVar("V")
T = TypeVar("T")

CACHE_FORMAT_VERSION = "v1"
_MAX_KEY_LENGTH = 512
_MAX_TTL_SECONDS = 86_400


class CacheAccessDenied(PermissionError):
    """Primary authorization rejected access before cache or loader use."""


class CacheFallbackOverloaded(RuntimeError):
    """The bounded origin-load budget could not be acquired in time."""


@dataclass(frozen=True)
class CachePermit:
    """Permission to perform one Redis operation under breaker epoch."""

    epoch: int
    probe: bool = False


class RedisLike(Protocol):
    async def get(self, key: str) -> str | bytes | None: ...

    async def set(self, key: str, value: str, ex: int | None = None) -> Any: ...

    async def ping(self) -> Any: ...

    async def aclose(self) -> Any: ...


def build_cache_key(
    *,
    env: str,
    tenant_id: str,
    kind: str,
    version: str | int,
    scope: Mapping[str, Any],
) -> str:
    """Build a tenant-scoped cache key whose suffix is a canonical hash.

    ``scope`` holds normalized request fields (query, filters, policy/index
    versions, authorization fingerprint). Raw text and credentials must only
    be passed through this normalized mapping; the returned key contains a
    SHA-256 digest, never the raw values.
    """
    segments = {
        "env": env,
        "tenant_id": tenant_id,
        "kind": kind,
        "version": str(version),
    }
    for label, value in segments.items():
        if not isinstance(value, str) or not _is_token(value):
            raise ValueError(f"invalid cache key segment: {label}")
    try:
        canonical = json.dumps(
            scope,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("cache key scope must be canonical JSON") from exc
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return (
        f"cm:{CACHE_FORMAT_VERSION}:{segments['env']}:{segments['tenant_id']}:"
        f"{segments['kind']}:{segments['version']}:{digest}"
    )


def _is_token(value: str) -> bool:
    if not 1 <= len(value) <= 64:
        return False
    return all(ch.isalnum() or ch in "._-" for ch in value)


class CircuitBreaker:
    """Small deterministic circuit breaker for one Redis endpoint.

    States: closed -> open (after failure_threshold failures) -> half_open
    (after recovery_timeout, at most half_open_max_calls concurrent probes)
    -> closed on a successful probe, or open again on a failed probe.
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        recovery_timeout: float = 5.0,
        half_open_max_calls: int = 1,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if recovery_timeout <= 0:
            raise ValueError("recovery_timeout must be > 0")
        if half_open_max_calls < 1:
            raise ValueError("half_open_max_calls must be >= 1")
        self._failure_threshold = failure_threshold
        self._recovery_timeout = recovery_timeout
        self._half_open_max_calls = half_open_max_calls
        self._clock = clock
        self._state = "closed"
        self._failures = 0
        self._opened_until = 0.0
        self._epoch = 0
        self._probe_inflight = 0

    @property
    def state(self) -> str:
        return self._state

    @property
    def failures(self) -> int:
        return self._failures

    def acquire(self) -> CachePermit | None:
        """Return a permit when an operation may touch Redis, else ``None``."""
        if self._state == "closed":
            return CachePermit(self._epoch)
        if self._state == "open":
            if self._clock() < self._opened_until:
                return None
            self._state = "half_open"
            self._epoch += 1
            self._probe_inflight = 0
        if self._probe_inflight >= self._half_open_max_calls:
            return None
        self._probe_inflight += 1
        return CachePermit(self._epoch, probe=True)

    def record_success(self, permit: CachePermit) -> None:
        if permit.epoch != self._epoch:
            return
        if self._state == "closed":
            self._failures = 0
            return
        if self._state == "half_open" and permit.probe:
            self._probe_inflight = max(0, self._probe_inflight - 1)
            self._close()

    def record_failure(self, permit: CachePermit) -> None:
        if permit.epoch != self._epoch:
            return
        if self._state == "closed":
            self._failures += 1
            if self._failures >= self._failure_threshold:
                self._open()
            return
        if self._state == "half_open" and permit.probe:
            self._probe_inflight = max(0, self._probe_inflight - 1)
            self._open()

    def record_cancel(self, permit: CachePermit) -> None:
        """Release a half-open probe slot when the caller is cancelled."""
        if permit.epoch != self._epoch:
            return
        if self._state == "half_open" and permit.probe:
            self._probe_inflight = max(0, self._probe_inflight - 1)

    def _open(self) -> None:
        self._state = "open"
        self._opened_until = self._clock() + self._recovery_timeout
        self._epoch += 1
        self._probe_inflight = 0

    def _close(self) -> None:
        self._state = "closed"
        self._failures = 0
        self._epoch += 1
        self._probe_inflight = 0

    def snapshot(self) -> dict[str, Any]:
        return {
            "state": self._state,
            "failures": self._failures,
            "probe_inflight": self._probe_inflight,
        }


@dataclass
class _Flight(Generic[V]):
    task: asyncio.Task[V]
    waiters: int = 0


class SingleFlight(Generic[K, V]):
    """Coalesce concurrent async loads for one key within the process.

    Waiters are shielded from the shared task: cancelling one waiter does not
    cancel loads still needed by others. When the last waiter leaves, the
    shared task is cancelled and the registry entry is removed immediately so
    no in-flight residue remains.
    """

    def __init__(self) -> None:
        self._flights: dict[K, _Flight[V]] = {}
        self._coalesced = 0
        self._started = 0

    @property
    def inflight(self) -> int:
        return len(self._flights)

    @property
    def waiters(self) -> int:
        """Total callers currently awaiting shared flights (observability)."""
        return sum(flight.waiters for flight in self._flights.values())

    @property
    def coalesced_calls(self) -> int:
        return self._coalesced

    @property
    def started_calls(self) -> int:
        return self._started

    async def execute(
        self,
        key: K,
        loader: Callable[[], Awaitable[V]],
        on_join: Callable[[], None] | None = None,
    ) -> tuple[V, bool]:
        """Run or join the flight for ``key`` and report whether it joined."""
        flight = self._flights.get(key)
        if flight is not None and flight.task.done():
            self._detach(key, flight)
            flight = None
        joined = flight is not None
        if flight is None:
            task = asyncio.create_task(loader())
            flight = _Flight(task=task)
            self._flights[key] = flight
            self._started += 1
            task.add_done_callback(
                lambda finished, key=key, flight=flight: self._on_done(
                    key, flight, finished
                )
            )
        else:
            self._coalesced += 1
            if on_join is not None:
                on_join()
        flight.waiters += 1
        try:
            value = await asyncio.shield(flight.task)
        finally:
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.task.done():
                flight.task.cancel()
                self._detach(key, flight)
            elif flight.task.done():
                self._detach(key, flight)
        return value, joined

    async def run(self, key: K, loader: Callable[[], Awaitable[V]]) -> V:
        value, _ = await self.execute(key, loader)
        return value

    def _on_done(
        self, key: K, flight: _Flight[V], task: asyncio.Task[V]
    ) -> None:
        self._detach(key, flight)
        if not task.cancelled():
            # Retrieve any exception even if every waiter was cancelled, so
            # the event loop never reports an unretrieved task exception.
            task.exception()

    def _detach(self, key: K, flight: _Flight[V]) -> None:
        if self._flights.get(key) is flight:
            del self._flights[key]


@dataclass
class CacheStats:
    hits: int = 0
    misses: int = 0
    coalesced: int = 0
    bypasses: int = 0
    errors: int = 0
    loads: int = 0
    write_errors: int = 0
    rejected: int = 0

    def hit_ratio(self) -> float | None:
        denominator = self.hits + self.misses
        if denominator == 0:
            return None
        return self.hits / denominator

    def snapshot(self) -> dict[str, Any]:
        ratio = self.hit_ratio()
        return {
            "hit": self.hits,
            "miss": self.misses,
            "error": self.errors,
            "bypass": self.bypasses,
            "coalesced": self.coalesced,
            "hit_ratio": ratio,
            "hit_ratio_display": "N/A" if ratio is None else f"{ratio:.4f}",
            "loads": self.loads,
            "write_errors": self.write_errors,
            "rejected": self.rejected,
        }


class AsyncRedisCache:
    """Bounded async Redis cache facade with breaker and origin fallback."""

    def __init__(
        self,
        *,
        client: RedisLike | Any,
        failure_threshold: int = 3,
        recovery_timeout: float = 5.0,
        half_open_max_calls: int = 1,
        fallback_max_concurrency: int = 8,
        fallback_queue_timeout: float = 1.0,
        operation_max_concurrency: int | None = None,
        operation_queue_timeout: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if fallback_max_concurrency < 1:
            raise ValueError("fallback_max_concurrency must be >= 1")
        if fallback_queue_timeout <= 0:
            raise ValueError("fallback_queue_timeout must be > 0")
        if operation_max_concurrency is None:
            operation_max_concurrency = 8
        if operation_max_concurrency < 1:
            raise ValueError("operation_max_concurrency must be >= 1")
        if operation_queue_timeout <= 0:
            raise ValueError("operation_queue_timeout must be > 0")
        self._client = client
        self._breaker = CircuitBreaker(
            failure_threshold=failure_threshold,
            recovery_timeout=recovery_timeout,
            half_open_max_calls=half_open_max_calls,
            clock=clock,
        )
        self._singleflight: SingleFlight[str, Any] = SingleFlight()
        self._operation_semaphore = asyncio.Semaphore(operation_max_concurrency)
        self._operation_max_concurrency = operation_max_concurrency
        self._operation_queue_timeout = operation_queue_timeout
        self._fallback_semaphore = asyncio.Semaphore(fallback_max_concurrency)
        self._fallback_max_concurrency = fallback_max_concurrency
        self._fallback_queue_timeout = fallback_queue_timeout
        self._stats = CacheStats()
        self._closed = False

    @classmethod
    def from_settings(cls, settings: Any) -> "AsyncRedisCache":
        return cls(
            client=create_redis_client(settings),
            failure_threshold=settings.cache_circuit_failure_threshold,
            recovery_timeout=settings.cache_circuit_recovery_timeout_sec,
            half_open_max_calls=settings.cache_circuit_half_open_max_calls,
            fallback_max_concurrency=settings.cache_fallback_max_concurrency,
            fallback_queue_timeout=settings.cache_fallback_queue_timeout_sec,
            operation_max_concurrency=settings.cache_pool_max_connections,
            operation_queue_timeout=settings.cache_operation_queue_timeout_sec,
        )

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    @property
    def singleflight(self) -> SingleFlight[str, Any]:
        return self._singleflight

    @property
    def stats(self) -> CacheStats:
        return self._stats

    @property
    def fallback_max_concurrency(self) -> int:
        return self._fallback_max_concurrency

    @property
    def operation_max_concurrency(self) -> int:
        return self._operation_max_concurrency

    async def get_or_load(
        self,
        key: str,
        loader: Callable[[], Awaitable[T]],
        *,
        ttl_seconds: int,
        authorize: Callable[[], Awaitable[bool]] | None = None,
        validate: Callable[[Any], bool] | None = None,
        allow_write: Callable[[], Awaitable[bool]] | None = None,
    ) -> T:
        """Return a cached value or a coalesced bounded origin load.

        ``authorize`` is invoked for every incoming request before any cache
        read or origin load, so permission checks always use the caller's
        primary source and are never satisfied by Redis alone. Stats count the
        lookup outcome per request (HIT/MISS/ERROR/BYPASS) and also count
        requests that joined an in-flight origin load (COALESCED). HIT ratio is
        HIT/(HIT+MISS), or N/A when that denominator is zero.

        ``allow_write`` is awaited after the origin load and before any Redis
        write; returning False skips the backfill (for example when the initial
        version snapshot changed while loading).
        """
        if not isinstance(key, str) or not 1 <= len(key) <= _MAX_KEY_LENGTH:
            raise ValueError("cache key must be a non-empty string up to 512 chars")
        if (
            not isinstance(ttl_seconds, int)
            or isinstance(ttl_seconds, bool)
            or not 1 <= ttl_seconds <= _MAX_TTL_SECONDS
        ):
            raise ValueError("ttl_seconds must be an integer in [1, 86400]")
        if authorize is not None:
            allowed = await authorize()
            if not allowed:
                raise CacheAccessDenied("cache access denied by primary authorization")

        read_status, cached = await self._read(key)
        if read_status == "hit":
            if validate is not None:
                try:
                    valid = bool(validate(cached))
                except Exception:  # noqa: BLE001 - invalid cache entry is a miss
                    valid = False
                if valid:
                    self._stats.hits += 1
                    return cached
                read_status = "miss"
            else:
                self._stats.hits += 1
                return cached
        if read_status == "miss":
            self._stats.misses += 1
        elif read_status == "error":
            self._stats.errors += 1
        else:
            self._stats.bypasses += 1

        async def load_and_store() -> Any:
            self._stats.loads += 1
            async with self._fallback_slot():
                value = await loader()
            allowed = True
            if allow_write is not None:
                try:
                    allowed = bool(await allow_write())
                except Exception:  # noqa: BLE001 - recheck failure skips backfill
                    allowed = False
            if allowed:
                await self._write(key, value, ttl_seconds)
            return value

        value, _ = await self._singleflight.execute(
            key, load_and_store, on_join=self._record_coalesced
        )
        return value

    async def ping(self) -> bool:
        """Probe Redis through the breaker without raising on failure."""
        async with self._operation_slot() as acquired:
            if not acquired:
                return False
            permit = self._breaker.acquire()
            if permit is None:
                return False
            try:
                result = await self._client.ping()
            except asyncio.CancelledError:
                self._breaker.record_cancel(permit)
                raise
            except Exception:  # noqa: BLE001 - cache failures never propagate
                self._breaker.record_failure(permit)
                return False
            self._breaker.record_success(permit)
            return bool(result)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        close = getattr(self._client, "aclose", None)
        if close is None:
            close = getattr(self._client, "close", None)
        if close is None:
            return
        result = close()
        if inspect.isawaitable(result):
            await result

    async def _read(self, key: str) -> tuple[str, Any]:
        async with self._operation_slot() as acquired:
            if not acquired:
                return "bypass", None
            permit = self._breaker.acquire()
            if permit is None:
                return "bypass", None
            try:
                raw = await self._client.get(key)
            except asyncio.CancelledError:
                self._breaker.record_cancel(permit)
                raise
            except Exception:  # noqa: BLE001 - fall back to origin on any cache error
                self._breaker.record_failure(permit)
                return "error", None
            self._breaker.record_success(permit)
        if raw is None:
            return "miss", None
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            return "hit", json.loads(raw)
        except (TypeError, ValueError):
            # Corrupt entry is treated as a miss; origin verifies truth.
            return "miss", None

    async def _write(self, key: str, value: Any, ttl_seconds: int) -> None:
        if value is None:
            return
        try:
            payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            self._stats.write_errors += 1
            return
        async with self._operation_slot() as acquired:
            if not acquired:
                return
            permit = self._breaker.acquire()
            if permit is None:
                return
            try:
                await self._client.set(key, payload, ex=ttl_seconds)
            except asyncio.CancelledError:
                self._breaker.record_cancel(permit)
                raise
            except Exception:  # noqa: BLE001 - a failed cache write never fails the load
                self._breaker.record_failure(permit)
                self._stats.write_errors += 1
                return
            self._breaker.record_success(permit)

    def _record_coalesced(self) -> None:
        self._stats.coalesced += 1

    @asynccontextmanager
    async def _operation_slot(self) -> AsyncIterator[bool]:
        """Bound concurrent Redis operations to the connection pool budget.

        Callers that cannot acquire an operation slot within the bounded wait
        skip the cache (bypass) instead of queuing without limit or tripping
        the breaker for local contention.
        """
        try:
            await asyncio.wait_for(
                self._operation_semaphore.acquire(),
                timeout=self._operation_queue_timeout,
            )
        except asyncio.TimeoutError:
            yield False
            return
        try:
            yield True
        finally:
            self._operation_semaphore.release()

    @asynccontextmanager
    async def _fallback_slot(self) -> AsyncIterator[None]:
        try:
            await asyncio.wait_for(
                self._fallback_semaphore.acquire(),
                timeout=self._fallback_queue_timeout,
            )
        except asyncio.TimeoutError as exc:
            self._stats.rejected += 1
            raise CacheFallbackOverloaded(
                "origin load concurrency budget exhausted"
            ) from exc
        try:
            yield
        finally:
            self._fallback_semaphore.release()


def create_redis_client(settings: Any) -> Redis:
    """Build a bounded async Redis client; construction never connects."""
    password = (
        settings.cache_password.get_secret_value()
        if getattr(settings, "cache_password", None) is not None
        else ""
    )
    return Redis(
        host=settings.cache_host,
        port=settings.cache_port,
        db=settings.cache_db,
        password=password or None,
        decode_responses=True,
        socket_connect_timeout=settings.cache_connect_timeout_sec,
        socket_timeout=settings.cache_socket_timeout_sec,
        max_connections=settings.cache_pool_max_connections,
        health_check_interval=0,
        retry=Retry(NoBackoff(), 0),
        retry_on_error=[],
        client_name="commercemind-api",
    )
