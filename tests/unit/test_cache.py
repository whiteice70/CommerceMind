from __future__ import annotations

import asyncio
import sys
import time

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.infrastructure import (
    AsyncRedisCache,
    CacheAccessDenied,
    CacheFallbackOverloaded,
    CircuitBreaker,
    SingleFlight,
    build_cache_key,
    create_redis_client,
)
from app.infrastructure.cache import CacheStats


def _run(coro):
    if sys.platform == "win32":
        previous = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        try:
            return asyncio.run(coro)
        finally:
            asyncio.set_event_loop_policy(previous)
    return asyncio.run(coro)


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met before timeout")
        await asyncio.sleep(0.005)


class FakeRedis:
    def __init__(
        self,
        *,
        fail_get: bool = False,
        fail_set: bool = False,
        fail_ping: bool = False,
        data: dict[str, str] | None = None,
    ) -> None:
        self.fail_get = fail_get
        self.fail_set = fail_set
        self.fail_ping = fail_ping
        self.data = dict(data or {})
        self.ttls: dict[str, int | None] = {}
        self.closed = False
        self.get_calls = 0
        self.set_calls = 0
        self.ping_calls = 0

    async def get(self, key: str):
        self.get_calls += 1
        if self.fail_get:
            raise ConnectionError("redis unavailable")
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None):
        self.set_calls += 1
        if self.fail_set:
            raise ConnectionError("redis write failed")
        self.data[key] = value
        self.ttls[key] = ex
        return True

    async def ping(self):
        self.ping_calls += 1
        if self.fail_ping:
            raise ConnectionError("redis ping failed")
        return True

    async def aclose(self):
        self.closed = True


def _scope(**extra):
    scope = {
        "query": "预算6000元，内存至少32GB",
        "filters": {"memory_gb": 32},
        "index_version": 7,
        "authorization": {"tenant": "tenant-a", "member": "m1"},
        "credential": "secret-cookie-token",
    }
    scope.update(extra)
    return scope


def test_build_cache_key_hashes_scope_and_requires_all_segments():
    key = build_cache_key(
        env="test",
        tenant_id="tenant-a",
        kind="product_detail",
        version=12,
        scope=_scope(),
    )
    assert key.startswith("cm:v1:test:tenant-a:product_detail:12:")
    digest = key.rsplit(":", 1)[1]
    assert len(digest) == 64
    assert all(ch in "0123456789abcdef" for ch in digest)
    for raw in ("预算6000", "secret-cookie-token", "32GB", "tenant-a"):
        if raw == "tenant-a":
            assert raw in key  # tenant segment is explicit; only scope is hashed
        else:
            assert raw not in key
    same = build_cache_key(
        env="test",
        tenant_id="tenant-a",
        kind="product_detail",
        version=12,
        scope=_scope(),
    )
    assert key == same
    changed_scope = build_cache_key(
        env="test",
        tenant_id="tenant-a",
        kind="product_detail",
        version=12,
        scope=_scope(index_version=8),
    )
    changed_env = build_cache_key(
        env="prod",
        tenant_id="tenant-a",
        kind="product_detail",
        version=12,
        scope=_scope(),
    )
    changed_version = build_cache_key(
        env="test",
        tenant_id="tenant-a",
        kind="product_detail",
        version=13,
        scope=_scope(),
    )
    assert len({key, changed_scope, changed_env, changed_version}) == 4
    with pytest.raises(ValueError):
        build_cache_key(
            env="test",
            tenant_id="tenant:a",
            kind="product_detail",
            version=1,
            scope={},
        )
    with pytest.raises(ValueError):
        build_cache_key(
            env="test",
            tenant_id="tenant-a",
            kind="",
            version=1,
            scope={},
        )
    with pytest.raises(ValueError):
        build_cache_key(
            env="test",
            tenant_id="tenant-a",
            kind="product_detail",
            version=1,
            scope={"bad": object()},
        )


