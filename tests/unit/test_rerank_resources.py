from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest

from tests.unit.test_hybrid_retrieval import (
    _FakeCatalog,
    _FakeES,
    _FakeGuard,
    _FakeStore,
    _record,
)
from app.commerce.catalog import CatalogService, ImportLimitedError
from app.evaluation import fixed_eval_dataset, run_retrieval_evaluation
from app.iam.tenant import TenantContext
from app.rag import (
    EmbeddingGuard,
    HttpReranker,
    HybridSearchRequest,
    HybridSearchService,
    MemorySample,
    RerankGuard,
    RerankOOMError,
    RerankResult,
    ResourceGuard,
    ResourcePressureError,
)
from app.rag.embedding import EmbeddingUnavailableError


def _run(coro):
    return asyncio.run(coro)


def _ctx(tenant=None):
    return TenantContext(tenant_id=tenant or uuid4(), user_id=uuid4())


class _RerankAdapter:
    def __init__(self, *, mode="ok", delay=0.0, scores=None):
        self.mode = mode
        self.delay = delay
        self.scores = scores
        self.calls = 0
        self.received: list[tuple[str, tuple[str, ...]]] = []
        self.unloads = 0

    async def rerank(self, query, documents):
        self.calls += 1
        self.received.append((query, tuple(documents)))
        if self.mode == "sleep":
            await asyncio.sleep(self.delay)
        if self.mode == "oom":
            raise RerankOOMError("simulated cuda oom")
        if self.mode == "error":
            raise RuntimeError("adapter broke")
        if self.scores is not None:
            return RerankResult(scores=tuple(self.scores[: len(documents)]), model="fake-rerank")
        return RerankResult(
            scores=tuple(float(len(documents) - index) for index in range(len(documents))),
            model="fake-rerank",
        )

    async def unload(self):
        self.unloads += 1
        return True


def _hybrid_records(tenant):
    return [
        _record(tenant, f"P{index:02d}", f"候选商品 {index}", model=f"M{index}",
                price=400000 + index * 10000, memory=16)
        for index in range(1, 13)
    ]


def _hybrid_service(records, tenant, *, reranker=None, es_ranking=None, vec_ranking=None):
    catalog = _FakeCatalog(records, tenant)
    es = _FakeES(es_ranking or [f"P{i:02d}" for i in range(1, 13)])
    guard = _FakeGuard()
    store = _FakeStore(vec_ranking or [f"P{i:02d}" for i in range(12, 0, -1)])
    return HybridSearchService(
        catalog=catalog,
        es_search=es,
        embedding_guard=guard,
        vector_store=store,
        route_timeout_sec=1.0,
        candidate_limit=50,
        verify_limit=30,
        target_limit=5,
        reranker=reranker,
    )


def test_f06a_rerank_timeout_keeps_rrf_order_and_reports_fixed_fallback():
    tenant = uuid4()
    context = _ctx(tenant)
    records = _hybrid_records(tenant)

    async def scenario():
        baseline = await _hybrid_service(records, tenant).search(
            context, HybridSearchRequest(query="轻薄本", limit=5)
        )
        baseline_ids = [item.sku_id for item in baseline.items]
        assert len(baseline_ids) == 5
        assert baseline.rerank_status == "disabled"
        assert baseline.rerank_applied is False

        adapter = _RerankAdapter(mode="sleep", delay=0.2)
        guard = RerankGuard(adapter, timeout_sec=0.03, top_n=10)
        timed_out = await _hybrid_service(
            records, tenant, reranker=guard
        ).search(context, HybridSearchRequest(query="轻薄本", limit=5))
        assert [item.sku_id for item in timed_out.items] == baseline_ids
        assert timed_out.rerank_status == "timeout_fallback"
        assert timed_out.rerank_applied is False
        assert timed_out.degraded is True
        assert timed_out.source == baseline.source and timed_out.exhaustive is True
        assert adapter.calls == 1 and len(adapter.received[0][1]) == 10
        assert guard.stats["timeout_fallbacks"] == 1
        assert guard.stats["applied"] == 0

        # Successful rerank only reorders the verified top-10 candidates and
        # still returns at most the requested limit; invalid IDs are impossible.
        success_adapter = _RerankAdapter(
            scores=[float(index) for index in range(10)]
        )
        success_guard = RerankGuard(success_adapter, timeout_sec=1.0, top_n=10)
        reranked = await _hybrid_service(
            records, tenant, reranker=success_guard
        ).search(context, HybridSearchRequest(query="轻薄本", limit=5))
        assert reranked.rerank_status == "applied"
        assert reranked.rerank_applied is True and reranked.degraded is False
        received_docs = success_adapter.received[0][1]
        assert len(received_docs) == 10
        expected_first_five = []
        for text in list(reversed(received_docs))[:5]:
            match = re.search(r"候选商品 (\d+)", text)
            assert match is not None
            expected_first_five.append(f"P{int(match.group(1)):02d}")
        assert [item.sku_id for item in reranked.items] == expected_first_five
        assert len(success_adapter.received[0][1]) == 10
        assert set(item.sku_id for item in reranked.items) <= {
            record.sku_id for record in records
        }

        # Adapter errors also fall back to the exact RRF order.
        error_adapter = _RerankAdapter(mode="error")
        error_guard = RerankGuard(error_adapter, timeout_sec=1.0, top_n=10)
        fallback = await _hybrid_service(
            records, tenant, reranker=error_guard
        ).search(context, HybridSearchRequest(query="轻薄本", limit=5))
        assert [item.sku_id for item in fallback.items] == baseline_ids
        assert fallback.rerank_status == "error_fallback"
        assert fallback.degraded is True and fallback.rerank_applied is False

        # A disabled guard never calls the adapter and keeps RRF order.
        disabled_adapter = _RerankAdapter()
        disabled = RerankGuard(disabled_adapter, enabled=False)
        disabled_result = await _hybrid_service(
            records, tenant, reranker=disabled
        ).search(context, HybridSearchRequest(query="轻薄本", limit=5))
        assert [item.sku_id for item in disabled_result.items] == baseline_ids
        assert disabled_result.rerank_status == "disabled"
        assert disabled_result.degraded is False
        assert disabled_adapter.calls == 0

    _run(scenario())


