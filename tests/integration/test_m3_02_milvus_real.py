from __future__ import annotations

import asyncio
import math
import secrets
from uuid import uuid4

import pytest

from app.rag import (
    EmbeddingUnavailableError,
    MilvusError,
    MilvusTimeoutError,
    MilvusUnavailableError,
    MilvusVectorStore,
    VectorHit,
)


def _run(coro):
    if hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(coro)


def _unit_vector(index: int, dim: int = 1024) -> list[float]:
    vec = [0.0] * dim
    vec[index] = 1.0
    return vec


def test_real_milvus_1024_cosine_hnsw_tenant_filter_and_delete(isolated_test_env):
    collection = f"cm_test_vectors_{secrets.token_hex(4)}"
    tenant_a = str(uuid4())
    tenant_b = str(uuid4())
    store = MilvusVectorStore(
        uri="http://127.0.0.1:19530", collection=collection, timeout_sec=5.0, dim=1024
    )
    async def scenario():
        try:
            await store.ensure_collection()
            v0 = _unit_vector(0)
            v1 = _unit_vector(1)
            mixed = [0.0] * 1024
            mixed[0] = 1 / math.sqrt(2)
            mixed[1] = 1 / math.sqrt(2)
            id1 = await store.upsert_product(
                tenant_id=tenant_a, sku_id="SKU-A1", version=1, vector=v0,
                content="ThinkPad X1 Carbon 商务笔记本", metadata={"price": 5500},
            )
            id3 = await store.upsert_product(
                tenant_id=tenant_a, sku_id="SKU-A3", version=1, vector=mixed,
                content="混合语义向量测试", metadata={},
            )
            await store.upsert_product(
                tenant_id=tenant_a, sku_id="SKU-A2", version=1, vector=v1,
                content="正交向量测试", metadata={},
            )
            await store.upsert_product(
                tenant_id=tenant_b, sku_id="SKU-B1", version=1, vector=v0,
                content="乙店相同向量", metadata={},
            )
            assert id1 == f"{tenant_a}:SKU-A1:v1"
            assert id3 == f"{tenant_a}:SKU-A3:v1"
            hits = await store.search(tenant_id=tenant_a, vector=v0, limit=50)
            assert hits[0] == VectorHit("SKU-A1", pytest.approx(1.0, abs=1e-4), 1, tenant_a)
            assert [h.entity_id for h in hits] == ["SKU-A1", "SKU-A3", "SKU-A2"]
            assert hits[1].score == pytest.approx(1 / math.sqrt(2), abs=1e-3)
            assert hits[2].score == pytest.approx(0.0, abs=1e-3)
            assert all(h.tenant_id == tenant_a for h in hits) and "SKU-B1" not in [h.entity_id for h in hits]
            # Tenant B only sees its own entity.
            hits_b = await store.search(tenant_id=tenant_b, vector=v0, limit=50)
            assert [h.entity_id for h in hits_b] == ["SKU-B1"]
            # Delete tenant A SKU-A2 only.
            deleted = await store.delete_product(tenant_id=tenant_a, sku_id="SKU-A2", version=1)
            assert deleted >= 1
            after = await store.search(tenant_id=tenant_a, vector=v1, limit=50)
            assert "SKU-A2" not in [h.entity_id for h in after]
            # Tenant B still intact.
            still_b = await store.search(tenant_id=tenant_b, vector=v0, limit=50)
            assert [h.entity_id for h in still_b] == ["SKU-B1"]
        finally:
            await store.drop_collection()
            await store.close()
    _run(scenario())


def test_real_milvus_timeout_and_wrong_dimension_degrade_before_query(isolated_test_env):
    collection = f"cm_test_vectors_{secrets.token_hex(4)}"
    tenant = str(uuid4())
    async def scenario():
        # Dead endpoint with tiny timeout -> unavailable/timeout typed, no crash.
        dead = MilvusVectorStore(
            uri="http://127.0.0.1:1", collection=collection, timeout_sec=0.2, dim=1024
        )
        try:
            with pytest.raises((MilvusTimeoutError, MilvusUnavailableError)):
                await dead.search(tenant_id=tenant, vector=_unit_vector(0))
        finally:
            await dead.close()
        good = MilvusVectorStore(
            uri="http://127.0.0.1:19530", collection=collection, timeout_sec=5.0, dim=1024
        )
        try:
            await good.ensure_collection()
            # Wrong dimension rejected locally before contacting Milvus.
            with pytest.raises(EmbeddingUnavailableError):
                await good.search(tenant_id=tenant, vector=[1.0, 0.0], limit=10)
            # Very low timeout on real call degrades to timeout.
            strict = MilvusVectorStore(
                uri="http://127.0.0.1:19530", collection=collection, timeout_sec=0.000001, dim=1024
            )
            with pytest.raises(MilvusError):
                await strict.search(tenant_id=tenant, vector=_unit_vector(0), limit=10)
            await strict.close()
        finally:
            await good.drop_collection()
            await good.close()
    _run(scenario())
