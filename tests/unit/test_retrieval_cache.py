from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.commerce.catalog import CatalogAccessDeniedError, ProductRecord
from app.iam.tenant import TenantContext
from app.infrastructure.cache import AsyncRedisCache
from app.rag import (
    EmbeddingGuard,
    EmbeddingUnavailableError,
    HybridSearchRequest,
    HybridSearchService,
    QueryVectorCache,
    is_sensitive_query,
    query_fingerprint,
)
from app.rag.milvus import MilvusUnavailableError
from app.search import (
    ScopeSnapshot,
    SearchCandidateCache,
    build_candidate_cache_key,
    scope_for_category,
    validate_candidate_payload,
)
from app.search.elastic import SearchBackendError
from app.workers.jobs import target_for_event


def _run(coro):
    return asyncio.run(coro)


def _vec(dim: int = 1024, first: float = 1.0) -> list[float]:
    return [first] + [0.0] * (dim - 1)


def _record(tenant, sku, title, *, price=500000, memory=16, stock=5,
            status="active", category="laptop", version=1, model="M1"):
    now = datetime.now(timezone.utc)
    return ProductRecord(
        tenant_id=tenant, sku_id=sku, title=title, category=category,
        price_minor=price, currency="CNY", memory_gb=memory,
        attributes={"model": model}, status=status, version=version,
        stock_qty=stock, in_stock=status == "active" and stock > 0,
        created_at=now, updated_at=now,
    )


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key):
        if isinstance(self.data.get(key), str):
            return self.data[key]
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        self.data[key] = value
        self.ttls[key] = ex
        return True

    async def ping(self):
        return True

    async def aclose(self):
        return None


class _FakeCatalog:
    def __init__(self, records, tenant_id, role="operator"):
        self.records = {r.sku_id: r for r in records}
        self.tenant_id = tenant_id
        self.role = role
        self.authorized = 0
        self.allow = True
        self.sql_calls = 0

    async def authorize_search(self, context):
        self.authorized += 1
        if not self.allow:
            raise CatalogAccessDeniedError("revoked")
        return self.role

    async def fetch_search_candidates(self, context, sku_ids):
        if not self.allow:
            raise CatalogAccessDeniedError("revoked")
        return {
            sku: self.records[sku]
            for sku in sku_ids
            if sku in self.records and self.records[sku].tenant_id == self.tenant_id
        }

    async def search_products(self, context, *, query=None, exact_model=None,
                              category=None, max_price_minor=None, memory_min_gb=None,
                              in_stock_only=True, limit=20):
        self.sql_calls += 1
        out = []
        for record in sorted(self.records.values(), key=lambda r: (r.price_minor, r.sku_id)):
            if record.tenant_id != self.tenant_id or record.status != "active":
                continue
            if query and query.lower() not in record.title.lower():
                continue
            if category is not None and record.category != category:
                continue
            if max_price_minor is not None and record.price_minor > max_price_minor:
                continue
            if memory_min_gb is not None and (record.memory_gb or 0) < memory_min_gb:
                continue
            if in_stock_only and not record.in_stock:
                continue
            out.append(record)
        return out[:limit]


