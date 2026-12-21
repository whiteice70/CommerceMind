from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from uuid import uuid4

import pytest
from pydantic import SecretStr
from redis.asyncio import Redis

from app.core.config import Settings
from app.infrastructure import (
    AsyncRedisCache,
    CacheAccessDenied,
    build_cache_key,
)

HOST = "127.0.0.1"
REDIS_PORT = int(os.environ.get("REDIS_TEST_PORT", "16379"))


def _run(coro):
    if sys.platform == "win32":
        previous = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        try:
            return asyncio.run(coro)
        finally:
            asyncio.set_event_loop_policy(previous)
    return asyncio.run(coro)


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met before timeout")
        await asyncio.sleep(0.005)


def _raw_client(env: dict[str, str]) -> Redis:
    return Redis(
        host=HOST,
        port=REDIS_PORT,
        password=env["CACHE_PASSWORD"],
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )


def _settings(env: dict[str, str], **overrides) -> Settings:
    values = {
        "cache_host": HOST,
        "cache_port": REDIS_PORT,
        "cache_password": SecretStr(env["CACHE_PASSWORD"]),
        "cache_connect_timeout_sec": 0.5,
        "cache_socket_timeout_sec": 0.5,
        "cache_pool_max_connections": 8,
        "cache_circuit_failure_threshold": 3,
        "cache_circuit_recovery_timeout_sec": 5.0,
        "cache_circuit_half_open_max_calls": 1,
        "cache_fallback_max_concurrency": 8,
        "cache_fallback_queue_timeout_sec": 1.0,
    }
    values.update(overrides)
    return Settings(**values)