def test_f21_rerank_oom_unloads_pauses_offline_probes_and_resumes_without_duplicates():
    class _FlakyEmbedClient:
        def __init__(self):
            self.fail = True
            self.calls = 0

        async def embed(self, texts, *, batch_size=None, max_length=None, timeout=None):
            self.calls += 1
            if self.fail:
                raise EmbeddingUnavailableError("embedding_oom")
            return type(
                "Result",
                (),
                {"vectors": tuple((1.0, 0.0) for _ in texts)},
            )()

    embed_client = _FlakyEmbedClient()
    embedding_guard = EmbeddingGuard(embed_client, batch_size=2, probe_timeout_sec=1.0)
    resource_guard = ResourceGuard(
        probe=lambda: MemorySample(16384, 8192, 128, oom_count=0),
        available_floor_mb=2048,
    )
    adapter = _RerankAdapter(mode="oom")
    guard = RerankGuard(
        adapter,
        timeout_sec=1.0,
        probe_timeout_sec=1.0,
        top_n=10,
        resource_guard=resource_guard,
        on_oom=embedding_guard.note_failure,
    )
    offline_items = [(f"doc-{i}", f"离线文档 {i}") for i in range(5)]

    async def scenario():
        outcome = await guard.rerank("查询", ["文档A", "文档B"])
        assert outcome.status == "oom_fallback"
        assert outcome.applied is False and outcome.degraded is True
        assert outcome.order == (0, 1) and outcome.scores is None
        assert adapter.calls == 1 and adapter.unloads == 1
        assert guard.unloaded is True and guard.reason == "rerank_oom"
        assert guard.stats["oom_fallbacks"] == 1 and guard.stats["unloads"] == 1
        assert resource_guard.oom_count == 1
        assert resource_guard.snapshot()["actions"]["oom_events"] == 1
        assert embedding_guard.paused is True
        assert embedding_guard.reason == "rerank_oom"

        # Offline batching is paused; all pending items stay intact, no calls.
        paused_batch = await embedding_guard.embed_documents(offline_items)
        assert paused_batch.processed == ()
        assert paused_batch.pending == tuple(offline_items)
        assert paused_batch.paused is True
        assert embed_client.calls == 0

        # While unloaded, rerank requests fall back without touching adapter.
        second = await guard.rerank("查询", ["文档A", "文档B"])
        assert second.status == "unloaded_fallback"
        assert second.degraded is True and adapter.calls == 1

        # Failed probes keep the guard unloaded/paused.
        assert await guard.probe_and_resume() is False
        assert guard.unloaded is True
        assert await embedding_guard.probe_and_resume() is False
        assert embedding_guard.paused is True

        # Recovery: small probes succeed, then pending offline batch resumes
        # once with no duplicate processed item IDs.
        adapter.mode = "ok"
        embed_client.fail = False
        assert await guard.probe_and_resume() is True
        assert guard.unloaded is False and guard.reason is None
        assert await embedding_guard.probe_and_resume() is True
        assert embedding_guard.paused is False

        resumed = await embedding_guard.embed_documents(paused_batch.pending)
        assert resumed.paused is False and resumed.pending == ()
        processed_ids = [item_id for item_id, _vector in resumed.processed]
        assert processed_ids == [item_id for item_id, _text in offline_items]
        assert len(processed_ids) == len(set(processed_ids)) == 5

        applied = await guard.rerank("查询", ["文档A", "文档B"])
        assert applied.status == "applied" and applied.applied is True
        assert guard.stats["probe_successes"] == 1
        assert guard.stats["probe_failures"] == 1

    _run(scenario())


