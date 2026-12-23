from __future__ import annotations

import asyncio
import itertools
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_m2_02_outbox_kafka import (
    _run, _drop_database, _prepare_outbox_database, _ctx,
)
from app.commerce import CatalogService, build_product_input
from app.core.config import Settings
from app.rag import (
    CompatibilityOutcome,
    EmbeddingError,
    EmbeddingGuard,
    GraphUnavailableError,
    HybridSearchRequest,
    HybridSearchService,
    MilvusUnavailableError,
    MilvusVectorStore,
    Neo4jGraphStore,
    RemoteEmbeddingClient,
)
from app.search.elastic import ElasticProductSearch, SearchBackendError

ROOT = Path(__file__).resolve().parents[2]
MODEL_PATH = ROOT / "embedding" / "bge-m3"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def gpu_model_service():
    port = _free_port()
    log_path = Path(tempfile.mkstemp(prefix="cm-m303-bge-", suffix=".log")[1])
    env = os.environ.copy()
    env.update({
        "EMBED_PORT": str(port), "EMBED_HOST": "127.0.0.1",
        "EMBED_MODEL_PATH": str(MODEL_PATH), "EMBED_MODEL": "BAAI/bge-m3",
        "EMBED_DEVICE": "cuda", "EMBED_FP16": "1",
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
    })
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        env.pop(key, None)
    log_file = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [os.environ.get("CM_MODEL_PYTHON", sys.executable), str(ROOT / "model-service" / "server.py")],
        cwd=str(ROOT), env=env, stdout=log_file, stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.time() + 180
        ready = False
        sync = httpx.Client(trust_env=False, timeout=2.0)
        try:
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    r = sync.get(f"http://127.0.0.1:{port}/health")
                    if r.status_code == 200 and r.json().get("loaded") and r.json().get("cuda"):
                        ready = True
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.5)
        finally:
            sync.close()
        log_file.flush()
        assert ready, f"GPU model service not ready: {log_path.read_text(encoding='utf-8', errors='replace')[-1500:]}"
        yield port
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_file.close()
        try:
            log_path.unlink()
        except OSError:
            pass


@pytest.fixture
def hybrid_env(isolated_test_env: dict[str, str], gpu_model_service: int):
    db_name = f"cmh_m303_{secrets.token_hex(4)}"
    data = _run(_prepare_outbox_database(isolated_test_env, db_name))
    data.update({
        "env": isolated_test_env, "db_name": db_name, "gpu_port": gpu_model_service,
        "index": f"cm-test-{secrets.token_hex(4)}",
        "collection": f"cm_test_vectors_{secrets.token_hex(4)}",
    })
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


