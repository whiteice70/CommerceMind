from __future__ import annotations

import secrets
from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_m2_02_outbox_kafka import (
    _run, _drop_database, _prepare_outbox_database, _ctx, _product_row,
)
from tests.integration.test_m2_04_product_static_cache import _admin_exec
from app.commerce import CatalogAccessDeniedError, CatalogService, build_product_input
from app.core.config import Settings
from app.search import ElasticProductSearch


@pytest.fixture
def es_env(isolated_test_env: dict[str, str]):
    db_name = f"cmh_m301_{secrets.token_hex(4)}"
    index = f"cm-test-{secrets.token_hex(4)}"
    data = _run(_prepare_outbox_database(isolated_test_env, db_name))
    data["env"] = isolated_test_env
    data["db_name"] = db_name
    data["index"] = index
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


@asynccontextmanager
async def _resources(data):
    settings = Settings(
        app_env="test", pg_host="127.0.0.1", pg_port=15432, postgres_db=data["db_name"],
        pg_app_password=data["env"]["PG_APP_PASSWORD"],
        es_url="http://127.0.0.1:19200", es_app_user="cm_search",
        es_app_password=data["env"]["ES_APP_PASSWORD"], search_index=data["index"],
        search_timeout_sec=2.0, search_max_candidates=30, search_max_results=5,
    )
    engine = create_async_engine(settings.sqlalchemy_url(), pool_size=3, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    catalog = CatalogService(factory)
    search = ElasticProductSearch.from_settings(settings)
    try:
        await search.delete_index()
        await search.ensure_index()
        yield factory, catalog, search
    finally:
        try:
            await search.delete_index()
        finally:
            await search.aclose()
            await engine.dispose()


async def _import(factory, data, sku, *, tenant="tenant_a", user="operator_a", **kwargs):
    row = build_product_input(
        sku_id=sku, title=kwargs.get("title") or f"测试商品 {sku}", category="laptop",
        price_minor=kwargs.get("price_minor", 500000), currency="CNY", memory_gb=16,
        attributes=kwargs.get("attributes", {"fixture": True}),
        stock_qty=kwargs.get("stock_qty", 0), status=kwargs.get("status", "active"),
    )
    await CatalogService(factory).import_products(_ctx(data, tenant, user), [row])
    return await CatalogService(factory).get_product(_ctx(data, tenant, user), sku)


async def _reindex(catalog, search, data, sku, *, tenant="tenant_a", user="operator_a"):
    record = await catalog.get_product(_ctx(data, tenant, user), sku)
    await search.index_product(record)
    return record


def test_model_priority_keyword_recall_tenant_isolation_and_revocation(es_env):
    data = es_env
    async def scenario():
        async with _resources(data) as (factory, catalog, search):
            await _import(factory, data, "SKU-X1C", title="ThinkPad X1 Carbon 14英寸 商务本",
                          attributes={"model": "X1 Carbon", "usage": ["office"]},
                          price_minor=550000, stock_qty=5)
            await _import(factory, data, "SKU-X1Y", title="ThinkPad X1 Yoga 14英寸 触屏本",
                          attributes={"model": "X1 Yoga"}, price_minor=500000, stock_qty=5)
            await _import(factory, data, "SKU-B", tenant="tenant_b", user="operator_b",
                          title="ThinkPad X1 Carbon 乙店专属", attributes={"model": "X1 Carbon"},
                          price_minor=400000, stock_qty=9)
            for sku, tenant, user in (("SKU-X1C", "tenant_a", "operator_a"), ("SKU-X1Y", "tenant_a", "operator_a"), ("SKU-B", "tenant_b", "operator_b")):
                await _reindex(catalog, search, data, sku, tenant=tenant, user=user)
            ctx = _ctx(data, "tenant_a", "operator_a")
            outcome = await search.search_products(
                catalog, ctx, query="ThinkPad X1 Carbon 商务本", category="laptop",
                max_price_minor=600000, memory_min_gb=16, in_stock_only=True, limit=3,
            )
            assert outcome.model_hint == "thinkpad x1 carbon"
            assert outcome.degraded is False
            assert [p.sku_id for p in outcome.items][0] == "SKU-X1C"
            assert all(p.tenant_id == ctx.tenant_id for p in outcome.items)
            assert "SKU-B" not in [p.sku_id for p in outcome.items]
            assert outcome.es_candidates >= 1
            # Revocation denies before ES access or fallback.
            await _admin_exec(data, "DELETE FROM iam.memberships WHERE tenant_id = :t AND user_id = :u",
                              {"t": data["tenant_a"], "u": data["operator_a"]})
            with pytest.raises(CatalogAccessDeniedError):
                await search.search_products(catalog, ctx, query="X1 Carbon")
    _run(scenario())


def test_hard_conditions_revalidated_authority_and_legal_empty(es_env):
    data = es_env
    async def scenario():
        async with _resources(data) as (factory, catalog, search):
            await _import(factory, data, "SKU-STALE", title="ThinkPad X1 Yoga 触屏商务本",
                          attributes={"model": "X1 Yoga"}, price_minor=500000, stock_qty=5)
            await _reindex(catalog, search, data, "SKU-STALE")
            # Authoritative price rises and stock drops after indexing.
            await _import(factory, data, "SKU-STALE", title="ThinkPad X1 Yoga 触屏商务本",
                          attributes={"model": "X1 Yoga"}, price_minor=800000, stock_qty=0)
            ctx = _ctx(data, "tenant_a", "operator_a")
            outcome = await search.search_products(
                catalog, ctx, query="ThinkPad X1 Yoga 触屏商务本",
                max_price_minor=600000, in_stock_only=True, limit=3,
            )
            assert outcome.empty is True and outcome.reason == "no_match"
            assert outcome.degraded is False
            assert outcome.source == "es"
            assert outcome.es_candidates >= 1 and outcome.rejected_candidates >= 1
            # Legitimate empty result: backend healthy, no error/degradation.
            empty = await search.search_products(catalog, ctx, query="服务器机柜 不存在")
            assert empty.empty and empty.reason == "no_match"
            assert empty.degraded is False and empty.source == "es"
    _run(scenario())


def test_stale_index_miss_supplemented_by_bounded_sql_and_fallback_degraded(es_env):
    data = es_env
    async def scenario():
        async with _resources(data) as (factory, catalog, search):
            await _import(factory, data, "SKU-DROP", title="暗影精灵 高刷游戏本",
                          attributes={"model": "暗影9"}, price_minor=900000, stock_qty=2)
            await _reindex(catalog, search, data, "SKU-DROP")
            # Price drops in PostgreSQL but ES still has old high price.
            await _import(factory, data, "SKU-DROP", title="暗影精灵 高刷游戏本",
                          attributes={"model": "暗影9"}, price_minor=450000, stock_qty=2)
            ctx = _ctx(data, "tenant_a", "operator_a")
            outcome = await search.search_products(
                catalog, ctx, query="游戏本", max_price_minor=500000, limit=3,
            )
            assert outcome.degraded is False
            assert outcome.source == "es+sql_supplement"
            assert outcome.supplemented == 1
            assert [p.sku_id for p in outcome.items] == ["SKU-DROP"]
            assert outcome.items[0].price_minor == 450000
            # Dead ES endpoint: bounded SQL fallback is marked degraded, still
            # returning authoritative results, and empty is distinguishable.
            dead = ElasticProductSearch(
                es_url="http://127.0.0.1:1", username="cm_search", password="unused",
                index=data["index"], timeout_sec=0.2, max_candidates=10, max_results=3,
            )
            try:
                fallback = await dead.search_products(
                    catalog, ctx, query="游戏本", max_price_minor=500000, limit=3,
                )
                assert fallback.degraded is True and fallback.source == "sql_fallback"
                assert [p.sku_id for p in fallback.items] == ["SKU-DROP"]
                fallback_empty = await dead.search_products(catalog, ctx, query="服务器机柜")
                assert fallback_empty.empty and fallback_empty.degraded is True
                assert fallback_empty.reason == "no_match"
            finally:
                await dead.aclose()
    _run(scenario())