def test_f22_memory_pressure_guard_stops_eval_limits_import_reduces_modes_and_records(monkeypatch):
    samples = iter(
        [
            MemorySample(16384, 4096, 100),               # normal baseline
            MemorySample(16384, 4096, 110),               # normal
            MemorySample(16384, 1024, 200, oom_count=1),  # low available
            MemorySample(16384, 900, 220, oom_count=1),   # low available
            MemorySample(16384, 800, 240, oom_count=1),   # sustained -> pressure
            MemorySample(16384, 4096, 150),               # recovery 1
            MemorySample(16384, 4096, 120),               # recovery 2 -> normal
        ]
    )
    guard = ResourceGuard(
        probe=lambda: next(samples),
        available_floor_mb=2048,
        sustained_samples=3,
        recovery_samples=2,
        swap_growth_mb=512,
        max_import_rows=500,
        pressure_import_rows=50,
    )

    async def scenario():
        guard.observe()
        guard.observe()
        assert guard.pressured is False
        guard.observe()
        guard.observe()
        assert guard.pressured is False
        guard.observe()
        assert guard.pressured is True
        snap = guard.snapshot()
        assert snap["state"] == "pressure" and snap["pressured"] is True
        assert snap["oom_count"] == 1
        assert snap["swap_peak_mb"] == 240
        assert snap["swap_baseline_mb"] == 100
        assert snap["available_min_mb"] == 800
        assert snap["actions"]["enter_pressure"] == 1
        assert snap["actions"]["stop_background_evaluation"] == 1
        assert snap["actions"]["limit_imports"] == 1
        assert snap["actions"]["reduce_eval_modes"] == 1
        assert snap["actions"]["oom_events"] == 1

        assert guard.import_limit(200) == 50
        with pytest.raises(ResourcePressureError):
            guard.check_import_size(80)
        assert guard.snapshot()["actions"]["imports_limited"] == 1
        assert guard.allowed_eval_modes(
            ("es_only", "vector_only", "hybrid", "graph_on_demand")
        ) == ("es_only", "vector_only")
        assert guard.evaluation_should_stop() is True

        # Real CatalogService rejects oversized import batches under pressure
        # before touching any database row.
        catalog = CatalogService(None, resource_guard=guard)
        with pytest.raises(ImportLimitedError):
            await catalog.import_products(
                _ctx(), [{"sku_id": f"SKU-{i}"} for i in range(60)]
            )
        assert guard.snapshot()["actions"]["imports_limited"] == 2

        guard.observe()  # recovery sample 1
        assert guard.pressured is True
        guard.observe()  # recovery sample 2 -> exit pressure
        assert guard.pressured is False
        assert guard.import_limit(200) == 200
        assert guard.allowed_eval_modes(
            ("es_only", "vector_only", "hybrid", "graph_on_demand")
        ) == ("es_only", "vector_only", "hybrid", "graph_on_demand")
        assert guard.snapshot()["actions"]["exit_pressure"] == 1

        # Swap growth alone (available memory normal) triggers protection.
        swap_samples = iter(
            [
                MemorySample(16384, 5000, 100),
                MemorySample(16384, 5000, 700),
                MemorySample(16384, 5000, 760),
                MemorySample(16384, 5000, 820),
            ]
        )
        swap_guard = ResourceGuard(
            probe=lambda: next(swap_samples),
            available_floor_mb=1024,
            sustained_samples=3,
            swap_growth_mb=512,
        )
        for _ in range(4):
            swap_guard.observe()
        assert swap_guard.pressured is True
        assert swap_guard.snapshot()["swap_peak_mb"] == 820

        # Background evaluation stops on sustained pressure and returns a
        # partial report instead of continuing all combinations.
        dataset = fixed_eval_dataset()
        eval_samples = iter(
            [MemorySample(16384, 5000, 100)] * 5
            + [MemorySample(16384, 1024, 300)] * 60
        )
        eval_guard = ResourceGuard(
            probe=lambda: next(eval_samples),
            available_floor_mb=2048,
            sustained_samples=2,
        )
        calls = 0

        async def product_search(mode, query):
            nonlocal calls
            calls += 1
            return list(query.relevant_skus), {"graph_status": query.expected_compat}

        async def knowledge_search(mode, query):
            nonlocal calls
            calls += 1
            return list(query.relevant_chunk_ids), {}

        tick = {"value": 0.0}

        def perf():
            tick["value"] += 1.0
            return tick["value"] / 1000.0

        report = await run_retrieval_evaluation(
            dataset,
            product_search=product_search,
            knowledge_search=knowledge_search,
            resource_guard=eval_guard,
            perf_counter=perf,
        )
        assert report["stopped"] is True
        assert report["stop_reason"] == "memory_pressure"
        assert calls == report["queries_executed"] <= 7
        assert eval_guard.pressured is True
        assert eval_guard.snapshot()["actions"]["stop_background_evaluation"] == 1
        es_model = report["results"]["es_only"]["model"]
        assert es_model["status"] == "measured"
        assert es_model["stopped_early"] is True
        assert es_model["query_count"] < 40
        assert report["results"]["graph_on_demand"]["policy"]["status"] == "not_applicable"
        assert any(
            item["mode"] == "hybrid"
            and item["status"] in {"stopped", "not_run"}
            for item in report["not_measured"]
        )

        # Already-pressured guard shrinks run combinations and executes nothing.
        pressured_samples = iter([MemorySample(16384, 512, 300)] * 10)
        blocked_guard = ResourceGuard(
            probe=lambda: next(pressured_samples),
            available_floor_mb=2048,
            sustained_samples=2,
        )
        blocked_guard.observe()
        blocked_guard.observe()
        assert blocked_guard.pressured is True
        blocked_calls = 0

        async def blocked_search(mode, query):
            nonlocal blocked_calls
            blocked_calls += 1
            return [], {}

        blocked_report = await run_retrieval_evaluation(
            dataset,
            product_search=blocked_search,
            knowledge_search=blocked_search,
            resource_guard=blocked_guard,
        )
        assert blocked_report["config"]["modes"] == ["es_only", "vector_only"]
        assert blocked_report["config"]["reduced_modes"] == ["es_only", "vector_only"]
        assert blocked_report["stopped"] is True
        assert blocked_calls == 0
        assert blocked_report["results"]["hybrid"]["model"]["status"] == "not_run"
        assert (
            blocked_report["results"]["hybrid"]["model"]["reason"]
            == "memory_pressure_reduced_modes"
        )

    _run(scenario())


