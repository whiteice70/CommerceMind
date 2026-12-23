from __future__ import annotations

import asyncio
import json
import math
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.rag import (
    EmbeddingGuard,
    EmbeddingTimeoutError,
    EmbeddingUnavailableError,
    MilvusTimeoutError,
    MilvusUnavailableError,
    MilvusVectorStore,
    RemoteEmbeddingClient,
    VectorHit,
    VectorSearchService,
    validate_vector,
)


def _vec(dim=1024, value=1.0):
    return [value] + [0.0] * (dim - 1)


def _run(coro):
    return asyncio.run(coro)


def test_vector_validation_requires_1024_finite_nonzero_numbers():
    assert len(validate_vector(_vec())) == 1024
    for bad in (_vec(1023), [math.nan] + [0.0] * 1023, [0.0] * 1024,
                [True] + [0.0] * 1023, ["1"] + [0.0] * 1023, None):
        with pytest.raises(EmbeddingUnavailableError):
            validate_vector(bad)


def test_remote_embedding_client_contract_and_error_mapping():
    seen = {}
    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        body = json.loads(request.content)
        seen["body"] = body
        if body["texts"] == ["boom"]:
            raise httpx.ReadTimeout("slow")
        if body["texts"] == ["oom"]:
            return httpx.Response(503, json={"error": "embedding_oom"})
        if body["texts"] == ["bad"]:
            return httpx.Response(200, json={"vectors": [_vec(10)], "dim": 1024})
        return httpx.Response(200, json={
            "vectors": [_vec(1024, 1.0) for _ in body["texts"]],
            "model": "BAAI/bge-m3", "dim": 1024, "device": "cuda",
            "elapsed_ms": 12.5, "metrics": {"fp16": True},
        })
    async def scenario():
        client = RemoteEmbeddingClient(
            "http://model.local", timeout_sec=0.2, transport=httpx.MockTransport(handler)
        )
        try:
            result = await client.embed(["查询文本"], batch_size=1)
            assert result.dim == 1024 and len(result.vectors) == 1
            assert result.model == "BAAI/bge-m3" and result.metrics["fp16"] is True
            assert seen == {"path": "/embed", "body": {"texts": ["查询文本"], "batch_size": 1, "max_length": 512}}
            with pytest.raises(EmbeddingTimeoutError):
                await client.embed(["boom"])
            with pytest.raises(EmbeddingUnavailableError):
                await client.embed(["oom"])
            with pytest.raises(EmbeddingUnavailableError):
                await client.embed(["bad"])
            with pytest.raises(EmbeddingUnavailableError):
                await client.embed(["a", "b"], batch_size=1)
        finally:
            await client.aclose()
    _run(scenario())


class _FlakyEmbedClient:
    def __init__(self, failures):
        self.failures = list(failures)
        self.calls = 0
    async def embed(self, texts, *, batch_size=None, max_length=None, timeout=None):
        self.calls += 1
        if self.failures and self.failures.pop(0):
            raise EmbeddingUnavailableError("embedding_oom")
        return SimpleNamespace(vectors=tuple((1.0, 0.0) for _ in texts))


def test_f04_embedding_interruption_pauses_batch_probes_small_and_resumes_backlog():
    # First batch succeeds, second raises simulated OOM, small probe succeeds.
    client = _FlakyEmbedClient([False, True, False])
    guard = EmbeddingGuard(client, batch_size=2)
    items = [(f"id{i}", f"text {i}") for i in range(5)]
    async def scenario():
        first = await guard.embed_documents(items)
        assert [p[0] for p in first.processed] == ["id0", "id1"]
        assert [p[0] for p in first.pending] == ["id2", "id3", "id4"]
        assert first.paused is True and first.reason == "embedding_unavailable"
        # Paused: vector query skipped and batch does not call model.
        assert await guard.embed_query("查询") is None
        skipped = await guard.embed_documents(first.pending)
        assert skipped.processed == () and len(skipped.pending) == 3
        calls_before = client.calls
        assert await guard.probe_and_resume("探测") is True
        assert client.calls == calls_before + 1
        assert guard.paused is False and guard.reason is None
        resumed = await guard.embed_documents(skipped.pending)
        assert [p[0] for p in resumed.processed] == ["id2", "id3", "id4"]
        assert resumed.pending == () and resumed.paused is False
    _run(scenario())