def test_singleflight_50_overlapping_requests_load_once():
    async def scenario():
        flight = SingleFlight()
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def loader():
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return {"sku": "P02", "price_minor": 579900}

        async def caller():
            return await flight.run("same-key", loader)

        tasks = [asyncio.create_task(caller()) for _ in range(50)]
        await started.wait()
        await _wait_until(lambda: flight.coalesced_calls == 49)
        assert flight.inflight == 1
        assert flight.started_calls == 1
        release.set()
        results = await asyncio.gather(*tasks)
        assert calls == 1
        assert results == [{"sku": "P02", "price_minor": 579900}] * 50
        assert flight.inflight == 0
        assert flight.coalesced_calls == 49

        # A later request after completion starts a fresh flight.
        async def immediate():
            nonlocal calls
            calls += 1
            return "fresh"

        assert await flight.run("same-key", immediate) == "fresh"
        assert calls == 2
        assert flight.inflight == 0

    _run(scenario())


def test_singleflight_partial_cancel_keeps_load_and_all_cancel_leaves_no_residue():
    async def scenario():
        flight = SingleFlight()
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def loader():
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return "ok"

        waiters = [asyncio.create_task(flight.run("k", loader)) for _ in range(3)]
        await started.wait()
        await _wait_until(lambda: flight.coalesced_calls == 2)
        waiters[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiters[0]
        assert flight.inflight == 1
        release.set()
        assert await asyncio.gather(waiters[1], waiters[2]) == ["ok", "ok"]
        assert calls == 1
        assert flight.inflight == 0

        # When every waiter cancels, the shared loader is cancelled and the
        # registry is empty: no pending task or stale flight remains.
        flight2 = SingleFlight()
        started2 = asyncio.Event()
        cancelled = asyncio.Event()
        calls2 = 0

        async def hanging_loader():
            nonlocal calls2
            calls2 += 1
            started2.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        tasks = [asyncio.create_task(flight2.run("k", hanging_loader)) for _ in range(5)]
        await started2.wait()
        await _wait_until(lambda: flight2.coalesced_calls == 4)
        for task in tasks:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(result, asyncio.CancelledError) for result in results)
        await _wait_until(lambda: cancelled.is_set() and flight2.inflight == 0)
        await asyncio.sleep(0)
        pending = [
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task() and not task.done()
        ]
        assert pending == []
        assert calls2 == 1

        async def fresh_loader():
            return "fresh"

        assert await flight2.run("k", fresh_loader) == "fresh"
        assert flight2.inflight == 0

    _run(scenario())


def test_singleflight_shared_error_is_retryable():
    async def scenario():
        flight = SingleFlight()
        calls = 0
        release = asyncio.Event()

        async def failing():
            nonlocal calls
            calls += 1
            await release.wait()
            raise RuntimeError("origin down")

        tasks = [asyncio.create_task(flight.run("k", failing)) for _ in range(3)]
        await _wait_until(lambda: flight.coalesced_calls == 2)
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(result, RuntimeError) for result in results)
        assert calls == 1
        assert flight.inflight == 0

        async def ok():
            return "recovered"

        assert await flight.run("k", ok) == "recovered"
        assert flight.inflight == 0

    _run(scenario())


def test_circuit_breaker_state_machine_half_open_single_probe_and_stale_permits():
    now = [0.0]
    breaker = CircuitBreaker(
        failure_threshold=2,
        recovery_timeout=10.0,
        half_open_max_calls=1,
        clock=lambda: now[0],
    )
    assert breaker.snapshot() == {"state": "closed", "failures": 0, "probe_inflight": 0}
    first = breaker.acquire()
    assert first is not None and first.probe is False
    breaker.record_failure(first)
    assert breaker.state == "closed" and breaker.failures == 1
    second = breaker.acquire()
    assert second is not None and second.probe is False
    breaker.record_failure(second)
    assert breaker.state == "open"
    assert breaker.acquire() is None
    now[0] = 9.99
    assert breaker.acquire() is None
    now[0] = 10.0
    probe = breaker.acquire()
    assert probe is not None and probe.probe is True
    assert breaker.state == "half_open"
    assert breaker.acquire() is None  # only one half-open probe at a time
    breaker.record_cancel(probe)
    assert breaker.state == "half_open"
    probe_again = breaker.acquire()
    assert probe_again is not None and probe_again.probe is True
    breaker.record_failure(probe_again)
    assert breaker.state == "open"
    now[0] = 20.0
    probe_ok = breaker.acquire()
    assert probe_ok is not None and probe_ok.probe is True
    breaker.record_success(probe_ok)
    assert breaker.state == "closed" and breaker.failures == 0

    stale = breaker.acquire()
    assert stale is not None
    breaker.record_failure(stale)
    assert breaker.failures == 1
    second_fail = breaker.acquire()
    assert second_fail is not None
    breaker.record_failure(second_fail)
    assert breaker.state == "open"
    now[0] = 40.0
    probe_close = breaker.acquire()
    assert probe_close is not None and probe_close.probe is True
    breaker.record_success(probe_close)
    # A permit from before the reopen cannot affect the newly closed breaker.
    breaker.record_failure(stale)
    assert breaker.state == "closed" and breaker.failures == 0

    with pytest.raises(ValueError):
        CircuitBreaker(failure_threshold=0)
    with pytest.raises(ValueError):
        CircuitBreaker(recovery_timeout=0)
    with pytest.raises(ValueError):
        CircuitBreaker(half_open_max_calls=0)