class ToggleRedisProxy:
    """Local TCP proxy used to disconnect and restore the real Redis cache."""

    def __init__(self, upstream_host: str, upstream_port: int) -> None:
        self._upstream = (upstream_host, upstream_port)
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self.failing = False
        self.attempts = 0
        self.port = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, HOST, 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.attempts += 1
        self._writers.add(writer)
        if self.failing:
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            finally:
                self._writers.discard(writer)
            return
        try:
            up_reader, up_writer = await asyncio.open_connection(*self._upstream)
        except OSError:
            writer.close()
            self._writers.discard(writer)
            return
        self._writers.add(up_writer)

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while True:
                    chunk = await src.read(65536)
                    if not chunk:
                        break
                    dst.write(chunk)
                    await dst.drain()
            except (ConnectionError, OSError, asyncio.CancelledError):
                pass
            finally:
                try:
                    dst.close()
                except OSError:
                    pass

        try:
            await asyncio.gather(
                pipe(reader, up_writer),
                pipe(up_reader, writer),
                return_exceptions=True,
            )
        finally:
            self._writers.discard(writer)
            self._writers.discard(up_writer)

    async def disconnect(self) -> None:
        self.failing = True
        for writer in list(self._writers):
            try:
                writer.close()
            except OSError:
                pass
        await asyncio.sleep(0.05)

    def restore(self) -> None:
        self.failing = False

    async def aclose(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        for writer in list(self._writers):
            try:
                writer.close()
            except OSError:
                pass
        self._writers.clear()


def test_50_overlapping_real_redis_requests_load_once_and_cache_hashed_key(
    isolated_test_env: dict[str, str],
):
    async def scenario():
        env = isolated_test_env
        cache = AsyncRedisCache.from_settings(_settings(env))
        raw = _raw_client(env)
        tenant = uuid4().hex
        key = build_cache_key(
            env="test",
            tenant_id=tenant,
            kind="guide_candidates",
            version=3,
            scope={
                "query": "预算6000元，内存至少32GB",
                "filters": {"memory_gb": 32},
                "credential": "secret-cookie-token",
            },
        )
        assert "预算6000" not in key
        assert "secret-cookie-token" not in key
        loads = 0
        auth_calls = 0
        allowed = True
        started = asyncio.Event()
        release = asyncio.Event()

        async def authorize():
            nonlocal auth_calls
            auth_calls += 1
            return allowed

        async def loader():
            nonlocal loads
            loads += 1
            started.set()
            await release.wait()
            return {
                "sku_id": "P02",
                "price_minor": 579900,
                "currency": "CNY",
                "raw_query": "预算6000元，内存至少32GB",
            }

        async def caller():
            return await cache.get_or_load(
                key, loader, ttl_seconds=60, authorize=authorize
            )

        try:
            assert await raw.ping()
            tasks = [asyncio.create_task(caller()) for _ in range(50)]
            await started.wait()
            await _wait_until(
                lambda: auth_calls == 50 and cache.singleflight.waiters == 50
            )
            assert cache.singleflight.inflight == 1
            release.set()
            results = await asyncio.gather(*tasks)
            assert all(result == results[0] for result in results)
            assert results[0]["sku_id"] == "P02"
            assert loads == 1
            assert auth_calls == 50
            assert cache.singleflight.inflight == 0
            snapshot = cache.stats.snapshot()
            assert snapshot["hit"] == 0
            assert snapshot["miss"] == 50
            assert snapshot["coalesced"] == 49
            assert snapshot["loads"] == 1
            assert snapshot["hit_ratio"] == 0.0

            assert await raw.exists(key) == 1
            ttl = await raw.ttl(key)
            assert 1 <= ttl <= 60
            stored = json.loads(await raw.get(key))
            assert stored["sku_id"] == "P02"
            assert await raw.get(key) != key

            second_wave = await asyncio.gather(
                *(
                    cache.get_or_load(
                        key, loader, ttl_seconds=60, authorize=authorize
                    )
                    for _ in range(10)
                )
            )
            assert all(item == results[0] for item in second_wave)
            assert loads == 1
            assert auth_calls == 60
            snapshot = cache.stats.snapshot()
            assert snapshot["hit"] == 10
            assert snapshot["miss"] == 50
            assert snapshot["coalesced"] == 49
            assert snapshot["hit_ratio"] == pytest.approx(10 / 60)

            # A cached value is never served when primary authorization denies.
            allowed = False
            with pytest.raises(CacheAccessDenied):
                await cache.get_or_load(
                    key, loader, ttl_seconds=60, authorize=authorize
                )
            assert loads == 1
            assert auth_calls == 61
        finally:
            await raw.delete(key)
            await raw.aclose()
            await cache.aclose()

    _run(scenario())


def test_cancellation_leaves_no_singleflight_residue_in_real_cache(
    isolated_test_env: dict[str, str],
):
    async def scenario():
        env = isolated_test_env
        cache = AsyncRedisCache.from_settings(_settings(env))
        raw = _raw_client(env)
        tenant = uuid4().hex
        cancelled_key = build_cache_key(
            env="test", tenant_id=tenant, kind="cancel_all", version=1, scope={"n": 1}
        )
        partial_key = build_cache_key(
            env="test", tenant_id=tenant, kind="cancel_one", version=1, scope={"n": 2}
        )
        loader_started = asyncio.Event()
        loader_cancelled = asyncio.Event()
        loads = 0
        try:
            async def hanging_loader():
                nonlocal loads
                loads += 1
                loader_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    loader_cancelled.set()
                    raise

            tasks = [
                asyncio.create_task(
                    cache.get_or_load(cancelled_key, hanging_loader, ttl_seconds=30)
                )
                for _ in range(5)
            ]
            await loader_started.wait()
            await _wait_until(
                lambda: cache.singleflight.inflight == 1
                and cache.singleflight.waiters == 5
            )
            for task in tasks:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            assert all(isinstance(result, asyncio.CancelledError) for result in results)
            await _wait_until(
                lambda: loader_cancelled.is_set()
                and cache.singleflight.inflight == 0
            )
            await asyncio.sleep(0.05)
            assert await raw.exists(cancelled_key) == 0
            snap = cache.stats.snapshot()
            assert snap["loads"] == 1
            assert snap["coalesced"] == 4

            async def fresh_loader():
                return {"fresh": True}

            assert await cache.get_or_load(
                cancelled_key, fresh_loader, ttl_seconds=30
            ) == {"fresh": True}
            assert cache.singleflight.inflight == 0
            assert cache.stats.loads == 2
            assert await raw.exists(cancelled_key) == 1

            # Cancelling one waiter must not cancel a load still needed by
            # other waiters.
            started = asyncio.Event()
            release = asyncio.Event()
            partial_loads = 0

            async def partial_loader():
                nonlocal partial_loads
                partial_loads += 1
                started.set()
                await release.wait()
                return {"shared": "value"}

            waiters = [
                asyncio.create_task(
                    cache.get_or_load(partial_key, partial_loader, ttl_seconds=30)
                )
                for _ in range(3)
            ]
            await started.wait()
            await _wait_until(
                lambda: cache.singleflight.inflight == 1
                and cache.singleflight.waiters == 3
            )
            waiters[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiters[0]
            assert cache.singleflight.inflight == 1
            release.set()
            assert await asyncio.gather(waiters[1], waiters[2]) == [
                {"shared": "value"},
                {"shared": "value"},
            ]
            assert partial_loads == 1
            assert cache.singleflight.inflight == 0
            assert await raw.exists(partial_key) == 1
        finally:
            await raw.delete(cancelled_key, partial_key)
            await raw.aclose()
            await cache.aclose()

    _run(scenario())


def test_fault_f07_redis_disconnect_bounded_coalesced_fallback_and_recovery(
    isolated_test_env: dict[str, str],
):
    async def scenario():
        env = isolated_test_env
        proxy = ToggleRedisProxy(HOST, REDIS_PORT)
        await proxy.start()
        raw = _raw_client(env)
        settings = _settings(
            env,
            cache_port=proxy.port,
            cache_connect_timeout_sec=0.2,
            cache_socket_timeout_sec=0.2,
            cache_pool_max_connections=4,
            cache_circuit_failure_threshold=3,
            cache_circuit_recovery_timeout_sec=1.2,
            cache_circuit_half_open_max_calls=1,
            cache_fallback_max_concurrency=2,
            cache_fallback_queue_timeout_sec=0.5,
        )
        cache = AsyncRedisCache.from_settings(settings)
        tenant = uuid4().hex
        created_keys: list[str] = []

        def make_key(scope_name: str) -> str:
            key = build_cache_key(
                env="test",
                tenant_id=tenant,
                kind="f07_guide",
                version=1,
                scope={"name": scope_name},
            )
            created_keys.append(key)
            return key

        auth_checks = 0
        allowed = True

        async def authorize():
            nonlocal auth_checks
            auth_checks += 1
            return allowed

        try:
            # Baseline: normal cache fill and hit through the proxy.
            base_key = make_key("baseline")
            baseline_loads = 0

            async def baseline_loader():
                nonlocal baseline_loads
                baseline_loads += 1
                return {"generation": baseline_loads}

            assert await cache.get_or_load(
                base_key, baseline_loader, ttl_seconds=60, authorize=authorize
            ) == {"generation": 1}
            assert await cache.get_or_load(
                base_key, baseline_loader, ttl_seconds=60, authorize=authorize
            ) == {"generation": 1}
            assert baseline_loads == 1
            assert auth_checks == 2
            assert cache.breaker.state == "closed"
            assert await raw.exists(base_key) == 1
            baseline_attempts = proxy.attempts

            # Inject cache disconnect.
            await proxy.disconnect()

            down_key = make_key("disconnect")
            down_loads = 0
            down_started = asyncio.Event()
            down_release = asyncio.Event()
            auth_before = auth_checks

            async def down_loader():
                nonlocal down_loads
                down_loads += 1
                down_started.set()
                await down_release.wait()
                return {"fallback": "bounded-coalesced"}

            async def down_caller():
                return await cache.get_or_load(
                    down_key, down_loader, ttl_seconds=60, authorize=authorize
                )

            tasks = [asyncio.create_task(down_caller()) for _ in range(50)]
            await down_started.wait()
            await _wait_until(
                lambda: auth_checks - auth_before == 50
                and cache.singleflight.waiters == 50
            )
            down_release.set()
            results = await asyncio.gather(*tasks)
            assert results == [{"fallback": "bounded-coalesced"}] * 50
            assert down_loads == 1
            assert auth_checks - auth_before == 50
            assert cache.breaker.state == "open"
            assert await raw.exists(down_key) == 0  # failure did not poison cache
            snapshot = cache.stats.snapshot()
            assert snapshot["coalesced"] == 49
            assert snapshot["error"] >= 3
            assert snapshot["error"] + snapshot["bypass"] == 50
            # Real pool/connection budget: only at most the bounded pool made
            # connection attempts during the failure burst.
            attempts_after_open = proxy.attempts
            assert attempts_after_open - baseline_attempts <= 4

            # While the circuit is open no new Redis connections are made.
            bypass_keys = [make_key(f"bypass-{i}") for i in range(10)]
            for index, key in enumerate(bypass_keys):
                assert await cache.get_or_load(
                    key,
                    lambda index=index: _value_after(index),
                    ttl_seconds=60,
                    authorize=authorize,
                ) == {"index": index}
            assert cache.breaker.state == "open"
            assert proxy.attempts == attempts_after_open
            assert cache.stats.bypasses >= 10

            # Revoked permission is rejected against the primary source even
            # though the baseline key is cached in Redis.
            allowed = False
            checks_before_revoke = auth_checks
            with pytest.raises(CacheAccessDenied):
                await cache.get_or_load(
                    base_key, baseline_loader, ttl_seconds=60, authorize=authorize
                )
            assert auth_checks == checks_before_revoke + 1
            assert baseline_loads == 1
            allowed = True

            # Distinct keys fall back with bounded origin concurrency.
            active = 0
            max_active = 0
            bounded_keys = [make_key(f"bounded-{i}") for i in range(6)]
            bounded_loads = 0

            async def bounded_loader():
                nonlocal active, max_active, bounded_loads
                bounded_loads += 1
                active += 1
                max_active = max(max_active, active)
                try:
                    await asyncio.sleep(0.08)
                    return {"bounded": True}
                finally:
                    active -= 1

            bounded_results = await asyncio.gather(
                *(
                    cache.get_or_load(
                        key, bounded_loader, ttl_seconds=60, authorize=authorize
                    )
                    for key in bounded_keys
                )
            )
            assert bounded_results == [{"bounded": True}] * 6
            assert bounded_loads == 6
            assert 1 <= max_active <= 2
            assert proxy.attempts == attempts_after_open  # still no cache attempts

            # Remove the fault, wait for the recovery window, then a single
            # half-open probe restores caching and gradual warm-up.
            proxy.restore()
            await asyncio.sleep(1.3)
            recovery_key = make_key("recovery")
            recovery_loads = 0

            async def recovery_loader():
                nonlocal recovery_loads
                recovery_loads += 1
                return {"recovered": recovery_loads}

            assert await cache.get_or_load(
                recovery_key, recovery_loader, ttl_seconds=60, authorize=authorize
            ) == {"recovered": 1}
            assert cache.breaker.state == "closed"
            assert recovery_loads == 1
            assert await raw.exists(recovery_key) == 1
            assert await cache.get_or_load(
                recovery_key, recovery_loader, ttl_seconds=60, authorize=authorize
            ) == {"recovered": 1}
            assert recovery_loads == 1
            assert cache.stats.hits >= 2
            assert proxy.attempts > attempts_after_open
            # Authorization remains enforced on the warm cache.
            allowed = False
            with pytest.raises(CacheAccessDenied):
                await cache.get_or_load(
                    recovery_key, recovery_loader, ttl_seconds=60, authorize=authorize
                )
            allowed = True
        finally:
            if created_keys:
                await raw.delete(*created_keys)
            await raw.aclose()
            await cache.aclose()
            await proxy.aclose()

    async def _value_after(index: int):
        return {"index": index}

    _run(scenario())
