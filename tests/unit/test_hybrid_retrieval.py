from __future__ import annotations

import asyncio
import itertools
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.iam.tenant import TenantContext
from app.rag import (
    CompatibilityOutcome,
    EmbeddingError,
    GraphUnavailableError,
    HybridSearchRequest,
    HybridSearchService,
    MilvusUnavailableError,
    reciprocal_rank_fusion,
)
from app.commerce.catalog import ProductRecord
from app.search.elastic import SearchBackendError


def _run(coro):
    return asyncio.run(coro)


def _record(tenant, sku, title, *, model="M1", price=500000, memory=16,
            stock=5, status="active", category="laptop"):
    now = datetime.now(timezone.utc)
    return ProductRecord(
        tenant_id=tenant, sku_id=sku, title=title, category=category,
        price_minor=price, currency="CNY", memory_gb=memory,
        attributes={"model": model}, status=status, version=1,
        stock_qty=stock, in_stock=status == "active" and stock > 0,
        created_at=now, updated_at=now,
    )


def test_rrf_uses_1_over_60_plus_rank_and_tie_prefers_exact_model_then_id():
    fused = dict(reciprocal_rank_fusion([["A", "B", "C"], ["B", "C", "A"]]))
    assert fused["A"] == pytest.approx(1 / 61 + 1 / 63)
    assert fused["B"] == pytest.approx(1 / 62 + 1 / 61)
    assert fused["C"] == pytest.approx(1 / 63 + 1 / 62)
    order = [sku for sku, _ in reciprocal_rank_fusion([["A", "B", "C"], ["B", "C", "A"]])]
    assert order == ["B", "A", "C"]
    # Equal scores (both rank 1 once): stable ID A first unless exact model says B.
    assert [s for s, _ in reciprocal_rank_fusion([["A"], ["B"]])] == ["A", "B"]
    assert [s for s, _ in reciprocal_rank_fusion([["A"], ["B"]], exact_model_skus={"B"})] == ["B", "A"]


class _FakeCatalog:
    def __init__(self, records, tenant_a):
        self.records = records
        self.tenant_a = tenant_a
        self.authorized = 0
        self.sql_limits = []
        self.sql_calls = 0

    async def authorize_search(self, context):
        self.authorized += 1

    def _visible(self, context):
        return [r for r in self.records if r.tenant_id == context.tenant_id]

    async def fetch_search_candidates(self, context, sku_ids):
        mapping = {r.sku_id: r for r in self._visible(context)}
        return {sku: mapping[sku] for sku in sku_ids if sku in mapping}

    async def search_products(self, context, *, query=None, exact_model=None,
                              category=None, max_price_minor=None, memory_min_gb=None,
                              in_stock_only=True, limit=20):
        self.sql_calls += 1
        self.sql_limits.append(limit)
        out = []
        for r in sorted(self._visible(context), key=lambda x: (x.price_minor, x.sku_id)):
            if r.status != "active":
                continue
            if query and query.lower() not in r.title.lower() and query.lower() not in r.attributes.get("model", "").lower():
                continue
            if exact_model and r.attributes.get("model", "").lower() != exact_model.lower() and r.sku_id.lower() != exact_model.lower():
                continue
            if category and r.category != category:
                continue
            if max_price_minor is not None and r.price_minor > max_price_minor:
                continue
            if memory_min_gb is not None and (r.memory_gb is None or r.memory_gb < memory_min_gb):
                continue
            if in_stock_only and not r.in_stock:
                continue
            out.append(r)
        return out[:limit]


class _FakeES:
    def __init__(self, ranking, available=True, delay=0.0):
        self.ranking = ranking
        self.available = available
        self.delay = delay
        self.calls = 0

    async def ensure_index(self):
        return False

    async def search_skus(self, **kwargs):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if not self.available:
            raise SearchBackendError("down")
        return list(self.ranking)


class _FakeGuard:
    def __init__(self, available=True):
        self.available = available
        self.paused = False
        self.reason = None
        self.calls = 0

    async def embed_query(self, text):
        self.calls += 1
        if not self.available:
            self.paused = True
            self.reason = "embedding_unavailable"
            raise EmbeddingError("down")
        return SimpleNamespace(vectors=((1.0,),), elapsed_ms=1.0)

    def note_failure(self, reason):
        self.paused = True
        self.reason = reason


