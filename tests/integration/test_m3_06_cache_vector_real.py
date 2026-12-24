from __future__ import annotations

import asyncio
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_m0_05_redis_cache import ToggleRedisProxy
from tests.integration.test_m2_02_outbox_kafka import (
    _ctx,
    _drop_database,
    _prepare_outbox_database,
    _run,
    ROOT,
)
from tests.integration.test_m2_03_workers import _event
from tests.integration.test_m2_04_product_static_cache import _admin_exec, _admin_query
from app.commerce import CatalogService, build_product_input
from app.core.config import Settings
from app.infrastructure.cache import AsyncRedisCache
from app.rag import (
    EmbeddingGuard,
    EmbeddingUnavailableError,
    HybridSearchRequest,
    HybridSearchService,
    MilvusVectorStore,
    QueryVectorCache,
    RemoteEmbeddingClient,
)
from app.search import (
    ElasticProductSearch,
    ScopeVersionTracker,
    SearchCandidateCache,
)
from app.workers import jobs as worker_jobs
from app.workers.consumer import EventInboxService
from app.workers.celery_app import create_celery

ROOT_DIR = Path(__file__).resolve().parents[2]
MODEL_PATH = ROOT_DIR / "embedding" / "bge-m3"
HOST = "127.0.0.1"
REDIS_PORT = 16379


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def gpu_model_service():
    port = _free_port()
    log_path = Path(tempfile.mkstemp(prefix="cm-m306-bge-", suffix=".log")[1])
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
                    response = sync.get(f"http://127.0.0.1:{port}/health")
                    if response.status_code == 200 and response.json().get("loaded") and response.json().get("cuda"):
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
def real_env(isolated_test_env: dict[str, str], gpu_model_service: int):
    db_name = f"cmh_m306_{secrets.token_hex(4)}"
    data = _run(_prepare_outbox_database(isolated_test_env, db_name))
    data.update({
        "env": isolated_test_env,
        "db_name": db_name,
        "gpu_port": gpu_model_service,
        "es_index": f"cm-test-m306-{secrets.token_hex(4)}",
        "collection": f"cm_test_m306_vectors_{secrets.token_hex(4)}",
    })
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


def _settings(data: dict, *, cache_port: int = REDIS_PORT,
              index_real_targets: bool = False, **overrides) -> Settings:
    env = data["env"]
    values = dict(
        app_env="test", pg_host=HOST, pg_port=15432, postgres_db=data["db_name"],
        pg_app_password=env["PG_APP_PASSWORD"],
        job_runner_db_password=env["JOB_RUNNER_DB_PASSWORD"],
        job_lease_seconds=1.0, job_retry_backoff_sec=0.2,
        celery_broker_url=f"redis://:{env['CACHE_PASSWORD']}@{HOST}:{REDIS_PORT}/2",
        es_url="http://127.0.0.1:19200", es_app_user="cm_search",
        es_app_password=env["ES_APP_PASSWORD"], search_index=data["es_index"],
        search_timeout_sec=3.0, search_max_candidates=30, search_max_results=5,
        milvus_uri="http://127.0.0.1:19530", milvus_collection=data["collection"],
        milvus_timeout_sec=3.0,
        embed_service_url=f"http://127.0.0.1:{data['gpu_port']}",
        embed_timeout_sec=10.0, embed_batch=8, embed_max_length=512,
        cache_host=HOST, cache_port=cache_port, cache_db=0,
        cache_password=env["CACHE_PASSWORD"],
        cache_connect_timeout_sec=0.4, cache_socket_timeout_sec=0.4,
        cache_pool_max_connections=8, cache_operation_queue_timeout_sec=0.5,
        cache_circuit_failure_threshold=3,
        cache_circuit_recovery_timeout_sec=1.2,
        cache_circuit_half_open_max_calls=1,
        cache_fallback_max_concurrency=2,
        cache_fallback_queue_timeout_sec=0.5,
        retrieval_route_timeout_sec=5.0, retrieval_candidate_limit=50,
        retrieval_verify_limit=30, retrieval_target_limit=5,
        knowledge_target_limit=5, knowledge_verify_limit=30,
        search_candidate_cache_ttl_sec=180,
        search_vector_cache_max_sessions=256,
        search_vector_cache_ttl_sec=600,
        index_real_targets=index_real_targets,
    )
    values.update(overrides)
    return Settings(**values)


