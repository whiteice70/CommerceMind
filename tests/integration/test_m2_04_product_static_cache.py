from __future__ import annotations

import asyncio
import json
import secrets
import time
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_m2_02_outbox_kafka import (
    _run, _drop_database, _prepare_outbox_database, _ctx, _product_row,
)
from tests.integration.test_m2_03_workers import _query
from app.commerce import (
    CatalogAccessDeniedError, CatalogService, ProductDetailCache,
    ProductNotFoundError, build_product_static_key,
)
from app.core.config import Settings
from app.infrastructure.cache import AsyncRedisCache


@pytest.fixture
def cache_env(isolated_test_env: dict[str, str]):
    db_name = f"cmh_m204_{secrets.token_hex(4)}"
    data = _run(_prepare_outbox_database(isolated_test_env, db_name))
    data["env"] = isolated_test_env
    data["db_name"] = db_name
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


def _settings(env: dict[str, str], db: str) -> Settings:
    return Settings(
        app_env="test", pg_host="127.0.0.1", pg_port=15432, postgres_db=db,
        pg_app_password=env["PG_APP_PASSWORD"],
        cache_host="127.0.0.1", cache_port=16379, cache_db=0,
        cache_password=env["CACHE_PASSWORD"], cache_pool_max_connections=8,
    )


@asynccontextmanager
async def _resources(data):
    settings = _settings(data["env"], data["db_name"])
    engine = create_async_engine(settings.sqlalchemy_url(), pool_size=4, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    cache = AsyncRedisCache.from_settings(settings)
    service = ProductDetailCache(factory, cache, env="test")
    try:
        yield factory, cache, service, settings
    finally:
        await cache.aclose()
        await engine.dispose()


async def _import(factory, data, sku, **kwargs):
    row = _product_row(sku, **kwargs)
    await CatalogService(factory).import_products(_ctx(data, "tenant_a", "operator_a"), [row])




async def _admin_exec(data, sql, params=None):
    from sqlalchemy.engine import URL
    engine = create_async_engine(URL.create(
        "postgresql+asyncpg", username="cm_admin", password=data["env"]["PG_ADMIN_PASSWORD"],
        host="127.0.0.1", port=15432, database=data["db_name"],
    ), pool_size=1, max_overflow=0)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params or {})
    finally:
        await engine.dispose()


async def _admin_query(env, db, sql, params=None):
    from sqlalchemy.engine import URL
    engine = create_async_engine(URL.create(
        "postgresql+asyncpg", username="cm_admin", password=env["PG_ADMIN_PASSWORD"],
        host="127.0.0.1", port=15432, database=db,
    ), pool_size=1, max_overflow=0)
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(sql), params or {})).all()
    finally:
        await engine.dispose()


async def _raw_key(cache, key):
    return await cache._client.get(key)


def test_0024_realtime_price_stock_overlay_and_versioned_keys(cache_env):
    data = cache_env
    env, db = data["env"], data["db_name"]
    async def scenario():
        async with _resources(data) as (factory, cache, service, settings):
            await _import(factory, data, "SKU-CACHE", price_minor=500000, stock_qty=3)
            ctx = _ctx(data, "tenant_a", "operator_a")
            first = await service.get_product_detail(ctx, "SKU-CACHE")
            assert (first.price_minor, first.stock_qty, first.in_stock, first.version) == (500000, 3, True, 1)
            assert cache.stats.misses == 1 and cache.stats.loads == 1
            key1 = build_product_static_key(env="test", tenant_id=service_key_tenant(data), sku_id="SKU-CACHE", version=1)
            raw = json.loads(await _raw_key(cache, key1))
            assert set(raw) == {"version", "sku_id", "title", "category", "currency", "memory_gb", "attributes"}
            assert 0 < await cache._client.ttl(key1) <= 600
            hit = await service.get_product_detail(ctx, "SKU-CACHE")
            assert hit.price_minor == 500000
            assert cache.stats.hits == 1
            # Price increase + out of stock: immediate, with a new version key.
            await _import(factory, data, "SKU-CACHE", price_minor=650000, stock_qty=0)
            changed = await service.get_product_detail(ctx, "SKU-CACHE")
            assert (changed.price_minor, changed.stock_qty, changed.in_stock, changed.version) == (650000, 0, False, 2)
            key2 = build_product_static_key(env="test", tenant_id=service_key_tenant(data), sku_id="SKU-CACHE", version=2)
            assert key2 != key1 and await _raw_key(cache, key2) is not None
            # Corrupt payload at current key is rejected and replaced via origin.
            await cache._client.set(key2, json.dumps({"version": 2, "sku_id": "SKU-CACHE", "price_minor": 1}))
            recovered = await service.get_product_detail(ctx, "SKU-CACHE")
            assert recovered.price_minor == 650000 and recovered.title == "测试商品 SKU-CACHE"
            repaired = json.loads(await _raw_key(cache, key2))
            assert "price_minor" not in repaired and repaired["version"] == 2
    _run(scenario())