def test_http_reranker_protocol_timeout_oom_unload_and_validation():
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read().decode("utf-8")
        seen.append((request.url.path, body))
        if request.url.path == "/rerank/unload":
            return httpx.Response(200, json={"unloaded": True})
        if request.url.path == "/rerank":
            payload = __import__("json").loads(body)
            if payload["query"] == "timeout":
                raise httpx.ReadTimeout("simulated timeout")
            if payload["query"] == "oom":
                return httpx.Response(503, json={"error": "rerank_oom"})
            if payload["query"] == "down":
                return httpx.Response(503, json={"error": "rerank_unavailable"})
            return httpx.Response(
                200,
                json={
                    "scores": [0.75, 0.25][: len(payload["documents"])],
                    "model": "BAAI/bge-reranker-large",
                    "device": "cuda:0",
                    "fp16": True,
                    "elapsed_ms": 12.5,
                    "metrics": {"loaded": True},
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    async def scenario():
        client = HttpReranker(
            "http://rerank.test:8092",
            timeout_sec=1.0,
            transport=httpx.MockTransport(handler),
        )
        try:
            result = await client.rerank("退货政策", ["文档A", "文档B"])
            assert result.scores == (0.75, 0.25)
            assert result.model == "BAAI/bge-reranker-large"
            assert result.device == "cuda:0" and result.fp16 is True
            assert result.elapsed_ms == 12.5
            with pytest.raises(Exception) as timeout_exc:
                await client.rerank("timeout", ["文档"])
            assert getattr(timeout_exc.value, "code", "") == "RERANK_TIMEOUT"
            with pytest.raises(Exception) as oom_exc:
                await client.rerank("oom", ["文档"])
            assert getattr(oom_exc.value, "code", "") == "RERANK_OOM"
            with pytest.raises(Exception) as down_exc:
                await client.rerank("down", ["文档"])
            assert getattr(down_exc.value, "code", "") == "RERANK_UNAVAILABLE"
            assert await client.unload() is True
            with pytest.raises(Exception):
                await client.rerank("q", [])
            with pytest.raises(Exception):
                await client.rerank("q", ["x"] * 11)
            with pytest.raises(Exception):
                await client.rerank("", ["x"])
            with pytest.raises(ValueError):
                HttpReranker("ftp://bad")
        finally:
            await client.aclose()

    _run(scenario())
    assert any(path == "/rerank" for path, _ in seen)
    assert any(path == "/rerank/unload" for path, _ in seen)