def test_cache_hit_miss_metrics_and_authorization_checked_every_request():
    async def scenario():
        fake = FakeRedis()
        cache = AsyncRedisCache(client=fake, failure_threshold=3)
        loads = 0
        auth_calls = 0
        allowed = True

        async def loader():
            nonlocal loads
            loads += 1
            return {"sku": "P02", "price_minor": 579900}

        async def authorize():
            nonlocal auth_calls
            auth_calls += 1
            return allowed

        assert cache.stats.hit_ratio() is None
        assert cache.stats.snapshot()["hit_ratio_display"] == "N/A"
        key = build_cache_key(
            env="test",
            tenant_id="tenant-a",
            kind="product_detail",
            version=12,
            scope=_scope(),
        )
        first = await cache.get_or_load(key, loader, ttl_seconds=60, authorize=authorize)
        second = await cache.get_or_load(key, loader, ttl_seconds=60, authorize=authorize)
        assert first == second == {"sku": "P02", "price_minor": 579900}
        assert loads == 1
        assert auth_calls == 2  # hit still verifies permission with primary source
        assert key in fake.data and fake.ttls[key] == 60
        snapshot = cache.stats.snapshot()
        assert snapshot["hit"] == 1
        assert snapshot["miss"] == 1
        assert snapshot["coalesced"] == 0
        assert snapshot["error"] == 0
        assert snapshot["bypass"] == 0
        assert snapshot["loads"] == 1
        assert snapshot["hit_ratio"] == 0.5
        assert snapshot["hit_ratio_display"] == "0.5000"

        allowed = False
        gets_before = fake.get_calls
        with pytest.raises(CacheAccessDenied):
            await cache.get_or_load(key, loader, ttl_seconds=60, authorize=authorize)
        assert auth_calls == 3
        assert fake.get_calls == gets_before
        assert loads == 1

        with pytest.raises(ValueError):
            await cache.get_or_load(key, loader, ttl_seconds=0)
        with pytest.raises(ValueError):
            await cache.get_or_load("", loader, ttl_seconds=10)
        with pytest.raises(ValueError):
            await cache.get_or_load("k", loader, ttl_seconds=True)

        await cache.aclose()
        await cache.aclose()
        assert fake.closed is True

    _run(scenario())


def test_zero_denominator_hit_ratio_is_na_when_only_errors_or_bypasses():
    stats = CacheStats()
    stats.errors = 2
    stats.bypasses = 3
    snapshot = stats.snapshot()
    assert snapshot["hit_ratio"] is None
    assert snapshot["hit_ratio_display"] == "N/A"
    stats.hits = 1
    assert stats.hit_ratio() == 1.0
    assert stats.snapshot()["hit_ratio_display"] == "1.0000"