def service_key_tenant(data):
    from uuid import UUID
    return UUID(data["tenant_a"])


def test_0024_old_backfill_writes_old_key_only_and_cannot_pollute_current(cache_env):
    data = cache_env
    async def scenario():
        async with _resources(data) as (factory, cache, service, _settings_obj):
            await _import(factory, data, "SKU-BF", title="旧标题", price_minor=500000, stock_qty=2)
            ctx = _ctx(data, "tenant_a", "operator_a")
            original = service._load_static_snapshot
            started = asyncio.Event()
            release = asyncio.Event()
            async def gated(tenant_id, sku_id, *, expected_version):
                snapshot = await original(tenant_id, sku_id, expected_version=expected_version)
                if expected_version == 1:
                    started.set()
                    await release.wait()
                return snapshot
            service._load_static_snapshot = gated
            old_task = asyncio.create_task(service.get_product_detail(ctx, "SKU-BF"))
            await asyncio.wait_for(started.wait(), timeout=5)
            await _import(factory, data, "SKU-BF", title="新标题", price_minor=900000, stock_qty=0)
            fresh = await service.get_product_detail(ctx, "SKU-BF")
            assert fresh.version == 2 and fresh.title == "新标题" and fresh.price_minor == 900000 and fresh.stock_qty == 0
            key2 = build_product_static_key(env="test", tenant_id=service_key_tenant(data), sku_id="SKU-BF", version=2)
            stored2 = json.loads(await _raw_key(cache, key2))
            assert stored2["title"] == "新标题" and stored2["version"] == 2
            release.set()
            old_result = await asyncio.wait_for(old_task, timeout=5)
            # The old request re-reads current state and returns fresh values too.
            assert old_result.version == 2 and old_result.title == "新标题" and old_result.price_minor == 900000
            key1 = build_product_static_key(env="test", tenant_id=service_key_tenant(data), sku_id="SKU-BF", version=1)
            stored1 = json.loads(await _raw_key(cache, key1))
            assert stored1["title"] == "旧标题" and stored1["version"] == 1
            # Even after current key eviction, old key never pollutes the v2 read.
            await cache._client.delete(key2)
            reread = await service.get_product_detail(ctx, "SKU-BF")
            assert reread.version == 2 and reread.title == "新标题"
    _run(scenario())


def test_0024_revoked_membership_denies_before_cache_hit(cache_env):
    data = cache_env
    async def scenario():
        async with _resources(data) as (factory, cache, service, _s):
            await _import(factory, data, "SKU-REV", price_minor=400000)
            ctx = _ctx(data, "tenant_a", "operator_a")
            assert (await service.get_product_detail(ctx, "SKU-REV")).price_minor == 400000
            hits_before = cache.stats.hits
            await _admin_exec(data, "DELETE FROM iam.memberships WHERE tenant_id = :t AND user_id = :u",
                {"t": data["tenant_a"], "u": data["operator_a"]})
            with pytest.raises(CatalogAccessDeniedError):
                await service.get_product_detail(ctx, "SKU-REV")
            assert cache.stats.hits == hits_before
    _run(scenario())


def test_f12_duplicate_delete_invalidates_static_cache_and_keeps_tombstone(cache_env):
    data = cache_env
    env, db = data["env"], data["db_name"]
    async def scenario():
        async with _resources(data) as (factory, cache, service, _s):
            await _import(factory, data, "SKU-DEL", price_minor=520000, stock_qty=4)
            ctx = _ctx(data, "tenant_a", "operator_a")
            assert (await service.get_product_detail(ctx, "SKU-DEL")).version == 1
            key1 = build_product_static_key(env="test", tenant_id=service_key_tenant(data), sku_id="SKU-DEL", version=1)
            assert await _raw_key(cache, key1) is not None
            catalog = CatalogService(factory)
            first = await catalog.delete_product(ctx, "SKU-DEL")
            assert first.already_deleted is False and first.deleted_version == 2
            second = await catalog.delete_product(ctx, "SKU-DEL")
            assert second.already_deleted is True and second.deleted_version == 2
            events = await _admin_query(env, db, "SELECT event_type, source_version FROM events.outbox WHERE entity_id='SKU-DEL' ORDER BY id")
            assert events.count(("product.deleted", 2)) == 1
            with pytest.raises(ProductNotFoundError):
                await service.get_product_detail(ctx, "SKU-DEL")
            key2 = build_product_static_key(env="test", tenant_id=service_key_tenant(data), sku_id="SKU-DEL", version=2)
            assert await _raw_key(cache, key2) is None
            # Old v1 static key is unreachable; duplicate delete/replay cannot restore.
            assert await _raw_key(cache, key1) is not None
            with pytest.raises(ProductNotFoundError):
                await catalog.require_purchasable_product(ctx, "SKU-DEL")
    _run(scenario())