@asynccontextmanager
async def _resources(data):
    env = data["env"]
    settings = Settings(
        app_env="test", pg_host="127.0.0.1", pg_port=15432, postgres_db=data["db_name"],
        pg_app_password=env["PG_APP_PASSWORD"],
        es_url="http://127.0.0.1:19200", es_app_user="cm_search",
        es_app_password=env["ES_APP_PASSWORD"], search_index=data["index"],
        search_timeout_sec=2.0, search_max_candidates=50, search_max_results=5,
        milvus_uri="http://127.0.0.1:19530", milvus_collection=data["collection"],
        milvus_timeout_sec=3.0, embed_service_url=f"http://127.0.0.1:{data['gpu_port']}",
        embed_timeout_sec=10.0, embed_batch=8,
        neo4j_uri="bolt://127.0.0.1:17687", neo4j_password=env["NEO4J_PASSWORD"],
        neo4j_timeout_sec=3.0,
        retrieval_route_timeout_sec=3.0, retrieval_candidate_limit=50,
        retrieval_verify_limit=30, retrieval_target_limit=5,
    )
    engine = create_async_engine(settings.sqlalchemy_url(), pool_size=4, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    catalog = CatalogService(factory)
    es = ElasticProductSearch.from_settings(settings)
    embed_client = RemoteEmbeddingClient.from_settings(settings)
    guard = EmbeddingGuard(embed_client, batch_size=8, probe_timeout_sec=5.0)
    store = MilvusVectorStore.from_settings(settings)
    graph = Neo4jGraphStore.from_settings(settings)
    try:
        await es.delete_index()
        await es.ensure_index()
        await store.ensure_collection()
        yield factory, catalog, es, guard, store, graph, settings
    finally:
        try:
            gctx = _ctx(data, "tenant_a", "operator_a")
            await graph.clear_tenant(gctx)
        except Exception:
            pass
        try:
            await graph.close()
            await store.drop_collection()
            await store.close()
            await es.delete_index()
            await es.aclose()
            await embed_client.aclose()
            await engine.dispose()
        except Exception:
            pass


def _product(sku, title, model, price, stock=5):
    return build_product_input(
        sku_id=sku, title=title, category="laptop", price_minor=price, currency="CNY",
        memory_gb=16, attributes={"model": model}, stock_qty=stock, status="active",
    )


async def _import_row(factory, data, row, tenant="tenant_a", user="operator_a"):
    ctx = _ctx(data, tenant, user)
    catalog = CatalogService(factory)
    await catalog.import_products(ctx, [row])
    return await catalog.get_product(ctx, row.sku_id)


async def _index_both(search, es, store, embed_client, records):
    texts = [f"{r.title} {r.attributes.get('model', '')}" for r in records]
    embedded = await embed_client.embed(texts, batch_size=len(texts))
    for record, vector in zip(records, embedded.vectors):
        await es.index_product(record)
        await store.upsert_product(
            tenant_id=str(record.tenant_id), sku_id=record.sku_id, version=record.version,
            vector=vector, content=record.title,
        )


def test_a07_rrf_on_demand_graph_tenant_isolation_and_price_drop_backfill(hybrid_env):
    data = hybrid_env
    async def scenario():
        async with _resources(data) as (factory, catalog, es, guard, store, graph, settings):
            records_a = [
                await _import_row(factory, data, _product("SKU-CB1", "ThinkPad X1 Carbon 14英寸 编程轻薄本", "X1 Carbon", 550000)),
                await _import_row(factory, data, _product("SKU-CB2", "联想小新 Pro 14 学生编程轻薄本", "Pro 14", 480000)),
            ]
            foreign = await _import_row(factory, data, _product("SKU-B1", "ThinkPad X1 Carbon 乙店编程本", "X1 Carbon", 420000),
                                        tenant="tenant_b", user="operator_b")
            await _index_both(None, es, store, guard._client, records_a + [foreign])
            # Price-drop entity: indexed in ES with old high price, absent from
            # vector index; then price is lowered in authoritative PostgreSQL.
            drop_old = await _import_row(factory, data, _product("SKU-DROP", "暗影精灵 高刷游戏本 降价机型", "暗影9", 900000, stock=2))
            await es.index_product(drop_old)
            await _import_row(factory, data, _product("SKU-DROP", "暗影精灵 高刷游戏本 降价机型", "暗影9", 450000, stock=2))

            ctx = _ctx(data, "tenant_a", "operator_a")
            service = HybridSearchService(
                catalog=catalog, es_search=es, embedding_guard=guard, vector_store=store,
                graph_store=graph, route_timeout_sec=3.0,
                candidate_limit=50, verify_limit=30, target_limit=5,
            )
            normal = await service.search(
                ctx, HybridSearchRequest(query="想买适合写Python的轻薄笔记本电脑", limit=5)
            )
            assert normal.graph_used is False and graph.call_count == 0
            assert normal.compatibility is None
            assert normal.routes[0].available and normal.routes[1].available
            assert normal.source.startswith("hybrid")
            ids = [i.sku_id for i in normal.items]
            assert "SKU-CB1" in ids and "SKU-B1" not in ids
            assert all(i.tenant_id == ctx.tenant_id for i in normal.items)
            assert normal.verified_candidates <= 30 and len(normal.items) <= 5
            assert normal.exhaustive is True and normal.degraded is False

            # Seed approved/unapproved graph relations for tenant A.
            for ref, kind in (("SKU-CB1", "product"), ("SKU-CB2", "product"),
                              ("std:ram", "standard"), ("std:bad", "standard"),
                              ("std:unapproved", "standard"), ("std:ddr5", "standard")):
                await graph.upsert_entity(ctx, ref=ref, kind=kind)
            assert await graph.upsert_relation(ctx, left_ref="SKU-CB1", right_ref="std:ram",
                                               status="compatible", approved=True, source="manual")
            assert await graph.upsert_relation(ctx, left_ref="std:ram", right_ref="std:ddr5",
                                               status="compatible", approved=True, source="manual")
            assert await graph.upsert_relation(ctx, left_ref="SKU-CB1", right_ref="std:bad",
                                               status="incompatible", approved=True, source="manual")
            assert await graph.upsert_relation(ctx, left_ref="SKU-CB2", right_ref="std:unapproved",
                                               status="compatible", approved=False, source="manual")

            compat = await service.search(ctx, HybridSearchRequest(
                query="笔记本", compatibility_pair=("SKU-CB1", "std:ram")
            ))
            assert compat.graph_used is True and compat.compatibility is not None
            assert compat.compatibility.status == "compatible" and compat.compatibility.promises_compatible
            assert compat.compatibility.evidence and "COMPATIBLE" in compat.compatibility.evidence[0]
            two_hop = await service.search(ctx, HybridSearchRequest(
                query="笔记本", compatibility_pair=("SKU-CB1", "std:ddr5")
            ))
            assert two_hop.compatibility is not None and two_hop.compatibility.status == "compatible"
            incompatible = await service.search(ctx, HybridSearchRequest(
                query="笔记本", compatibility_pair=("SKU-CB1", "std:bad")
            ))
            assert incompatible.compatibility is not None
            assert incompatible.compatibility.status == "incompatible"
            unapproved = await service.search(ctx, HybridSearchRequest(
                query="笔记本", compatibility_pair=("SKU-CB2", "std:unapproved")
            ))
            assert unapproved.compatibility is not None
            assert unapproved.compatibility.status == "unknown"
            assert unapproved.compatibility.reason == "evidence_insufficient"
            assert unapproved.compatibility.promises_compatible is False
            calls_before = graph.call_count
            hidden = await service.search(ctx, HybridSearchRequest(
                query="笔记本", compatibility_pair=("SKU-B1", "std:ram")
            ))
            assert graph.call_count == calls_before and hidden.graph_used is False
            assert hidden.compatibility is not None
            assert hidden.compatibility.reason == "reference_not_visible"
            assert hidden.compatibility.promises_compatible is False

            # Stale ES price + absent vector entry: SQL supplement recovers item.
            dropped = await service.search(ctx, HybridSearchRequest(
                query="高刷游戏本", max_price_minor=500000, limit=5
            ))
            assert dropped.graph_used is False
            assert dropped.source.endswith("+sql_supplement") and dropped.supplemented >= 1
            drop_ids = [i.sku_id for i in dropped.items]
            assert "SKU-DROP" in drop_ids
            assert all(i.price_minor <= 500000 for i in dropped.items)
            assert all(i.tenant_id == ctx.tenant_id for i in dropped.items)

            # Graph down: general search unaffected/zero graph; compatibility
            # becomes UNKNOWN/degraded and never promises compatibility.
            bad_graph = Neo4jGraphStore(uri="bolt://127.0.0.1:1", user="neo4j",
                                        password="unused", timeout_sec=0.2)
            try:
                down_service = HybridSearchService(
                    catalog=catalog, es_search=es, embedding_guard=guard,
                    vector_store=store, graph_store=bad_graph,
                    route_timeout_sec=3.0, candidate_limit=50, verify_limit=30, target_limit=5,
                )
                normal_down = await down_service.search(
                    ctx, HybridSearchRequest(query="适合写Python的轻薄笔记本电脑")
                )
                assert normal_down.graph_used is False and bad_graph.call_count == 0
                assert normal_down.compatibility is None
                compat_down = await down_service.search(
                    ctx, HybridSearchRequest(query="笔记本", compatibility_pair=("SKU-CB1", "std:ram"))
                )
                assert compat_down.graph_used is True
                assert compat_down.compatibility is not None
                assert compat_down.compatibility.status == "unknown"
                assert compat_down.compatibility.degraded is True
                assert compat_down.compatibility.reason in {"graph_unavailable", "graph_timeout"}
                assert compat_down.compatibility.promises_compatible is False
                assert compat_down.degraded is True
            finally:
                await bad_graph.close()
    _run(scenario())


class _ToggleES:
    def __init__(self, real, enabled):
        self.real = real
        self.enabled = enabled
    async def ensure_index(self):
        if not self.enabled:
            raise SearchBackendError("injected unavailable")
        return await self.real.ensure_index()
    async def search_skus(self, **kwargs):
        if not self.enabled:
            raise SearchBackendError("injected unavailable")
        return await self.real.search_skus(**kwargs)


class _ToggleGuard:
    def __init__(self, real, enabled):
        self.real = real
        self.enabled = enabled
        self.paused = False
        self.reason = None
    async def embed_query(self, text):
        if not self.enabled:
            self.paused = True
            self.reason = "embedding_unavailable"
            return None
        return await self.real.embed_query(text)
    def note_failure(self, reason):
        self.paused = True
        self.reason = reason


class _ToggleStore:
    def __init__(self, real, enabled):
        self.real = real
        self.enabled = enabled
    async def search(self, **kwargs):
        if not self.enabled:
            raise MilvusUnavailableError("injected unavailable")
        return await self.real.search(**kwargs)


class _ToggleGraph:
    def __init__(self, real, enabled):
        self.real = real
        self.enabled = enabled
        self.calls = 0
    async def check_compatibility(self, context, left, right):
        self.calls += 1
        if not self.enabled:
            raise GraphUnavailableError("injected unavailable")
        return await self.real.check_compatibility(context, left, right)


def test_f05_real_eight_route_states_tenant_and_budget_contract(hybrid_env):
    data = hybrid_env
    async def scenario():
        async with _resources(data) as (factory, catalog, es, guard, store, graph, _settings):
            r1 = await _import_row(factory, data, _product("SKU-CB1", "ThinkPad X1 Carbon 编程轻薄本", "X1 Carbon", 550000))
            r2 = await _import_row(factory, data, _product("SKU-CB2", "联想小新 Pro 14 编程笔记本", "Pro 14", 480000))
            foreign = await _import_row(factory, data, _product("SKU-B1", "ThinkPad X1 Carbon 编程乙店", "X1 Carbon", 400000),
                                        tenant="tenant_b", user="operator_b")
            await _index_both(None, es, store, guard._client, [r1, r2, foreign])
            ctx = _ctx(data, "tenant_a", "operator_a")
            for ref, kind in (("SKU-CB1", "product"), ("std:ram", "standard")):
                await graph.upsert_entity(ctx, ref=ref, kind=kind)
            await graph.upsert_relation(ctx, left_ref="SKU-CB1", right_ref="std:ram",
                                        status="compatible", approved=True)
            for es_on, vec_on, graph_on in itertools.product((True, False), repeat=3):
                toggles = (
                    _ToggleES(es, es_on), _ToggleGuard(guard, vec_on), _ToggleStore(store, vec_on),
                    _ToggleGraph(graph, graph_on),
                )
                service = HybridSearchService(
                    catalog=catalog, es_search=toggles[0], embedding_guard=toggles[1],
                    vector_store=toggles[2], graph_store=toggles[3],
                    route_timeout_sec=3.0, candidate_limit=8, verify_limit=8, target_limit=5,
                )
                normal = await service.search(ctx, HybridSearchRequest(query="编程"))
                tg = toggles[3]
                assert tg.calls == 0 and normal.graph_used is False
                assert normal.compatibility is None
                assert all(i.tenant_id == ctx.tenant_id for i in normal.items)
                assert "SKU-B1" not in [i.sku_id for i in normal.items]
                assert normal.routes[0].available is es_on
                assert normal.routes[1].available is vec_on
                assert normal.degraded is (not (es_on and vec_on))
                assert normal.exhaustive is (es_on and vec_on)
                assert normal.verified_candidates <= 8 and len(normal.items) <= 5
                if es_on and vec_on:
                    assert normal.source == "hybrid"
                elif es_on:
                    assert normal.source == "es_only"
                elif vec_on:
                    assert normal.source == "vector_only"
                else:
                    assert normal.source == "sql_fallback"
                    assert [i.sku_id for i in normal.items] == ["SKU-CB2", "SKU-CB1"]
                compat = await service.search(ctx, HybridSearchRequest(
                    query="编程", compatibility_pair=("SKU-CB1", "std:ram")
                ))
                assert tg.calls == 1
                assert compat.compatibility is not None
                assert all(i.tenant_id == ctx.tenant_id for i in compat.items)
                assert compat.verified_candidates <= 8 and compat.limit <= 5
                if graph_on:
                    assert compat.compatibility.status == "compatible"
                    assert compat.compatibility.promises_compatible is True
                    assert compat.compatibility.degraded is False
                    assert compat.degraded is (not (es_on and vec_on))
                else:
                    assert compat.compatibility.status == "unknown"
                    assert compat.compatibility.reason == "graph_unavailable"
                    assert compat.compatibility.promises_compatible is False
                    assert compat.compatibility.degraded is True
                    assert compat.degraded is True
    _run(scenario())