class _CountingGuard:
    def __init__(self, real):
        self.real = real
        self.calls = 0
        self.probe_calls = 0

    @property
    def paused(self):
        return self.real.paused

    @property
    def reason(self):
        return self.real.reason

    async def embed_query(self, query):
        self.calls += 1
        return await self.real.embed_query(query)

    async def embed_documents(self, items):
        return await self.real.embed_documents(items)

    def note_failure(self, reason):
        self.real.note_failure(reason)

    async def probe_and_resume(self, sample_text="查询恢复探测"):
        self.probe_calls += 1
        return await self.real.probe_and_resume(sample_text)


class _CountingCatalog:
    def __init__(self, real):
        self.real = real
        self.authorized = 0
        self.fetch_calls = 0
        self.sql_calls = 0

    async def authorize_search(self, context):
        self.authorized += 1
        return await self.real.authorize_search(context)

    async def fetch_search_candidates(self, context, sku_ids):
        self.fetch_calls += 1
        return await self.real.fetch_search_candidates(context, sku_ids)

    async def search_products(self, context, **kwargs):
        self.sql_calls += 1
        return await self.real.search_products(context, **kwargs)


class _CountingStore:
    def __init__(self, real):
        self.real = real
        self.calls = 0

    async def search(self, **kwargs):
        self.calls += 1
        return await self.real.search(**kwargs)