class _FakeStore:
    def __init__(self, skus, available=True):
        self.skus = skus
        self.available = available
        self.calls = 0

    async def search(self, **kwargs):
        self.calls += 1
        if not self.available:
            raise MilvusUnavailableError("down")
        return [SimpleNamespace(entity_id=s) for s in self.skus]


class _FakeGraph:
    def __init__(self, available=True, outcome=None):
        self.available = available
        self.outcome = outcome or CompatibilityOutcome(
            "compatible", ("P1 -[COMPATIBLE]-> std:ram",), False, None
        )
        self.calls = 0

    async def check_compatibility(self, context, left, right):
        self.calls += 1
        if not self.available:
            raise GraphUnavailableError("down")
        return self.outcome


def test_f05_eight_route_combinations_normal_zero_graph_and_compat_never_unproven():
    tenant_a = uuid4()
    tenant_b = uuid4()
    ctx = TenantContext(tenant_id=tenant_a, user_id=uuid4())
    records = [
        _record(tenant_a, "P1", "编程笔记本电脑", model="X1"),
        _record(tenant_a, "P2", "轻薄笔记本电脑", model="Y2"),
        _record(tenant_a, "P3", "高刷游戏本", model="G3"),
        _record(tenant_b, "FOREIGN", "编程笔记本电脑 乙店", model="X1"),
    ]
    for es_on, vec_on, graph_on in itertools.product((True, False), repeat=3):
        catalog = _FakeCatalog(records, tenant_a)
        es = _FakeES(["P1", "P2", "FOREIGN"], available=es_on)
        guard = _FakeGuard(available=vec_on)
        store = _FakeStore(["P2", "P3"], available=vec_on)
        graph = _FakeGraph(available=graph_on)
        service = HybridSearchService(
            catalog=catalog, es_search=es, embedding_guard=guard, vector_store=store,
            graph_store=graph, route_timeout_sec=0.5, candidate_limit=8, verify_limit=5,
            target_limit=3,
        )
        async def scenario():
            normal = await service.search(ctx, HybridSearchRequest(query="笔记本电脑"))
            assert catalog.authorized == 1
            assert graph.calls == 0 and normal.graph_used is False
            assert normal.compatibility is None
            assert all(item.tenant_id == tenant_a for item in normal.items)
            assert "FOREIGN" not in [i.sku_id for i in normal.items]
            assert len(normal.items) <= 3 and normal.verified_candidates <= 5
            assert all(lim <= 3 for lim in catalog.sql_limits)
            assert normal.routes[0].available is es_on
            assert normal.routes[1].available is vec_on
            if es_on and vec_on:
                assert normal.source == "hybrid" and normal.exhaustive is True
                assert [i.sku_id for i in normal.items] == ["P2", "P1", "P3"]
                assert normal.degraded is False
            elif es_on and not vec_on:
                assert normal.source == "es_only" and normal.exhaustive is False
                assert [i.sku_id for i in normal.items] == ["P1", "P2"]
                assert normal.degraded is True
            elif vec_on and not es_on:
                assert normal.source == "vector_only+sql_supplement"
                assert [i.sku_id for i in normal.items][:2] == ["P2", "P3"]
                assert normal.supplemented == 1 and normal.exhaustive is False
            else:
                assert normal.source == "sql_fallback" and normal.degraded is True
                assert normal.exhaustive is False
                assert [i.sku_id for i in normal.items] == ["P1", "P2"]

            compat = await service.search(
                ctx,
                HybridSearchRequest(query="笔记本电脑", compatibility_pair=("P1", "std:ram")),
            )
            assert graph.calls == 1 and compat.graph_used is (graph_on or True)
            assert compat.compatibility is not None
            if graph_on:
                assert compat.compatibility.status == "compatible"
                assert compat.compatibility.promises_compatible is True
                assert compat.compatibility.degraded is False
            else:
                assert compat.compatibility.status == "unknown"
                assert compat.compatibility.degraded is True
                assert compat.compatibility.reason == "graph_unavailable"
                assert compat.compatibility.promises_compatible is False
                assert compat.degraded is True
            assert all(item.tenant_id == tenant_a for item in compat.items)
            assert len(compat.items) <= 3 and compat.verified_candidates <= 5
        _run(scenario())