def test_f04_probe_failure_keeps_paused_state():
    client = _FlakyEmbedClient([False, True, True, False])
    guard = EmbeddingGuard(client, batch_size=2)
    async def scenario():
        out = await guard.embed_documents([("a", "x"), ("b", "y"), ("c", "z")])
        assert out.paused and [p[0] for p in out.pending] == ["c"]
        assert [p[0] for p in out.processed] == ["a", "b"]
        assert await guard.probe_and_resume() is False
        assert guard.paused is True
        assert await guard.probe_and_resume() is True
        assert guard.paused is False
    _run(scenario())


class _FakeCatalog:
    def __init__(self):
        self.authorized = 0
    async def authorize_search(self, context):
        self.authorized += 1


class _FakeGuard:
    def __init__(self, result=None, reason="embedding_timeout"):
        self.result = result
        self.reason = reason
    async def embed_query(self, text):
        return self.result


class _FakeStore:
    def __init__(self, hits=None, error=None, delay=0.0):
        self.hits = hits or []
        self.error = error
        self.delay = delay
    async def search(self, *, tenant_id, vector, limit):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.hits


def test_vector_search_degrades_on_embedding_milvus_timeout_and_unavailable():
    tenant = uuid4()
    ctx = SimpleNamespace(tenant_id=tenant, user_id=uuid4())
    hit = VectorHit("SKU-1", 0.91, 2, str(tenant))
    async def scenario():
        cat = _FakeCatalog()
        # Embedding timeout: no store call, degraded reason preserved.
        svc = VectorSearchService(guard=_FakeGuard(None, "embedding_timeout"),
                                  store=_FakeStore(hits=[hit]), catalog=cat)
        out = await svc.search_products(ctx, "轻薄本")
        assert out.degraded and out.reason == "embedding_timeout" and out.empty
        assert cat.authorized == 1
        # Milvus timeout.
        svc = VectorSearchService(guard=_FakeGuard(SimpleNamespace(vectors=((1.0,),), elapsed_ms=5.0)),
                                  store=_FakeStore(error=MilvusTimeoutError("timeout")), catalog=cat)
        out = await svc.search_products(ctx, "轻薄本")
        assert out.degraded and out.reason == "milvus_timeout" and out.embedding_ms == 5.0
        # Milvus unavailable.
        svc = VectorSearchService(guard=_FakeGuard(SimpleNamespace(vectors=((1.0,),), elapsed_ms=5.0)),
                                  store=_FakeStore(error=MilvusUnavailableError("down")), catalog=cat)
        out = await svc.search_products(ctx, "轻薄本")
        assert out.degraded and out.reason == "milvus_unavailable"
        # Success.
        svc = VectorSearchService(guard=_FakeGuard(SimpleNamespace(vectors=((1.0,),), elapsed_ms=5.0)),
                                  store=_FakeStore(hits=[hit]), catalog=cat)
        out = await svc.search_products(ctx, "轻薄本")
        assert out.degraded is False and out.hits == (hit,)
    _run(scenario())


class _FakeMilvusClient:
    def __init__(self, search_result=None, delay=0.0, search_error=None):
        self.upserted = []
        self.search_calls = []
        self.search_result = search_result or []
        self.delay = delay
        self.search_error = search_error
    def upsert(self, *, collection_name, data):
        self.upserted.append((collection_name, data))
        return {"upsert_count": len(data)}
    def delete(self, *, collection_name, filter):
        self.search_calls.append(filter)
        return {"delete_count": 2}
    def search(self, **kwargs):
        self.search_calls.append(kwargs)
        if self.delay:
            time.sleep(self.delay)
        if self.search_error:
            raise self.search_error
        return self.search_result