def test_cache_skips_none_and_handles_corrupt_entries_and_write_failures():
    async def scenario():
        fake = FakeRedis()
        cache = AsyncRedisCache(client=fake, failure_threshold=3)
        calls = 0

        async def returns_none():
            nonlocal calls
            calls += 1
            return None

        assert await cache.get_or_load("cm:v1:test:t:k:v1:" + "0" * 64, returns_none, ttl_seconds=30) is None
        assert await cache.get_or_load("cm:v1:test:t:k:v1:" + "0" * 64, returns_none, ttl_seconds=30) is None
        assert calls == 2
        assert fake.set_calls == 0
        assert fake.data == {}

        key = "cm:v1:test:t:k:v1:" + "1" * 64
        fake.data[key] = "{not-json"

        async def returns_dict():
            return {"ok": True}

        assert await cache.get_or_load(key, returns_dict, ttl_seconds=30) == {"ok": True}
        assert fake.ttls[key] == 30

        key_bad = "cm:v1:test:t:k:v1:" + "2" * 64

        async def returns_object():
            return {"nested": object()}

        # Unserializable value is returned to the caller without failing it.
        value = await cache.get_or_load(key_bad, returns_object, ttl_seconds=30)
        assert "nested" in value
        assert cache.stats.write_errors == 1

        fake_fail = FakeRedis(fail_set=True)
        cache2 = AsyncRedisCache(client=fake_fail, failure_threshold=3)

        async def returns_value():
            return "payload"

        assert await cache2.get_or_load(
            "cm:v1:test:t:k:v1:" + "3" * 64, returns_value, ttl_seconds=30
        ) == "payload"
        assert fake_fail.set_calls == 1
        assert cache2.stats.write_errors == 1
        assert cache2.breaker.failures == 1

    _run(scenario())


def test_cache_breaker_opens_on_redis_failure_bypasses_and_recovers_with_probe():
    async def scenario():
        now = [0.0]
        fake = FakeRedis(fail_get=True, fail_set=True)
        cache = AsyncRedisCache(
            client=fake,
            failure_threshold=2,
            recovery_timeout=5.0,
            half_open_max_calls=1,
            clock=lambda: now[0],
        )
        loads = 0

        async def loader():
            nonlocal loads
            loads += 1
            return {"value": loads}

        key = "cm:v1:test:t:k:v1:" + "4" * 64
        assert await cache.get_or_load(key, loader, ttl_seconds=30) == {"value": 1}
        # Read failure followed by write failure reaches threshold 2.
        assert cache.breaker.state == "open"
        assert fake.get_calls == 1
        assert fake.set_calls == 1
        assert cache.stats.snapshot()["hit_ratio_display"] == "N/A"

        assert await cache.get_or_load(key, loader, ttl_seconds=30) == {"value": 2}
        assert fake.get_calls == 1
        assert fake.set_calls == 1
        snapshot = cache.stats.snapshot()
        assert snapshot["error"] == 1
        assert snapshot["bypass"] == 1
        assert snapshot["coalesced"] == 0
        assert snapshot["loads"] == 2

        fake.fail_get = False
        fake.fail_set = False
        now[0] = 5.0
        assert await cache.get_or_load(key, loader, ttl_seconds=30) == {"value": 3}
        assert cache.breaker.state == "closed"
        # Probe GET missed, then the same request loaded and wrote the value.
        assert fake.get_calls == 2
        assert fake.set_calls == 2
        assert key in fake.data

        assert await cache.get_or_load(key, loader, ttl_seconds=30) == {"value": 3}
        assert loads == 3
        assert fake.get_calls == 3
        snapshot = cache.stats.snapshot()
        assert snapshot["hit"] == 1
        assert snapshot["miss"] == 1
        assert snapshot["error"] == 1
        assert snapshot["bypass"] == 1
        assert snapshot["hit_ratio"] == 0.5

    _run(scenario())


