from __future__ import annotations

import asyncio
import math

import pytest

from app.evaluation import (
    EvalQuery,
    aggregate_metrics,
    evaluate_ranking,
    fixed_eval_dataset,
    format_eval_summary,
    percentile,
    run_retrieval_evaluation,
)
from app.rag.resources import MemorySample, ResourceGuard


def _run(coro):
    return asyncio.run(coro)


def test_fixed_200_query_dataset_types_holdout_split_and_stable_digest():
    first = fixed_eval_dataset()
    second = fixed_eval_dataset()
    assert first.digest == second.digest and len(first.digest) == 64
    assert len(first.queries) == 200
    counts = {name: 0 for name in ("model", "fuzzy", "compatibility", "policy", "multi_turn")}
    for query in first.queries:
        counts[query.query_type] += 1
        assert query.split == "holdout"
        assert query.query_id and query.text and query.family
        assert len(query.text) <= 200
        if query.query_type == "policy":
            assert query.relevant_chunk_ids and query.family.startswith("policy:")
            assert query.relevant_skus == ()
        else:
            assert query.relevant_skus and query.relevant_chunk_ids == ()
        if query.query_type == "compatibility":
            assert query.compatibility_pair and query.expected_compat in {"compatible", "incompatible"}
        if query.query_type == "multi_turn":
            assert len(query.turns) == 2
    assert counts == {
        "model": 40, "fuzzy": 40, "compatibility": 40, "policy": 40, "multi_turn": 40
    }
    summary = first.summary()
    assert summary["query_count"] == 200
    assert summary["queries_by_type"] == counts
    assert summary["queries_by_split"] == {"holdout": 200, "calibration": 0}
    assert summary["product_count"] == 36
    assert summary["products_by_split"] == {"holdout": 18, "calibration": 18}
    assert summary["knowledge_doc_count"] == 10
    assert summary["graph_relation_count"] == 72
    assert summary["holdout_families"] == ["F07", "F08", "F09", "F10", "F11", "F12"]
    assert summary["calibration_families"] == ["F01", "F02", "F03", "F04", "F05", "F06"]
    # Relevance labels cover both memory variants and graph relations are seeded.
    assert any(q.query_type == "model" and q.relevant_skus == ("EV-F07-16",) for q in first.queries)
    assert len({rel.left_ref for rel in first.graph_relations}) == 18
    assert any(rel.status == "incompatible" for rel in first.graph_relations)
    assert any(rel.status == "compatible" for rel in first.graph_relations)


def test_metrics_recall_mrr_ndcg_p95_and_aggregates():
    exact = evaluate_ranking(["a", "x", "b", "a"], ["a", "b"])
    assert exact["recall"] == 1.0
    assert exact["mrr"] == 1.0
    expected_dcg = 1.0 + 1.0 / math.log2(4)
    expected_idcg = 1.0 + 1.0 / math.log2(3)
    assert exact["ndcg"] == pytest.approx(round(expected_dcg / expected_idcg, 6))

    partial = evaluate_ranking(["x", "b", "y"], ["a", "b"], k=10)
    assert partial["recall"] == 0.5
    assert partial["mrr"] == 0.5
    assert partial["ndcg"] == pytest.approx(
        round((1.0 / math.log2(3)) / (1.0 + 1.0 / math.log2(3)), 6)
    )
    # K cutoff truncates ranked list and ideal labels.
    cutoff = evaluate_ranking(["x", "y", "a"], ["a", "b"], k=2)
    assert cutoff["recall"] == 0.0 and cutoff["mrr"] == 0.0 and cutoff["ndcg"] == 0.0
    with pytest.raises(ValueError):
        evaluate_ranking(["a"], [])
    with pytest.raises(ValueError):
        evaluate_ranking(["a"], ["b"], k=0)

    assert percentile([], 95) == 0.0
    assert percentile([float(i) for i in range(1, 101)], 95) == 95.0
    assert percentile([10.0, 20.0, 30.0], 50) == 20.0
    with pytest.raises(ValueError):
        percentile([1.0], 0)

    rows = [
        {"recall": 1.0, "mrr": 1.0, "ndcg": 1.0, "latency_ms": 10.0},
        {"recall": 0.5, "mrr": 0.5, "ndcg": 0.25, "latency_ms": 30.0},
        {"recall": 0.0, "mrr": 0.0, "ndcg": 0.0, "latency_ms": 20.0},
    ]
    agg = aggregate_metrics(rows)
    assert agg == {
        "query_count": 3,
        "recall_at_10": 0.5,
        "mrr_at_10": 0.5,
        "ndcg_at_10": round((1.0 + 0.25 + 0.0) / 3, 6),
        "p95_latency_ms": 30.0,
    }
    assert aggregate_metrics([])["query_count"] == 0