@asynccontextmanager
async def _stack(data, *, cache_port: int = REDIS_PORT, use_vector_cache=True,
                 use_candidate_cache=True, guard_override=None,
                 catalog_override=None, store_override=None):
    settings = _settings(data, cache_port=cache_port)
    engine = create_async_engine(settings.sqlalchemy_url(), pool_size=4, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    catalog = catalog_override or CatalogService(factory)
    es = ElasticProductSearch.from_settings(settings)
    embed_client = RemoteEmbeddingClient.from_settings(settings)
    guard = guard_override or EmbeddingGuard(embed_client, batch_size=8, probe_timeout_sec=5.0)
    store = store_override or MilvusVectorStore.from_settings(settings)
    redis_cache = AsyncRedisCache.from_settings(settings)
    candidate_cache = (
        SearchCandidateCache(redis_cache, env=settings.app_env, ttl_seconds=180)
        if use_candidate_cache else None
    )
    readiness = ScopeVersionTracker(factory) if use_candidate_cache else None
    vector_cache = (
        QueryVectorCache(max_sessions=256, ttl_seconds=600)
        if use_vector_cache else None
    )
    service = HybridSearchService(
        catalog=catalog, es_search=es, embedding_guard=guard, vector_store=store,
        route_timeout_sec=settings.retrieval_route_timeout_sec,
        candidate_limit=settings.retrieval_candidate_limit,
        verify_limit=settings.retrieval_verify_limit,
        target_limit=settings.retrieval_target_limit,
        vector_cache=vector_cache, candidate_cache=candidate_cache,
        readiness=readiness, embedding_model=settings.embed_model,
        index_name=settings.search_index, vector_collection=settings.milvus_collection,
    )
    try:
        await es.delete_index()
        await es.ensure_index()
        await store.ensure_collection()
        yield SimpleStack(
            settings=settings, factory=factory, catalog=catalog, es=es,
            embed_client=embed_client, guard=guard, store=store,
            candidate_cache=candidate_cache, vector_cache=vector_cache,
            readiness=readiness, service=service, redis_cache=redis_cache,
        )
    finally:
        try:
            await store.drop_collection()
        except Exception:
            pass
        try:
            await store.close()
        except Exception:
            pass
        await es.delete_index()
        await es.aclose()
        await embed_client.aclose()
        await redis_cache.aclose()
        await engine.dispose()


class SimpleStack:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


def _row(sku, *, title=None, price=900000, stock=5, category="laptop",
         attributes=None):
    return build_product_input(
        sku_id=sku, title=title or f"轻薄本 {sku}", category=category,
        price_minor=price, currency="CNY", memory_gb=16,
        attributes=attributes if attributes is not None else {"model": sku},
        stock_qty=stock, status="active",
    )


async def _import(factory, data, row, *, tenant="tenant_a", user="operator_a"):
    ctx = _ctx(data, tenant, user)
    catalog = CatalogService(factory)
    await catalog.import_products(ctx, [row])
    return await catalog.get_product(ctx, row.sku_id)


async def _seed_succeeded_jobs(data, sku, version, targets=("search_docs", "milvus_vectors")):
    for target in targets:
        await _admin_exec(
            data,
            "INSERT INTO workers.jobs (tenant_id, entity_type, entity_id, source_version, "
            "target, operation, status, execution_version, attempts, max_attempts) "
            "VALUES (:t, 'product', :e, :v, :target, 'upsert', 'succeeded', 1, 1, 3) "
            "ON CONFLICT DO NOTHING",
            {"t": data["tenant_a"], "e": sku, "v": version, "target": target},
        )


async def _index_records(es, store, embed_client, records):
    records = list(records)
    if not records:
        return
    texts = [
        f"{r.title} {r.attributes.get('model', '')}".strip() for r in records
    ]
    embedded = []
    for offset in range(0, len(texts), 8):
        batch = await embed_client.embed(
            texts[offset:offset + 8], batch_size=min(8, len(texts) - offset)
        )
        embedded.extend(batch.vectors)
    for record, vector in zip(records, embedded):
        await es.index_product(record)
        await store.upsert_product(
            tenant_id=str(record.tenant_id), sku_id=record.sku_id,
            version=record.version, vector=vector, content=record.title,
        )


async def _enqueue(factory, event_type, sku, version, tenant, payload):
    event = {
        "schema_version": 1, "event_id": str(uuid4()), "event_type": event_type,
        "tenant_id": str(tenant), "entity_type": "product", "entity_id": sku,
        "source_version": version, "occurred_at": "2026-12-24T00:00:00+00:00",
        "payload": payload,
    }
    return await EventInboxService(factory, dispatch=None).handle(event)


async def _job_targets(data, sku, version):
    rows = await _admin_query(
        data["env"], data["db_name"],
        "SELECT target, status FROM workers.jobs WHERE entity_id = :e "
        "AND source_version = :v ORDER BY target",
        {"e": sku, "v": version},
    )
    return [(row[0], row[1]) for row in rows]


def _req(query="编程轻薄本", *, max_price=None, session_id=None,
         category="laptop", region=None, sensitive=False, limit=5,
         compatibility_pair=None):
    return HybridSearchRequest(
        query=query, category=category, max_price_minor=max_price,
        session_id=session_id, region=region, sensitive=sensitive,
        limit=limit, compatibility_pair=compatibility_pair,
    )


def _make_service(stack, *, guard=None, catalog=None, store=None):
    return HybridSearchService(
        catalog=catalog or stack.catalog, es_search=stack.es,
        embedding_guard=guard or stack.guard,
        vector_store=store or stack.store,
        route_timeout_sec=stack.settings.retrieval_route_timeout_sec,
        candidate_limit=50, verify_limit=30, target_limit=5,
        vector_cache=stack.vector_cache, candidate_cache=stack.candidate_cache,
        readiness=stack.readiness,
        embedding_model=stack.settings.embed_model,
        index_name=stack.settings.search_index,
        vector_collection=stack.settings.milvus_collection,
    )


def _raw_redis(data):
    return Redis(
        host=HOST, port=REDIS_PORT, password=data["env"]["CACHE_PASSWORD"],
        decode_responses=True, socket_connect_timeout=2, socket_timeout=2,
    )


def test_a08_real_vector_reuse_candidate_cache_and_authorization(real_env):
    data = real_env

    async def scenario():
        async with _stack(data) as stack:
            ctx = _ctx(data, "tenant_a", "operator_a")
            r1 = await _import(stack.factory, data, _row("SKU-M1", title="编程轻薄本 旗舰款", price=600000))
            r2 = await _import(stack.factory, data, _row("SKU-M2", title="编程轻薄本 性价比款", price=450000))
            await _seed_succeeded_jobs(data, "SKU-M1", 1)
            await _seed_succeeded_jobs(data, "SKU-M2", 1)
            await _index_records(stack.es, stack.store, stack.embed_client, [r1, r2])
            snap = await stack.readiness.read_snapshot(ctx, "laptop")
            assert snap.ready is True and snap.catalog_version == 2
            assert snap.contiguous == {"search_docs": 2, "milvus_vectors": 2}

            counting_guard = _CountingGuard(stack.guard)
            service = _make_service(stack, guard=counting_guard)
            first = await service.search(ctx, _req(max_price=600000, session_id="a08-s1"))
            assert first.cache_status == "MISS" and first.vector_cache_status == "MISS"
            assert {"SKU-M1", "SKU-M2"} <= {item.sku_id for item in first.items}
            assert counting_guard.calls == 1
            assert stack.candidate_cache.stats.misses == 1
            assert stack.candidate_cache.stats.loads == 1

            # Same semantic query, changed budget: same vector reused, re-recalled.
            second = await service.search(ctx, _req(max_price=500000, session_id="a08-s1"))
            assert second.cache_status == "MISS" and second.vector_cache_status == "HIT"
            assert [item.sku_id for item in second.items] == ["SKU-M2"]
            assert counting_guard.calls == 1
            assert stack.candidate_cache.stats.loads == 2
            assert stack.vector_cache.snapshot()["hit"] == 1

            # Identical request hits the shared candidate cache without re-embedding.
            third = await service.search(ctx, _req(max_price=500000, session_id="a08-s1"))
            assert third.cache_status == "HIT"
            assert [item.sku_id for item in third.items] == ["SKU-M2"]
            assert counting_guard.calls == 1
            assert stack.candidate_cache.stats.hits == 1

            # Sensitive query bypasses both vector and candidate caches.
            sensitive = await service.search(ctx, _req(
                max_price=500000, session_id="a08-s1", sensitive=True
            ))
            assert sensitive.cache_status == "BYPASS"
            assert sensitive.vector_cache_status == "BYPASS"
            assert counting_guard.calls == 2
            assert stack.vector_cache.snapshot()["bypass"] >= 1

            # Revocation is checked against the primary DB before any cache hit.
            await _admin_exec(
                data,
                "DELETE FROM iam.memberships WHERE tenant_id = :t AND user_id = :u",
                {"t": data["tenant_a"], "u": data["operator_a"]},
            )
            from app.commerce import CatalogAccessDeniedError

            with pytest.raises(CatalogAccessDeniedError):
                await service.search(ctx, _req(max_price=500000, session_id="a08-s1"))
            assert counting_guard.calls == 2

    _run(scenario())


def test_f07_real_candidate_cache_redis_disconnect_bounded_and_recovery(real_env):
    data = real_env

    async def scenario():
        proxy = ToggleRedisProxy(HOST, REDIS_PORT)
        await proxy.start()
        raw = _raw_redis(data)
        try:
            async with _stack(data, cache_port=proxy.port) as stack:
                ctx = _ctx(data, "tenant_a", "operator_a")
                record = await _import(
                    stack.factory, data,
                    _row("SKU-F07", title="编程轻薄本 韧性款", price=450000),
                )
                await _seed_succeeded_jobs(data, "SKU-F07", 1)
                await _index_records(stack.es, stack.store, stack.embed_client, [record])
                counting_catalog = _CountingCatalog(stack.catalog)
                counting_guard = _CountingGuard(stack.guard)
                counting_store = _CountingStore(stack.store)
                service = _make_service(
                    stack, catalog=counting_catalog, guard=counting_guard,
                    store=counting_store,
                )
                req = _req("编程轻薄本 韧性款", max_price=500000, session_id="f07")
                baseline = await service.search(ctx, req)
                assert baseline.cache_status == "MISS"
                hit = await service.search(ctx, req)
                assert hit.cache_status == "HIT"
                assert counting_guard.calls == 1

                await proxy.disconnect()
                auth_before = counting_catalog.authorized
                loads_before = stack.candidate_cache.stats.loads
                store_calls_before = counting_store.calls
                bad_req = _req("编程轻薄本 韧性款", max_price=480000, session_id="f07")
                results = await asyncio.gather(
                    *(service.search(ctx, bad_req) for _ in range(8))
                )
                assert all([i.sku_id for i in r.items] == ["SKU-F07"] for r in results)
                # Every request rechecked membership on the primary source.
                assert counting_catalog.authorized == auth_before + 8
                # Same-key concurrent origin loads are coalesced to one.
                assert stack.candidate_cache.stats.loads == loads_before + 1
                assert stack.candidate_cache.stats.coalesced >= 1
                assert counting_store.calls <= store_calls_before + 1
                assert (
                    stack.candidate_cache.stats.errors
                    + stack.candidate_cache.stats.bypasses
                ) >= 1

                proxy.restore()
                await asyncio.sleep(1.4)
                warm_req = _req("编程轻薄本 韧性款", max_price=470000, session_id="f07")
                warm1 = await service.search(ctx, warm_req)
                assert warm1.items and warm1.items[0].sku_id == "SKU-F07"
                warm2 = await service.search(ctx, warm_req)
                assert warm2.cache_status == "HIT"
                hits_before = stack.candidate_cache.stats.hits
                warm3 = await service.search(ctx, warm_req)
                assert warm3.cache_status == "HIT"
                assert stack.candidate_cache.stats.hits == hits_before + 1
                keys = [
                    key
                    async for key in raw.scan_iter(match="cm:v1:test:*:search_candidates:*")
                ]
                assert len(keys) >= 1
                for key in keys:
                    ttl = await raw.ttl(key)
                    assert 0 < ttl <= 180
        finally:
            await raw.aclose()
            await proxy.aclose()

    _run(scenario())


def test_a19_real_version_gap_sql_supplement_release_and_cache_warmup(real_env):
    data = real_env
    env, db = data["env"], data["db_name"]

    async def scenario():
        async with _stack(data) as stack:
            ctx = _ctx(data, "tenant_a", "operator_a")
            rows = [
                _row(f"SKU-{i:02d}", title=f"轻薄本 {i:02d}", price=900000)
                for i in range(1, 11)
            ]
            rows.append(_row("SKU-11", title="轻薄本 11 补查款", price=480000))
            rows.append(_row("SKU-12", title="轻薄本 12 降价款", price=900000))
            await stack.catalog.import_products(ctx, rows)
            skus = [row.sku_id for row in rows]
            records = await stack.catalog.fetch_search_candidates(ctx, skus)
            for i in range(1, 13):
                await _seed_succeeded_jobs(data, f"SKU-{i:02d}", 1)
            # Simulate stale/missing index entries: SKU-11 is absent, SKU-12 is
            # still indexed with the pre-drop high price.
            await _index_records(
                stack.es, stack.store, stack.embed_client,
                [records[f"SKU-{i:02d}"] for i in list(range(1, 11)) + [12]],
            )
            # Price drop on SKU-12 -> scope version 13 (search_docs only).
            updated = await _import(
                stack.factory, data,
                _row("SKU-12", title="轻薄本 12 降价款", price=450000),
            )
            assert updated.version == 2 and updated.price_minor == 450000
            enqueued13 = await _enqueue(
                stack.factory, "product.updated", "SKU-12", 2, data["tenant_a"],
                {"sku_id": "SKU-12", "version": 2, "changed_fields": ["price_minor"]},
            )
            assert enqueued13["jobs_created"] == 1
            assert await _job_targets(data, "SKU-12", 2) == [("search_docs", "pending")]

            # New product in the same category -> scope version 14 requiring both
            # targets; its real Worker jobs complete before the stuck version 13.
            await _import(
                stack.factory, data,
                _row("SKU-14", title="轻薄本 14 新款", price=470000),
            )
            enqueued14 = await _enqueue(
                stack.factory, "product.updated", "SKU-14", 1, data["tenant_a"],
                {"sku_id": "SKU-14", "version": 1, "changed_fields": ["created"]},
            )
            assert enqueued14["jobs_created"] == 2
            job14 = await _admin_query(
                env, db,
                "SELECT id FROM workers.jobs WHERE entity_id = 'SKU-14' ORDER BY id",
            )
            real_settings = _settings(data, index_real_targets=True)
            for (job_id,) in job14:
                outcome = await worker_jobs.run_job_id(real_settings, int(job_id))
                assert outcome["status"] == "succeeded", outcome
            assert await _job_targets(data, "SKU-14", 1) == [
                ("milvus_vectors", "succeeded"), ("search_docs", "succeeded")
            ]

            snap = await stack.readiness.read_snapshot(ctx, "laptop")
            assert snap.catalog_version == 14 and snap.ready is False
            assert snap.contiguous["search_docs"] == 12
            assert snap.contiguous["milvus_vectors"] == 14

            req = _req("轻薄本", max_price=500000, session_id="a19")
            raw = _raw_redis(data)
            try:
                gap = await stack.service.search(ctx, req)
                assert gap.cache_status == "BYPASS"
                assert gap.coverage_complete is False
                assert gap.catalog_version == 14
                assert gap.supplemented >= 1
                assert any(i.sku_id == "SKU-12" and i.price_minor == 450000 for i in gap.items)
                assert any(i.sku_id == "SKU-11" for i in gap.items)
                assert any(i.sku_id == "SKU-14" for i in gap.items)
                assert all(i.price_minor <= 500000 for i in gap.items)
                assert stack.candidate_cache.stats.loads == 0
                assert stack.candidate_cache.stats.misses == 0
                gap_keys = [
                    key
                    async for key in raw.scan_iter(
                        match=f"cm:v1:test:{data['tenant_a']}:search_candidates:*"
                    )
                ]
                assert gap_keys == []

                # Release the stuck version 13 search job (real target write).
                job13 = await _admin_query(
                    env, db,
                    "SELECT id FROM workers.jobs WHERE entity_id = 'SKU-12' "
                    "AND source_version = 2 AND target = 'search_docs'",
                )
                assert len(job13) == 1
                outcome13 = await worker_jobs.run_job_id(real_settings, int(job13[0][0]))
                assert outcome13["status"] == "succeeded", outcome13
                assert await _job_targets(data, "SKU-12", 2) == [("search_docs", "succeeded")]
                es_doc = await stack.es.fetch_product_document(
                    tenant_id=str(data["tenant_a"]), sku_id="SKU-12"
                )
                assert es_doc is not None and es_doc["version"] == 2
                assert es_doc["price_minor"] == 450000

                snap2 = await stack.readiness.read_snapshot(ctx, "laptop")
                assert snap2.ready is True
                assert snap2.contiguous == {"search_docs": 14, "milvus_vectors": 14}

                first_ready = await stack.service.search(ctx, req)
                assert first_ready.cache_status == "MISS"
                assert first_ready.coverage_complete is True
                assert any(i.sku_id == "SKU-12" and i.price_minor == 450000 for i in first_ready.items)
                assert stack.candidate_cache.stats.loads == 1
                second_ready = await stack.service.search(ctx, req)
                assert second_ready.cache_status == "HIT"
                assert [i.sku_id for i in second_ready.items] == [
                    i.sku_id for i in first_ready.items
                ]
                assert stack.candidate_cache.stats.hits == 1
                ready_keys = [
                    key
                    async for key in raw.scan_iter(
                        match=f"cm:v1:test:{data['tenant_a']}:search_candidates:*"
                    )
                ]
                assert len(ready_keys) == 1
                ttl = await raw.ttl(ready_keys[0])
                assert 0 < ttl <= 180
                third = await stack.service.search(ctx, req)
                assert third.cache_status == "HIT"
                assert stack.candidate_cache.stats.hits == 2
            finally:
                await raw.aclose()

    _run(scenario())


def test_f04_real_retrieval_embedding_interruption_pause_probe_and_vector_reuse(real_env):
    data = real_env

    class _ToggleEmbedClient:
        def __init__(self, real):
            self.real = real
            self.fail = [True, False]
            self.calls = 0

        async def embed(self, texts, *, batch_size=None, max_length=None, timeout=None):
            self.calls += 1
            if self.fail and self.fail.pop(0):
                raise EmbeddingUnavailableError("embedding_oom")
            return await self.real.embed(
                texts, batch_size=batch_size, max_length=max_length, timeout=timeout
            )

        async def aclose(self):
            return None

    async def scenario():
        async with _stack(data, use_candidate_cache=False) as stack:
            ctx = _ctx(data, "tenant_a", "operator_a")
            record = await _import(
                stack.factory, data,
                _row("SKU-F04", title="编程轻薄本 恢复款", price=450000),
            )
            await _seed_succeeded_jobs(data, "SKU-F04", 1)
            await _index_records(stack.es, stack.store, stack.embed_client, [record])
            toggle = _ToggleEmbedClient(stack.embed_client)
            guard = EmbeddingGuard(toggle, batch_size=8, probe_timeout_sec=5.0)
            counting_store = _CountingStore(stack.store)
            service = _make_service(
                stack, guard=guard, store=counting_store,
            )
            req = _req("编程轻薄本 恢复款", max_price=500000, session_id="f04")
            first = await service.search(ctx, req)
            assert first.routes[1].available is False
            assert first.degraded is True and first.source == "es_only"
            assert first.vector_cache_status == "MISS"
            assert guard.paused is True
            assert counting_store.calls == 0 and toggle.calls == 1

            # While paused, embedding is skipped without any new model request.
            second = await service.search(ctx, req)
            assert second.routes[1].available is False
            assert toggle.calls == 1 and counting_store.calls == 0

            assert await guard.probe_and_resume() is True
            assert guard.paused is False
            third = await service.search(ctx, req)
            assert third.routes[1].available is True
            assert third.source.startswith("hybrid")
            assert third.vector_cache_status == "MISS"
            assert counting_store.calls == 1 and toggle.calls == 3
            fourth = await service.search(ctx, req)
            assert fourth.vector_cache_status == "HIT"
            assert counting_store.calls == 2 and toggle.calls == 3

    _run(scenario())


def test_a23_real_dual_target_worker_crash_recovery_and_old_retry(real_env):
    data = real_env
    env, db = data["env"], data["db_name"]

    def worker_env(**extra: str):
        result = os.environ.copy()
        result.update({
            "PYTHONPATH": str(ROOT / "backend"),
            "PG_HOST": HOST, "PG_PORT": "15432", "POSTGRES_DB": db,
            "PG_USER": "cm_app", "PG_APP_PASSWORD": env["PG_APP_PASSWORD"],
            "JOB_RUNNER_DB_USER": "cm_job_runner",
            "JOB_RUNNER_DB_PASSWORD": env["JOB_RUNNER_DB_PASSWORD"],
            "CELERY_BROKER_URL": f"redis://:{env['CACHE_PASSWORD']}@{HOST}:{REDIS_PORT}/2",
            "CELERY_TASK_ALWAYS_EAGER": "false",
            "JOB_LEASE_SECONDS": "1", "JOB_RETRY_BACKOFF_SEC": "0.2",
            "MODEL_MODE": "fixture", "ALLOW_PAID_LLM": "0",
            "INDEX_REAL_TARGETS": "1",
            "ES_URL": "http://127.0.0.1:19200", "ES_APP_USER": "cm_search",
            "ES_APP_PASSWORD": env["ES_APP_PASSWORD"],
            "SEARCH_INDEX": data["es_index"], "SEARCH_TIMEOUT_SEC": "5",
            "MILVUS_URI": "http://127.0.0.1:19530",
            "MILVUS_COLLECTION": data["collection"],
            "MILVUS_TIMEOUT_SEC": "5",
            "EMBED_SERVICE_URL": f"http://127.0.0.1:{data['gpu_port']}",
            "EMBED_TIMEOUT_SEC": "10", "EMBED_MODEL": "BAAI/bge-m3",
        })
        result.update(extra)
        return result

    def launch_worker(**extra: str):
        return subprocess.Popen(
            [sys.executable, "-m", "celery", "-A", "app.workers.celery_app:celery_app",
             "worker", "--pool=solo", "-c", "1", "-Q", "commercemind.jobs",
             "--loglevel=INFO", "--without-gossip", "--without-mingle",
             "--without-heartbeat"],
            cwd=str(ROOT / "backend"), env=worker_env(**extra),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    def stop_worker(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    async def scenario():
        async with _stack(data) as stack:
            ctx = _ctx(data, "tenant_a", "operator_a")
            settings = stack.settings
            first = await _import(
                stack.factory, data,
                _row("SKU-A23", title="ThinkPad X1 Carbon 一代", price=550000,
                     attributes={"model": "X1 Carbon"}),
            )
            await _enqueue(
                stack.factory, "product.updated", "SKU-A23", 1, data["tenant_a"],
                {"sku_id": "SKU-A23", "version": 1, "changed_fields": ["created"]},
            )
            jobs_v1 = await _admin_query(
                env, db,
                "SELECT id, target FROM workers.jobs WHERE entity_id = 'SKU-A23' "
                "AND source_version = 1 ORDER BY id",
            )
            assert [row[1] for row in jobs_v1] == ["search_docs", "milvus_vectors"]
            search_job_v1 = int(jobs_v1[0][0])

            app = create_celery(settings)
            crashing = launch_worker(CMH_TEST_CRASH_AFTER_WRITE="1")
            try:
                app.send_task("commercemind.run_job", args=[search_job_v1])
                deadline = time.time() + 45
                while time.time() < deadline:
                    if crashing.poll() == 91:
                        break
                    if crashing.poll() is not None:
                        break
                    time.sleep(0.25)
                output = crashing.stdout.read() if crashing.stdout else ""
                assert crashing.poll() == 91, f"worker did not crash after real write: {output[-2000:]}"
            finally:
                stop_worker(crashing)

            es_v1 = await stack.es.fetch_product_document(
                tenant_id=str(data["tenant_a"]), sku_id="SKU-A23"
            )
            assert es_v1 is not None and es_v1["version"] == 1
            assert await stack.store.list_product_vectors(
                tenant_id=str(data["tenant_a"]), sku_id="SKU-A23"
            ) == []
            jobs_after_crash = await _admin_query(
                env, db,
                "SELECT target, status, attempts FROM workers.jobs "
                "WHERE entity_id = 'SKU-A23' AND source_version = 1 ORDER BY target",
            )
            assert dict((r[0], (r[1], r[2])) for r in jobs_after_crash) == {
                "milvus_vectors": ("pending", 0),
                "search_docs": ("running", 1),
            }

            # New version while the worker is dead: title changes -> both targets.
            await _import(
                stack.factory, data,
                _row("SKU-A23", title="ThinkPad X1 Carbon 二代", price=550000,
                     attributes={"model": "X1 Carbon"}),
            )
            enqueued_v2 = await _enqueue(
                stack.factory, "product.updated", "SKU-A23", 2, data["tenant_a"],
                {"sku_id": "SKU-A23", "version": 2, "changed_fields": ["title"]},
            )
            assert enqueued_v2["jobs_created"] == 2
            time.sleep(1.2)

            worker = launch_worker()
            try:
                async def recover():
                    engine = create_async_engine(
                        settings.job_runner_sqlalchemy_url(), pool_size=1, max_overflow=0
                    )
                    try:
                        factory = async_sessionmaker(engine, expire_on_commit=False)
                        return await worker_jobs.scan_jobs(factory)
                    finally:
                        await engine.dispose()

                for job_id in await recover():
                    app.send_task("commercemind.run_job", args=[int(job_id)])
                deadline = time.time() + 60
                statuses = {}
                while time.time() < deadline:
                    rows = await _admin_query(
                        env, db,
                        "SELECT status, count(*) FROM workers.jobs GROUP BY status",
                    )
                    statuses = {row[0]: row[1] for row in rows}
                    if (
                        statuses.get("pending", 0) == 0
                        and statuses.get("running", 0) == 0
                        and statuses.get("failed", 0) == 0
                    ):
                        break
                    time.sleep(0.3)
                assert statuses.get("pending", 0) == 0, statuses
                assert statuses.get("running", 0) == 0, statuses
                assert statuses.get("failed", 0) == 0, statuses

                final_jobs = await _admin_query(
                    env, db,
                    "SELECT source_version, target, status, last_error FROM workers.jobs "
                    "WHERE entity_id = 'SKU-A23' ORDER BY source_version, target",
                )
                v2_jobs = [row for row in final_jobs if row[0] == 2]
                v1_jobs = [row for row in final_jobs if row[0] == 1]
                assert len(v2_jobs) == 2 and all(row[2] == "succeeded" for row in v2_jobs)
                assert len(v1_jobs) == 2
                assert all(row[2] == "dead" and row[3] == "StaleVersion" for row in v1_jobs)

                es_v2 = await stack.es.fetch_product_document(
                    tenant_id=str(data["tenant_a"]), sku_id="SKU-A23"
                )
                assert es_v2 is not None and es_v2["version"] == 2
                assert es_v2["title"] == "ThinkPad X1 Carbon 二代"
                vector_v2 = await stack.store.fetch_vector(
                    tenant_id=str(data["tenant_a"]), sku_id="SKU-A23", version=2
                )
                assert vector_v2 is not None and vector_v2["version"] == 2
                assert await stack.store.fetch_vector(
                    tenant_id=str(data["tenant_a"]), sku_id="SKU-A23", version=1
                ) is None
                search = await stack.es.search_products(
                    stack.catalog, ctx, query="ThinkPad X1 Carbon 二代", limit=5
                )
                assert [item.sku_id for item in search.items] == ["SKU-A23"]
                assert search.items[0].version == 2

                # Replay a dead old version job: stale retry cannot overwrite v2.
                dead_id = int(
                    (await _admin_query(
                        env, db,
                        "SELECT id FROM workers.jobs WHERE entity_id = 'SKU-A23' "
                        "AND source_version = 1 AND target = 'search_docs' LIMIT 1",
                    ))[0][0]
                )
                async def replay():
                    engine = create_async_engine(
                        settings.job_runner_sqlalchemy_url(), pool_size=1, max_overflow=0
                    )
                    try:
                        factory = async_sessionmaker(engine, expire_on_commit=False)
                        from uuid import UUID
                        return await worker_jobs.replay_dead_job(
                            factory, job_id=dead_id, tenant_id=UUID(data["tenant_a"])
                        )
                    finally:
                        await engine.dispose()

                assert await replay() is True
                app.send_task("commercemind.run_job", args=[dead_id])
                deadline = time.time() + 20
                while time.time() < deadline:
                    row = await _admin_query(
                        env, db,
                        "SELECT status, last_error FROM workers.jobs WHERE id = :id",
                        {"id": dead_id},
                    )
                    if row[0][0] in {"dead", "succeeded"}:
                        break
                    time.sleep(0.2)
                assert row[0][0] == "dead" and row[0][1] == "StaleVersion"
                es_final = await stack.es.fetch_product_document(
                    tenant_id=str(data["tenant_a"]), sku_id="SKU-A23"
                )
                assert es_final is not None and es_final["version"] == 2
                vector_final = await stack.store.fetch_vector(
                    tenant_id=str(data["tenant_a"]), sku_id="SKU-A23", version=2
                )
                assert vector_final is not None and vector_final["version"] == 2
                snap = await ScopeVersionTracker(stack.factory).read_snapshot(ctx, "laptop")
                assert snap.ready is True and snap.catalog_version == 2
                assert snap.contiguous == {"search_docs": 2, "milvus_vectors": 2}
            finally:
                stop_worker(worker)

    _run(scenario())