def test_cache_fallback_coalesces_50_when_redis_down_and_bounds_distinct_loads():
    async def scenario():
        fake = FakeRedis(fail_get=True, fail_set=True)
        cache = AsyncRedisCache(
            client=fake,
            failure_threshold=1,
            fallback_max_concurrency=2,
            fallback_queue_timeout=1.0,
        )
        loads = 0
        auth_calls = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def authorize():
            nonlocal auth_calls
            auth_calls += 1
            return True

        async def loader():
            nonlocal loads
            loads += 1
            started.set()
            await release.wait()
            return {"items": [1, 2, 3]}

        key = "cm:v1:test:t:k:v1:" + "5" * 64

        async def caller():
            return await cache.get_or_load(
                key, loader, ttl_seconds=30, authorize=authorize
            )

        tasks = [asyncio.create_task(caller()) for _ in range(50)]
        await started.wait()
        await _wait_until(
            lambda: auth_calls == 50 and cache.singleflight.waiters == 50
        )
        release.set()
        results = await asyncio.gather(*tasks)
        assert results == [{"items": [1, 2, 3]}] * 50
        assert loads == 1
        assert auth_calls == 50
        assert fake.get_calls == 1
        assert fake.set_calls == 0
        snapshot = cache.stats.snapshot()
        assert snapshot["error"] == 1
        assert snapshot["bypass"] == 49
        assert snapshot["coalesced"] == 49
        assert snapshot["hit"] == 0
        assert snapshot["miss"] == 0
        assert snapshot["hit_ratio_display"] == "N/A"
        assert cache.singleflight.inflight == 0

        # Distinct keys under an open circuit still respect the bounded
        # fallback concurrency budget.
        fake2 = FakeRedis(fail_get=True, fail_set=True)
        cache2 = AsyncRedisCache(
            client=fake2,
            failure_threshold=1,
            fallback_max_concurrency=2,
            fallback_queue_timeout=1.0,
        )
        active = 0
        max_active = 0
        started_loads = 0

        async def limited_loader():
            nonlocal active, max_active, started_loads
            active += 1
            started_loads += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.05)
                return "ok"
            finally:
                active -= 1

        keys = [f"cm:v1:test:t:k:v1:{i:064x}" for i in range(6)]
        results2 = await asyncio.gather(
            *(cache2.get_or_load(k, limited_loader, ttl_seconds=30) for k in keys)
        )
        assert results2 == ["ok"] * 6
        assert started_loads == 6
        assert 1 <= max_active <= 2

        # Overload is rejected within the queue timeout rather than queuing
        # without bound.
        fake3 = FakeRedis(fail_get=True, fail_set=True)
        cache3 = AsyncRedisCache(
            client=fake3,
            failure_threshold=1,
            fallback_max_concurrency=1,
            fallback_queue_timeout=0.05,
        )
        hold = asyncio.Event()
        first_started = asyncio.Event()

        async def blocking_loader():
            first_started.set()
            await hold.wait()
            return "first"

        first_task = asyncio.create_task(
            cache3.get_or_load("cm:v1:test:t:k:v1:" + "6" * 64, blocking_loader, ttl_seconds=30)
        )
        await first_started.wait()
        began = time.monotonic()
        with pytest.raises(CacheFallbackOverloaded):
            await cache3.get_or_load(
                "cm:v1:test:t:k:v1:" + "7" * 64,
                blocking_loader,
                ttl_seconds=30,
            )
        assert time.monotonic() - began < 0.5
        assert cache3.stats.rejected == 1
        hold.set()
        assert await first_task == "first"

        async def quick():
            return "after"

        assert await cache3.get_or_load(
            "cm:v1:test:t:k:v1:" + "8" * 64, quick, ttl_seconds=30
        ) == "after"

    _run(scenario())


def test_ping_uses_breaker_and_settings_defaults_validation():
    async def scenario():
        fake = FakeRedis()
        cache = AsyncRedisCache(client=fake, failure_threshold=1)
        assert await cache.ping() is True
        assert fake.ping_calls == 1
        fake.fail_ping = True
        assert await cache.ping() is False
        assert cache.breaker.state == "open"
        assert await cache.ping() is False
        assert fake.ping_calls == 2

    _run(scenario())

    settings = Settings()
    assert settings.cache_host == "redis-cache"
    assert settings.cache_port == 6379
    assert settings.cache_db == 0
    assert settings.cache_pool_max_connections == 8
    assert settings.cache_circuit_failure_threshold == 3
    assert settings.cache_circuit_recovery_timeout_sec == 5.0
    assert settings.cache_circuit_half_open_max_calls == 1
    assert settings.cache_fallback_max_concurrency == 8
    client = create_redis_client(
        Settings(
            cache_host="127.0.0.1",
            cache_port=16379,
            cache_password="test-only-password",
            cache_pool_max_connections=4,
            cache_connect_timeout_sec=0.25,
            cache_socket_timeout_sec=0.25,
        )
    )
    assert client.connection_pool.connection_kwargs["host"] == "127.0.0.1"
    assert client.connection_pool.connection_kwargs["port"] == 16379
    assert client.connection_pool.max_connections == 4
    _run(client.aclose())

    with pytest.raises(ValidationError):
        Settings(cache_port=0)
    with pytest.raises(ValidationError):
        Settings(cache_connect_timeout_sec=0)
    with pytest.raises(ValidationError):
        Settings(cache_fallback_max_concurrency=0)
    with pytest.raises(ValidationError):
        Settings(cache_circuit_half_open_max_calls=4, cache_pool_max_connections=2)