def test_f05_hidden_product_does_not_trigger_graph_or_reveal_reference():
    tenant_a = uuid4()
    tenant_b = uuid4()
    ctx = TenantContext(tenant_id=tenant_a, user_id=uuid4())
    records = [_record(tenant_a, "P1", "笔记本电脑"), _record(tenant_b, "SECRET", "乙店笔记本")]
    catalog = _FakeCatalog(records, tenant_a)
    graph = _FakeGraph(available=True)
    service = HybridSearchService(
        catalog=catalog, es_search=_FakeES(["P1"]), embedding_guard=_FakeGuard(),
        vector_store=_FakeStore(["P1"]), graph_store=graph, verify_limit=5, target_limit=3,
    )
    out = _run(service.search(
        ctx, HybridSearchRequest(query="笔记本", compatibility_pair=("SECRET", "std:ram"))
    ))
    assert graph.calls == 0 and out.graph_used is False
    assert out.compatibility is not None
    assert out.compatibility.status == "unknown"
    assert out.compatibility.reason == "reference_not_visible"
    assert out.compatibility.promises_compatible is False


def test_compatibility_insufficient_evidence_is_unknown_not_promise():
    tenant_a = uuid4()
    ctx = TenantContext(tenant_id=tenant_a, user_id=uuid4())
    catalog = _FakeCatalog([_record(tenant_a, "P1", "笔记本电脑")], tenant_a)
    graph = _FakeGraph(
        available=True,
        outcome=CompatibilityOutcome("unknown", (), False, "evidence_insufficient"),
    )
    service = HybridSearchService(
        catalog=catalog, es_search=_FakeES(["P1"]), embedding_guard=_FakeGuard(),
        vector_store=_FakeStore(["P1"]), graph_store=graph, verify_limit=5, target_limit=3,
    )
    out = _run(service.search(
        ctx, HybridSearchRequest(query="笔记本", compatibility_pair=("P1", "std:unknown"))
    ))
    assert out.compatibility is not None and out.compatibility.status == "unknown"
    assert out.compatibility.promises_compatible is False
    assert out.compatibility.degraded is False and out.degraded is False


def test_price_drop_stale_index_miss_backfilled_by_bounded_sql():
    tenant_a = uuid4()
    ctx = TenantContext(tenant_id=tenant_a, user_id=uuid4())
    records = [_record(tenant_a, "DROP", "降价游戏本", price=450000, model="G9")]
    catalog = _FakeCatalog(records, tenant_a)
    service = HybridSearchService(
        catalog=catalog, es_search=_FakeES([]), embedding_guard=_FakeGuard(),
        vector_store=_FakeStore([]), graph_store=_FakeGraph(),
        candidate_limit=8, verify_limit=5, target_limit=3,
    )
    out = _run(service.search(ctx, HybridSearchRequest(query="游戏本", max_price_minor=500000)))
    assert out.source == "hybrid+sql_supplement"
    assert out.supplemented == 1 and out.degraded is False and out.exhaustive is True
    assert [i.sku_id for i in out.items] == ["DROP"]
    assert out.items[0].price_minor == 450000
    assert catalog.sql_limits == [3]


def test_route_timeout_degrades_only_that_route_and_keeps_single_route_order():
    tenant_a = uuid4()
    ctx = TenantContext(tenant_id=tenant_a, user_id=uuid4())
    records = [_record(tenant_a, "P1", "笔记本电脑"), _record(tenant_a, "P2", "轻薄笔记本")]
    catalog = _FakeCatalog(records, tenant_a)
    es = _FakeES(["P1", "P2"], delay=0.2)
    service = HybridSearchService(
        catalog=catalog, es_search=es, embedding_guard=_FakeGuard(),
        vector_store=_FakeStore(["P2", "P1"]), graph_store=_FakeGraph(),
        route_timeout_sec=0.03, candidate_limit=8, verify_limit=5, target_limit=2,
    )
    out = _run(service.search(ctx, HybridSearchRequest(query="笔记本")))
    assert out.routes[0].available is False and out.routes[0].reason == "es_timeout"
    assert out.routes[1].available is True
    assert out.source.startswith("vector_only")
    assert [i.sku_id for i in out.items][:2] == ["P2", "P1"]
    assert out.degraded is True and out.exhaustive is False