def test_runner_measures_all_modes_by_type_and_marks_rerank_unmeasured():
    dataset = fixed_eval_dataset()
    executed_cells: list[tuple[str, str]] = []

    async def product_search(mode, query):
        executed_cells.append((mode, query.query_type))
        if mode == "graph_on_demand":
            assert query.compatibility_pair is not None
            return [sku for sku in query.relevant_skus][:10], {
                "graph_status": query.expected_compat,
                "degraded": False,
                "graph_used": True,
            }
        # Deterministic ranking: relevant first, then distractor.
        return list(query.relevant_skus)[:10], {"graph_used": False, "degraded": False}

    async def knowledge_search(mode, query):
        executed_cells.append((mode, query.query_type))
        return list(query.relevant_chunk_ids), {"available": True}

    tick = {"value": 0.0}

    def perf():
        tick["value"] += 1.0
        return tick["value"] / 1000.0

    async def scenario():
        report = await run_retrieval_evaluation(
            dataset,
            product_search=product_search,
            knowledge_search=knowledge_search,
            perf_counter=perf,
        )
        return report

    report = _run(scenario())
    assert report["dataset"]["query_count"] == 200
    assert report["config"]["modes"] == [
        "es_only", "vector_only", "hybrid", "graph_on_demand"
    ]
    assert report["config"]["rerank_enabled"] is False
    assert report["stopped"] is False and report["stop_reason"] is None
    # 3 product modes x 160 product queries + 40 graph compat queries
    # + 3 knowledge modes x 40 policy queries = 640.
    assert report["queries_executed"] == 640
    assert len(executed_cells) == 640
    for mode in ("es_only", "vector_only", "hybrid"):
        for query_type in ("model", "fuzzy", "compatibility", "multi_turn", "policy"):
            cell = report["results"][mode][query_type]
            assert cell["status"] == "measured"
            assert cell["query_count"] == 40
            assert cell["expected_queries"] == 40
            assert cell["recall_at_10"] == 1.0
            assert cell["mrr_at_10"] == 1.0
            assert cell["ndcg_at_10"] == 1.0
            assert cell["p95_latency_ms"] > 0
    graph = report["results"]["graph_on_demand"]
    assert graph["compatibility"]["status"] == "measured"
    assert graph["compatibility"]["query_count"] == 40
    assert graph["compatibility"]["graph_verdict_accuracy"] == 1.0
    assert graph["compatibility"]["graph_queries"] == 40
    assert graph["compatibility"]["graph_degraded_count"] == 0
    for query_type in ("model", "fuzzy", "multi_turn"):
        assert graph[query_type]["status"] == "not_applicable"
    assert graph["policy"]["status"] == "not_applicable"
    assert report["results"]["rerank"]["model"]["status"] == "not_measured"
    assert report["results"]["rerank"]["policy"]["status"] == "not_measured"
    assert report["rerank"]["status"] == "not_measured"
    assert "ENABLE_RERANK=0" in report["rerank"]["reason"]
    assert report["faults"]["F06b"]["status"] == "not_applicable"
    assert report["faults"]["F06b"]["reason"] == "ENABLE_RERANK=0"
    assert any(item["mode"] == "rerank" for item in report["not_measured"])
    summary = format_eval_summary(report)
    assert "dataset=" in summary and "es_only:" in summary and "rerank=not_measured" in summary


def test_runner_records_real_rerank_mode_when_callback_enabled():
    dataset = fixed_eval_dataset()

    async def product_search(mode, query):
        return list(query.relevant_skus), {}

    async def knowledge_search(mode, query):
        return list(query.relevant_chunk_ids), {}

    async def rerank_search(mode, query):
        return list(reversed(query.relevant_skus)), {}

    async def scenario():
        return await run_retrieval_evaluation(
            dataset,
            product_search=product_search,
            knowledge_search=knowledge_search,
            rerank_search=rerank_search,
        )

    report = _run(scenario())
    assert report["config"]["rerank_enabled"] is True
    assert report["rerank"]["status"] == "measured"
    assert report["faults"]["F06b"]["status"] == "measured"
    for query_type in ("model", "fuzzy", "compatibility", "multi_turn"):
        cell = report["results"]["rerank"][query_type]
        assert cell["status"] == "measured"
        assert cell["query_count"] == 40
    assert report["results"]["rerank"]["policy"]["status"] == "not_applicable"
    assert report["queries_executed"] == 640 + 160