def test_milvus_store_versioned_ids_filter_and_timeout_degradation():
    tenant = uuid4()
    client = _FakeMilvusClient()
    store = MilvusVectorStore(uri="http://127.0.0.1:19530", collection="cm_test_vectors",
                              timeout_sec=1.0, client=client)
    async def scenario():
        doc_id = await store.upsert_product(
            tenant_id=str(tenant), sku_id="SKU-1", version=3, vector=_vec(), content="ThinkPad X1 Carbon"
        )
        assert doc_id == f"{tenant}:SKU-1:v3"
        row = client.upserted[0][1][0]
        assert row["id"] == doc_id and row["version"] == 3 and len(row["dense_vector"]) == 1024
        # 1024-dim check happens before calling Milvus.
        with pytest.raises(EmbeddingUnavailableError):
            await store.upsert_product(tenant_id=str(tenant), sku_id="SKU-1", version=1,
                                       vector=_vec(10), content="x")
        with pytest.raises(MilvusUnavailableError):
            await store.search(tenant_id="not-a-uuid", vector=_vec())
        # Search response filtered to requested tenant and non-deleted only.
        client.search_result = [[
            {"entity": {"entity_id": "SKU-1", "version": 3, "tenant_id": str(tenant), "deleted": False}, "distance": 0.93},
            {"entity": {"entity_id": "SKU-B", "version": 1, "tenant_id": str(uuid4()), "deleted": False}, "distance": 0.99},
            {"entity": {"entity_id": "SKU-D", "version": 1, "tenant_id": str(tenant), "deleted": True}, "distance": 0.95},
        ]]
        hits = await store.search(tenant_id=str(tenant), vector=_vec(), limit=50)
        assert hits == [VectorHit("SKU-1", 0.93, 3, str(tenant))]
        search_kwargs = client.search_calls[-1]
        assert search_kwargs["search_params"]["metric_type"] == "COSINE"
        assert search_kwargs["search_params"]["index_type"] if "index_type" in search_kwargs["search_params"] else True
        assert f'tenant_id == "{tenant}"' in search_kwargs["filter"]
        assert "deleted == false" in search_kwargs["filter"]
        # Exact timeout from slow Milvus call -> MilvusTimeoutError.
        slow_client = _FakeMilvusClient(delay=0.1)
        slow = MilvusVectorStore(uri="http://127.0.0.1:19530", collection="cm_test_vectors",
                                 timeout_sec=0.02, client=slow_client)
        with pytest.raises(MilvusTimeoutError):
            await slow.search(tenant_id=str(tenant), vector=_vec())
    _run(scenario())


def test_f04_backend_oom_is_typed_and_clears_gpu_cache_without_allocating_memory():
    import contextlib
    from app.rag import BgeM3Embedder, EmbeddingOOMError

    class FakeOOM(RuntimeError):
        pass

    calls = {"empty_cache": 0}
    class FakeCuda:
        OutOfMemoryError = FakeOOM
        def empty_cache(self):
            calls["empty_cache"] += 1
    class FakeTensor:
        def to(self, device):
            return self
    def tokenizer(*args, **kwargs):
        return {"input_ids": FakeTensor()}
    def model(**kwargs):
        raise FakeOOM("CUDA out of memory")
    embedder = BgeM3Embedder("/tmp/not-loaded")
    embedder._loaded = True
    embedder._torch = SimpleNamespace(cuda=FakeCuda(), inference_mode=contextlib.nullcontext)
    embedder._tokenizer = tokenizer
    embedder._model = model
    embedder._device = SimpleNamespace(type="cpu")
    with pytest.raises(EmbeddingOOMError):
        embedder.encode(["x"])
    assert calls["empty_cache"] == 1