class _FakeES:
    def __init__(self, skus=None, error=None):
        self.skus = list(skus or [])
        self.error = error
        self.calls = 0

    async def ensure_index(self):
        return False

    async def search_skus(self, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return list(self.skus)


class _FakeGuard:
    def __init__(self, error=None, vector=None):
        self.error = error
        self.vector = vector or _vec()
        self.calls = 0
        self.paused = False
        self.reason = None

    async def embed_query(self, text):
        self.calls += 1
        if self.error:
            self.paused = True
            self.reason = getattr(self.error, "code", "embedding_unavailable").lower()
            raise self.error
        return SimpleNamespace(vectors=(self.vector,))

    def note_failure(self, reason):
        self.paused = True
        self.reason = reason


class _FakeStore:
    def __init__(self, skus=None, error=None):
        self.skus = list(skus or [])
        self.error = error
        self.calls = 0
        self.vectors = []

    async def search(self, *, tenant_id, vector, limit=50):
        self.calls += 1
        self.vectors.append(tuple(vector))
        if self.error:
            raise self.error
        return [SimpleNamespace(entity_id=sku, score=0.9, version=1) for sku in self.skus]


class _FakeReadiness:
    def __init__(self, snapshots):
        self.snapshots = list(snapshots)
        self.calls = 0

    async def read_snapshot(self, context, category=None):
        index = min(self.calls, len(self.snapshots) - 1)
        self.calls += 1
        return self.snapshots[index]


def _snapshot(tenant, *, category="laptop", version=3, ready=True,
              search=3, vector=3):
    return ScopeSnapshot(
        tenant_id=tenant,
        scope=scope_for_category(category),
        catalog_version=version,
        required_targets=("search_docs", "milvus_vectors"),
        contiguous={"search_docs": search, "milvus_vectors": vector},
        ready=ready,
    )


def test_query_vector_cache_bounded_fingerprint_model_ttl_sensitive_and_clear():
    now = [100.0]
    cache = QueryVectorCache(max_sessions=2, ttl_seconds=10, clock=lambda: now[0])
    tenant, user, other_user = uuid4(), uuid4(), uuid4()
    args = dict(tenant_id=tenant, user_id=user, session_id="s1",
                query="  轻薄 笔记本  ", vector=_vec(), model="BAAI/bge-m3")
    lookup_args = {k: v for k, v in args.items() if k != "vector"}
    assert query_fingerprint("轻薄 笔记本") == query_fingerprint("  轻薄   笔记本 ")
    assert cache.lookup(**{**lookup_args, "preprocess_version": "v1"}) is None
    assert cache.store(**args) is True
    hit = cache.lookup(**{**lookup_args, "preprocess_version": "v1"})
    assert hit == tuple(_vec())
    snap = cache.snapshot()
    assert snap["hit"] == 1 and snap["miss"] == 1 and snap["store"] == 1
    # Different query, model, preprocessing version or session must miss.
    assert cache.lookup(**{**lookup_args, "query": "游戏本", "preprocess_version": "v1"}) is None
    assert cache.lookup(**{**lookup_args, "model": "other-model", "preprocess_version": "v1"}) is None
    assert cache.lookup(**{**lookup_args, "preprocess_version": "v2"}) is None
    assert cache.lookup(**{**lookup_args, "user_id": other_user, "preprocess_version": "v1"}) is None
    # Same session+user+tenant hit again.
    assert cache.lookup(**{**lookup_args, "preprocess_version": "v1"}) == tuple(_vec())
    # TTL expiry forces recompute.
    now[0] = 111.0
    assert cache.lookup(**{**lookup_args, "preprocess_version": "v1"}) is None
    cache.store(**args)
    # Bound of two sessions: oldest is evicted.
    cache.store(**{**args, "session_id": "s2", "query": "q2"})
    cache.store(**{**args, "session_id": "s3", "query": "q3"})
    assert cache.snapshot()["sessions"] == 2
    assert cache.snapshot()["evictions"] >= 1
    assert cache.lookup(**{**lookup_args, "session_id": "s1", "preprocess_version": "v1"}) is None
    assert cache.lookup(**{**lookup_args, "session_id": "s3", "query": "q3", "preprocess_version": "v1"}) is not None
    cache.note_bypass()
    assert cache.snapshot()["bypass"] == 1
    assert cache.clear(session_id="s3") == 1
    assert cache.clear() == 1
    with pytest.raises(ValueError):
        cache.store(**{**args, "session_id": "../bad"})
    assert is_sensitive_query("我的银行卡密码是多少") is True
    assert is_sensitive_query("普通预算查询", False) is False
    assert is_sensitive_query("普通预算查询", True) is True
    with pytest.raises(ValueError):
        QueryVectorCache(max_sessions=300)
    with pytest.raises(ValueError):
        QueryVectorCache(ttl_seconds=601)


def test_candidate_cache_key_versions_payload_validation_and_allow_write():
    tenant = uuid4()
    snap = _snapshot(tenant)
    base = dict(
        env="test", tenant_id=tenant, query="轻薄 笔记本", category="laptop",
        max_price_minor=600000, memory_min_gb=16, in_stock_only=True,
        exact_model=None, limit=5, region="cn-east", language="zh",
        auth_scope="operator", snapshot=snap, index_name="cm-products-v1",
        milvus_collection="cm_product_vectors_v1", embedding_model="BAAI/bge-m3",
        preprocess_version="v1",
    )
    key = build_candidate_cache_key(**base)
    assert "轻薄" not in key and "operator" not in key
    variants = [
        {**base, "max_price_minor": 500000},
        {**base, "memory_min_gb": 32},
        {**base, "category": "phone"},
        {**base, "limit": 3},
        {**base, "region": "cn-north"},
        {**base, "language": "en"},
        {**base, "auth_scope": "consumer"},
        {**base, "index_name": "cm-products-v2"},
        {**base, "milvus_collection": "cm_product_vectors_v2"},
        {**base, "embedding_model": "other"},
        {**base, "preprocess_version": "v2"},
        {**base, "snapshot": _snapshot(tenant, version=4, search=4, vector=4)},
        {**base, "snapshot": _snapshot(tenant, search=2, vector=3)},
    ]
    assert len({key, *(build_candidate_cache_key(**v) for v in variants)}) == len(variants) + 1

    payload = {
        "sku_ids": ["SKU-1", "SKU-2"], "source": "hybrid",
        "routes": [
            {"name": "es", "available": True, "count": 2, "reason": None},
            {"name": "vector", "available": True, "count": 2, "reason": None},
        ],
        "degraded": False, "exhaustive": True, "rejected_candidates": 0,
        "supplemented": 0, "limit": 5, "verified_candidates": 2,
        "model_hint": None, "vector_cache_status": "MISS", "cacheable": True,
        "catalog_version": 3, "scope": "category:laptop",
    }
    assert validate_candidate_payload(payload) is True
    for bad in (
        {**payload, "source": ""},
        {**payload, "sku_ids": ["SKU-1", "SKU-1"]},
        {**payload, "sku_ids": ["bad sku"]},
        {**payload, "limit": 1, "sku_ids": ["SKU-1", "SKU-2"]},
        {**payload, "degraded": "no"},
        {**payload, "extra": 1},
        {**payload, "routes": [{"name": "es"}]},
        {**payload, "limit": True},
    ):
        assert validate_candidate_payload(bad) is False

    async def scenario():
        redis = FakeRedis()
        cache = AsyncRedisCache(client=redis)
        candidate = SearchCandidateCache(cache, env="test", ttl_seconds=180)
        calls = 0
        writes_allowed = False

        async def loader():
            nonlocal calls
            calls += 1
            return payload

        async def allow_write():
            return writes_allowed

        value, status = await candidate.get_or_load(
            key, loader=loader, validate=validate_candidate_payload,
            allow_write=allow_write,
        )
        assert status == "MISS" and value == payload and calls == 1
        assert key not in redis.data
        writes_allowed = True
        value, status = await candidate.get_or_load(
            key, loader=loader, validate=validate_candidate_payload,
            allow_write=allow_write,
        )
        assert status == "MISS" and calls == 2 and key in redis.data
        assert redis.ttls[key] == 180
        value, status = await candidate.get_or_load(
            key, loader=loader, validate=validate_candidate_payload,
            allow_write=allow_write,
        )
        assert status == "HIT" and calls == 2
        # Corrupt payload is rejected and reloaded.
        redis.data[key] = '{"sku_ids": ["broken"]}'
        value, status = await candidate.get_or_load(
            key, loader=loader, validate=validate_candidate_payload,
            allow_write=allow_write,
        )
        assert status == "MISS" and calls == 3
        await candidate.aclose()

    _run(scenario())
    assert target_for_event("product.updated", {"changed_fields": ["price_minor"]}) == ("search_docs",)
    assert target_for_event("product.updated", {"changed_fields": ["title"]}) == ("search_docs", "milvus_vectors")
    assert target_for_event("inventory.changed") == ("search_docs",)


def _service(catalog, es, guard, store, *, vector_cache=None,
             candidate_cache=None, readiness=None, **kwargs):
    return HybridSearchService(
        catalog=catalog, es_search=es, embedding_guard=guard, vector_store=store,
        route_timeout_sec=1.0, candidate_limit=10, verify_limit=10, target_limit=5,
        vector_cache=vector_cache, candidate_cache=candidate_cache,
        readiness=readiness, **kwargs,
    )


def test_a08_unit_same_semantic_reuses_vector_changed_budget_recalls_and_auth_rechecks():
    tenant = uuid4()
    ctx = TenantContext(tenant_id=tenant, user_id=uuid4(), request_id="a08")
    catalog = _FakeCatalog([
        _record(tenant, "P1", "编程轻薄本 高端", price=600000),
        _record(tenant, "P2", "编程轻薄本 性价比", price=450000),
    ], tenant)
    es = _FakeES(["P1", "P2"])
    guard = _FakeGuard()
    store = _FakeStore(["P2", "P1"])
    vector_cache = QueryVectorCache(max_sessions=8, ttl_seconds=60)
    service = _service(catalog, es, guard, store, vector_cache=vector_cache)

    async def scenario():
        first = await service.search(ctx, HybridSearchRequest(
            query="编程轻薄本", category="laptop", max_price_minor=600000,
            session_id="sess-1",
        ))
        assert [i.sku_id for i in first.items] == ["P1", "P2"]
        assert guard.calls == 1 and store.calls == 1 and es.calls == 1
        assert first.vector_cache_status == "MISS"

        # Same semantic query with a changed budget reuses the vector but re-recalls.
        second = await service.search(ctx, HybridSearchRequest(
            query="编程轻薄本", category="laptop", max_price_minor=500000,
            session_id="sess-1",
        ))
        assert [i.sku_id for i in second.items] == ["P2"]
        assert guard.calls == 1 and store.calls == 2 and es.calls == 2
        assert second.vector_cache_status == "HIT"
        assert store.vectors[0] == store.vectors[1]
        assert vector_cache.snapshot()["hit"] == 1

        # Changed semantic text (different usage/intent) must re-embed.
        third = await service.search(ctx, HybridSearchRequest(
            query="写Python的编程电脑", category="laptop", session_id="sess-1",
        ))
        assert guard.calls == 2 and store.calls == 3
        assert third.vector_cache_status == "MISS"

        # Switch session / store cache / model or preprocessing version -> miss.
        await service.search(ctx, HybridSearchRequest(
            query="编程轻薄本", category="laptop", session_id="sess-2",
        ))
        assert guard.calls == 3
        vector_cache.clear()
        await service.search(ctx, HybridSearchRequest(
            query="写Python的编程电脑", category="laptop", session_id="sess-1",
        ))
        assert guard.calls == 4
        other_model = _service(catalog, es, guard, store, vector_cache=vector_cache,
                               embedding_model="other/model")
        await other_model.search(ctx, HybridSearchRequest(
            query="写Python的编程电脑", category="laptop", session_id="sess-1",
        ))
        assert guard.calls == 5
        other_pre = _service(catalog, es, guard, store, vector_cache=vector_cache,
                             preprocess_version="v2")
        await other_pre.search(ctx, HybridSearchRequest(
            query="写Python的编程电脑", category="laptop", session_id="sess-1",
        ))
        assert guard.calls == 6

        # Sensitive query bypasses vector cache reads/stores.
        bypasses_before = vector_cache.snapshot()["bypass"]
        await service.search(ctx, HybridSearchRequest(
            query="我的银行卡密码是多少", category="laptop", session_id="sess-1",
            sensitive=True,
        ))
        assert guard.calls == 7
        assert vector_cache.snapshot()["bypass"] == bypasses_before + 1

        # Revocation rejects before any embedding or cached vector use.
        catalog.allow = False
        with pytest.raises(CatalogAccessDeniedError):
            await service.search(ctx, HybridSearchRequest(
                query="编程轻薄本", category="laptop", session_id="sess-1",
            ))
        assert guard.calls == 7 and store.calls == 8  # last successful search count
        assert catalog.authorized >= 9

    _run(scenario())


def test_a08_candidate_cache_hit_live_price_check_writeback_and_incomplete_bypass():
    tenant = uuid4()
    ctx = TenantContext(tenant_id=tenant, user_id=uuid4(), request_id="cache")
    catalog = _FakeCatalog([
        _record(tenant, "P1", "编程轻薄本 高端", price=600000),
        _record(tenant, "P2", "编程轻薄本 性价比", price=450000),
    ], tenant)
    es = _FakeES(["P1", "P2"])
    guard = _FakeGuard()
    store = _FakeStore(["P2", "P1"])
    redis = FakeRedis()
    raw_cache = AsyncRedisCache(client=redis)
    candidate_cache = SearchCandidateCache(raw_cache, env="test", ttl_seconds=180)
    vector_cache = QueryVectorCache(max_sessions=8, ttl_seconds=60)
    snap = _snapshot(tenant)
    readiness = _FakeReadiness([snap])
    service = _service(
        catalog, es, guard, store,
        vector_cache=vector_cache, candidate_cache=candidate_cache,
        readiness=readiness, embedding_model="BAAI/bge-m3",
        index_name="cm-products-v1", vector_collection="cm_product_vectors_v1",
    )

    async def scenario():
        req = HybridSearchRequest(
            query="编程轻薄本", category="laptop", max_price_minor=600000,
            session_id="sess-1", region="cn-east",
        )
        first = await service.search(ctx, req)
        assert first.cache_status == "MISS" and first.coverage_complete is True
        assert [i.sku_id for i in first.items] == ["P1", "P2"]
        assert guard.calls == 1 and es.calls == 1 and store.calls == 1
        assert len(redis.data) == 1

        # Same request hits candidate cache: no ES/vector/embedding calls; live price.
        catalog.records["P1"] = replace(catalog.records["P1"], price_minor=580000)
        second = await service.search(ctx, req)
        assert second.cache_status == "HIT"
        assert guard.calls == 1 and es.calls == 1 and store.calls == 1
        assert [i.sku_id for i in second.items] == ["P1", "P2"]
        assert second.items[0].price_minor == 580000
        assert second.vector_cache_status == "MISS"

        # Budget change -> new candidate key / miss; vector cache hit, re-recall.
        budget_req = replace(req, max_price_minor=500000)
        third = await service.search(ctx, budget_req)
        assert third.cache_status == "MISS"
        assert [i.sku_id for i in third.items] == ["P2"]
        assert guard.calls == 1 and es.calls == 2 and store.calls == 2
        assert third.vector_cache_status == "HIT"
        assert len(redis.data) == 2

        # Hit whose cached SKU no longer satisfies live hard filters -> live fallback.
        catalog.records["P2"] = replace(
            catalog.records["P2"], stock_qty=0, in_stock=False
        )
        stale = await service.search(ctx, budget_req)
        assert stale.cache_status == "BYPASS"
        assert stale.items == ()
        assert store.calls >= 3

        # Sensitive request bypasses shared cache entirely.
        redis_before = len(redis.data)
        sensitive = await service.search(ctx, replace(
            req, query="编程轻薄本 密码", sensitive=True,
        ))
        assert sensitive.cache_status == "BYPASS"
        assert len(redis.data) == redis_before

        # Compatibility query bypasses candidate cache.
        compat = await service.search(ctx, replace(
            req, compatibility_pair=("P2", "std:ram"),
        ))
        assert compat.cache_status == "BYPASS"

        # Degraded/incomplete result is never written back.
        redis_before = len(redis.data)
        degraded_service = _service(
            catalog, _FakeES(error=SearchBackendError("down")),
            _FakeGuard(error=EmbeddingUnavailableError("down")),
            _FakeStore(error=MilvusUnavailableError("down")),
            vector_cache=vector_cache, candidate_cache=candidate_cache,
            readiness=_FakeReadiness([snap]),
        )
        degraded = await degraded_service.search(ctx, replace(req, query="降级查询"))
        assert degraded.cache_status == "MISS"
        assert degraded.degraded is True
        assert len(redis.data) == redis_before
        await candidate_cache.aclose()

    _run(scenario())


def test_a19_readiness_gap_bypasses_cache_and_writeback_snapshot_recheck():
    tenant = uuid4()
    ctx = TenantContext(tenant_id=tenant, user_id=uuid4(), request_id="a19")
    catalog = _FakeCatalog([
        _record(tenant, "P1", "轻薄本 新款", price=500000),
        _record(tenant, "P2", "轻薄本 降价款", price=400000),
        _record(tenant, "P3", "轻薄本 补查款", price=420000),
    ], tenant)
    es, guard, store = _FakeES(["P1"]), _FakeGuard(), _FakeStore(["P2"])
    redis = FakeRedis()
    candidate_cache = SearchCandidateCache(AsyncRedisCache(client=redis), env="test")
    vector_cache = QueryVectorCache(max_sessions=4, ttl_seconds=60)
    ready_snap = _snapshot(tenant, version=5, search=5, vector=5)
    gap_snap = _snapshot(tenant, version=5, ready=False, search=4, vector=5)
    changed_snap = _snapshot(tenant, version=6, search=6, vector=6)

    async def scenario():
        gap_service = _service(
            catalog, es, guard, store,
            vector_cache=vector_cache, candidate_cache=candidate_cache,
            readiness=_FakeReadiness([gap_snap]),
        )
        req = HybridSearchRequest(query="轻薄本", category="laptop", session_id="s1")
        gap = await gap_service.search(ctx, req)
        assert gap.cache_status == "BYPASS"
        assert gap.coverage_complete is False
        assert gap.exhaustive is True  # routes healthy, but coverage incomplete
        assert gap.catalog_version == 5
        assert [i.sku_id for i in gap.items] == ["P1", "P2", "P3"]
        assert gap.supplemented >= 1
        assert redis.data == {}
        assert candidate_cache.stats.loads == 0 and candidate_cache.stats.misses == 0

        # Ready snapshot populates cache; writeback rechecks snapshot change.
        changed_service = _service(
            catalog, es, guard, store,
            vector_cache=vector_cache, candidate_cache=candidate_cache,
            readiness=_FakeReadiness([ready_snap, changed_snap]),
        )
        miss = await changed_service.search(ctx, req)
        assert miss.cache_status == "MISS"
        assert redis.data == {}  # initial snapshot changed before writeback
        assert miss.coverage_complete is True and miss.catalog_version == 5

        # Readiness failure -> bypass cache with incomplete coverage.
        class BrokenReadiness:
            async def read_snapshot(self, context, category=None):
                raise RuntimeError("database snapshot unavailable")

        broken = _service(
            catalog, es, guard, store,
            vector_cache=vector_cache, candidate_cache=candidate_cache,
            readiness=BrokenReadiness(),
        )
        bypass = await broken.search(ctx, req)
        assert bypass.cache_status == "BYPASS"
        assert bypass.coverage_complete is False
        assert redis.data == {}
        await candidate_cache.aclose()

    _run(scenario())


def test_f04_unit_retrieval_vector_interruption_pauses_and_resumes_with_vector_cache():
    tenant = uuid4()
    ctx = TenantContext(tenant_id=tenant, user_id=uuid4(), request_id="f04")
    catalog = _FakeCatalog([_record(tenant, "P1", "轻薄本")], tenant)
    es = _FakeES(["P1"])
    store = _FakeStore(["P1"])
    vector_cache = QueryVectorCache(max_sessions=4, ttl_seconds=60)

    class _FlakyClient:
        def __init__(self):
            self.fail = [True, False, False]
            self.calls = 0

        async def embed(self, texts, *, batch_size=None, max_length=None, timeout=None):
            self.calls += 1
            if self.fail and self.fail.pop(0):
                raise EmbeddingUnavailableError("embedding_oom")
            return SimpleNamespace(vectors=(_vec(),))

    async def scenario():
        client = _FlakyClient()
        guard = EmbeddingGuard(client, batch_size=8, probe_timeout_sec=1.0)
        service = _service(catalog, es, guard, store, vector_cache=vector_cache)
        req = HybridSearchRequest(query="轻薄本", session_id="s1")
        first = await service.search(ctx, req)
        assert first.degraded is True and first.source == "es_only"
        assert first.routes[1].available is False
        assert first.vector_cache_status == "MISS"
        assert guard.paused is True
        assert store.calls == 0 and client.calls == 1
        # Paused guard is skipped without a new embedding request.
        second = await service.search(ctx, req)
        assert second.routes[1].available is False
        assert client.calls == 1 and store.calls == 0
        # Small probe succeeds, then next query embeds and populates vector cache.
        assert await guard.probe_and_resume() is True
        assert guard.paused is False
        third = await service.search(ctx, req)
        assert third.routes[1].available is True
        assert third.source.startswith("hybrid")
        assert third.vector_cache_status == "MISS"
        assert store.calls == 1 and client.calls == 3
        fourth = await service.search(ctx, req)
        assert fourth.vector_cache_status == "HIT"
        assert store.calls == 2 and client.calls == 3

    _run(scenario())
