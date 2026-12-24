"""Retrieval comparison runner: ES, Milvus, hybrid, on-demand graph, optional rerank.

The runner executes a fixed evaluation dataset through caller-supplied async
retrievers, records Recall@10, MRR, NDCG@10 and P95 latency per query type and
mode, and explicitly marks unmeasured or not-applicable cells (for example
rerank when ``ENABLE_RERANK=0``). With a ResourceGuard, every query checks
memory pressure and stops background evaluation when the guard is protected.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping, Sequence

from app.evaluation.dataset import EvalDataset, QUERY_TYPES
from app.evaluation.metrics import EVAL_K, aggregate_metrics, evaluate_ranking

ProductSearch = Callable[[str, Any], Awaitable[tuple[Sequence[str], Mapping[str, Any] | None]]]
KnowledgeSearch = Callable[[str, Any], Awaitable[tuple[Sequence[str], Mapping[str, Any] | None]]]

PRODUCT_QUERY_TYPES = ("model", "fuzzy", "compatibility", "multi_turn")
KNOWLEDGE_QUERY_TYPES = ("policy",)
PRODUCT_MODES = ("es_only", "vector_only", "hybrid", "graph_on_demand")
KNOWLEDGE_MODES = ("es_only", "vector_only", "hybrid")
ALL_MODES = PRODUCT_MODES


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _status_cell(status: str, reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, "reason": reason, **extra}


async def run_retrieval_evaluation(
    dataset: EvalDataset,
    *,
    product_search: ProductSearch,
    knowledge_search: KnowledgeSearch,
    rerank_search: ProductSearch | None = None,
    rerank_reason: str | None = None,
    resource_guard: Any | None = None,
    k: int = EVAL_K,
    perf_counter: Callable[[], float] = time.perf_counter,
    clock: Callable[[], datetime] = _utcnow,
) -> dict[str, Any]:
    if not isinstance(dataset, EvalDataset):
        raise TypeError("dataset must be an EvalDataset")
    modes = list(PRODUCT_MODES)
    reduced_modes: tuple[str, ...] | None = None
    if resource_guard is not None and getattr(resource_guard, "pressured", False):
        reduced_modes = tuple(resource_guard.allowed_eval_modes(modes))
        modes = list(reduced_modes)

    results: dict[str, dict[str, Any]] = {}
    not_measured: list[dict[str, str]] = []
    executed = 0
    stopped = False
    stop_reason: str | None = None

    def check_pressure() -> bool:
        nonlocal stopped, stop_reason
        if resource_guard is None:
            return True
        resource_guard.observe()
        if resource_guard.evaluation_should_stop():
            stopped = True
            stop_reason = "memory_pressure"
            return False
        return True

    for mode in PRODUCT_MODES:
        results[mode] = {}
        if mode not in modes:
            for query_type in PRODUCT_QUERY_TYPES + KNOWLEDGE_QUERY_TYPES:
                results[mode][query_type] = _status_cell(
                    "not_run", "memory_pressure_reduced_modes"
                )
                not_measured.append(
                    {
                        "mode": mode,
                        "type": query_type,
                        "status": "not_run",
                        "reason": "memory_pressure_reduced_modes",
                    }
                )
            continue
        product_mode_usable = mode in {"es_only", "vector_only", "hybrid", "graph_on_demand"}
        for query_type in PRODUCT_QUERY_TYPES:
            if mode == "graph_on_demand" and query_type != "compatibility":
                results[mode][query_type] = _status_cell(
                    "not_applicable", "graph is queried only for compatibility pairs"
                )
                continue
            query_list = [q for q in dataset.queries if q.query_type == query_type]
            rows: list[dict[str, Any]] = []
            verdicts: list[tuple[Any, Mapping[str, Any]]] = []
            for query in query_list:
                if stopped:
                    break
                if not check_pressure():
                    break
                started = perf_counter()
                ranked, meta = await product_search(mode, query)
                elapsed_ms = (perf_counter() - started) * 1000.0
                metrics = evaluate_ranking(ranked, query.relevant_skus, k=k)
                metrics["latency_ms"] = elapsed_ms
                rows.append(metrics)
                executed += 1
                if query_type == "compatibility" and mode == "graph_on_demand":
                    verdicts.append((query, dict(meta or {})))
            if not rows and stopped:
                results[mode][query_type] = _status_cell(
                    "stopped", "memory_pressure", expected_queries=len(query_list)
                )
                not_measured.append(
                    {
                        "mode": mode,
                        "type": query_type,
                        "status": "stopped",
                        "reason": "memory_pressure",
                    }
                )
                continue
            cell = {
                "status": "measured",
                "expected_queries": len(query_list),
                **aggregate_metrics(rows),
            }
            if stopped and len(rows) < len(query_list):
                cell["stopped_early"] = True
                cell["stop_reason"] = "memory_pressure"
            if query_type == "compatibility" and mode == "graph_on_demand" and verdicts:
                correct = sum(
                    1
                    for query, meta in verdicts
                    if meta.get("graph_status") == query.expected_compat
                )
                cell["graph_verdict_accuracy"] = round(correct / len(verdicts), 6)
                cell["graph_queries"] = len(verdicts)
                cell["graph_degraded_count"] = sum(
                    1 for _query, meta in verdicts if meta.get("degraded")
                )
            results[mode][query_type] = cell

        # Knowledge/policy queries use the knowledge retrieval track.
        for query_type in KNOWLEDGE_QUERY_TYPES:
            if mode == "graph_on_demand":
                results[mode][query_type] = _status_cell(
                    "not_applicable", "graph not used for knowledge queries"
                )
                continue
            if mode not in KNOWLEDGE_MODES:
                results[mode][query_type] = _status_cell(
                    "not_applicable", "knowledge track has no such mode"
                )
                continue
            query_list = [q for q in dataset.queries if q.query_type == query_type]
            rows = []
            for query in query_list:
                if stopped:
                    break
                if not check_pressure():
                    break
                started = perf_counter()
                ranked, _meta = await knowledge_search(mode, query)
                elapsed_ms = (perf_counter() - started) * 1000.0
                metrics = evaluate_ranking(ranked, query.relevant_chunk_ids, k=k)
                metrics["latency_ms"] = elapsed_ms
                rows.append(metrics)
                executed += 1
            if not rows and stopped:
                results[mode][query_type] = _status_cell(
                    "stopped", "memory_pressure", expected_queries=len(query_list)
                )
                continue
            cell = {
                "status": "measured",
                "expected_queries": len(query_list),
                **aggregate_metrics(rows),
            }
            if stopped and len(rows) < len(query_list):
                cell["stopped_early"] = True
                cell["stop_reason"] = "memory_pressure"
            results[mode][query_type] = cell

    rerank_cell: dict[str, Any]
    if rerank_search is None:
        reason = rerank_reason or "rerank disabled (ENABLE_RERANK=0)"
        rerank_cell = _status_cell("not_measured", reason)
        results["rerank"] = {
            query_type: _status_cell("not_measured", reason)
            for query_type in PRODUCT_QUERY_TYPES + KNOWLEDGE_QUERY_TYPES
        }
        not_measured.append(
            {
                "mode": "rerank",
                "type": "all",
                "status": "not_measured",
                "reason": reason,
            }
        )
    elif resource_guard is not None and resource_guard.pressured:
        reason = "memory_pressure_reduced_modes"
        rerank_cell = _status_cell("not_run", reason)
        results["rerank"] = {
            query_type: _status_cell("not_run", reason)
            for query_type in PRODUCT_QUERY_TYPES + KNOWLEDGE_QUERY_TYPES
        }
        not_measured.append(
            {"mode": "rerank", "type": "all", "status": "not_run", "reason": reason}
        )
    else:
        rerank_rows: dict[str, list[dict[str, Any]]] = {
            query_type: [] for query_type in PRODUCT_QUERY_TYPES
        }
        stopped_rerank = False
        for query_type in PRODUCT_QUERY_TYPES:
            for query in [q for q in dataset.queries if q.query_type == query_type]:
                if stopped or stopped_rerank:
                    break
                if not check_pressure():
                    stopped_rerank = True
                    break
                started = perf_counter()
                ranked, _meta = await rerank_search("rerank", query)
                elapsed_ms = (perf_counter() - started) * 1000.0
                metrics = evaluate_ranking(ranked, query.relevant_skus, k=k)
                metrics["latency_ms"] = elapsed_ms
                rerank_rows[query_type].append(metrics)
                executed += 1
        results["rerank"] = {}
        for query_type in PRODUCT_QUERY_TYPES:
            rows = rerank_rows[query_type]
            cell = {
                "status": "measured" if rows else "stopped",
                "expected_queries": sum(
                    1 for q in dataset.queries if q.query_type == query_type
                ),
                **aggregate_metrics(rows),
            }
            if stopped_rerank and not rows:
                cell["reason"] = "memory_pressure"
            results["rerank"][query_type] = cell
        results["rerank"]["policy"] = _status_cell(
            "not_applicable", "rerank applies only to product candidates"
        )
        rerank_cell = _status_cell(
            "measured" if any(rerank_rows.values()) else "stopped",
            "rerank adapter evaluated with real callbacks",
        )

    report = {
        "dataset": dataset.summary(),
        "config": {
            "k": k,
            "modes": modes,
            "reduced_modes": list(reduced_modes) if reduced_modes is not None else None,
            "rerank_enabled": rerank_search is not None,
            "generated_at": clock().astimezone(timezone.utc).isoformat(),
        },
        "results": results,
        "rerank": rerank_cell,
        "not_measured": not_measured,
        "faults": {
            "F06b": {
                "status": "not_applicable" if rerank_search is None else "measured",
                "reason": (
                    rerank_reason or "ENABLE_RERANK=0"
                    if rerank_search is None
                    else None
                ),
            }
        },
        "measured": {
            "product_types": list(PRODUCT_QUERY_TYPES),
            "knowledge_types": list(KNOWLEDGE_QUERY_TYPES),
            "query_types": list(QUERY_TYPES),
        },
        "queries_executed": executed,
        "stopped": stopped,
        "stop_reason": stop_reason,
        "resource_guard": (
            resource_guard.snapshot() if resource_guard is not None else None
        ),
    }
    return report


def format_eval_summary(report: Mapping[str, Any]) -> str:
    """Compact human-readable summary line (safe for logs)."""
    dataset = report.get("dataset", {})
    parts = [
        f"dataset={dataset.get('name')}",
        f"queries={dataset.get('query_count')}",
        f"executed={report.get('queries_executed')}",
        f"stopped={report.get('stopped')}",
    ]
    for mode in ("es_only", "vector_only", "hybrid", "graph_on_demand"):
        cells = report.get("results", {}).get(mode, {})
        measured = [cell for cell in cells.values() if cell.get("status") == "measured"]
        if not measured:
            continue
        recall = sum(float(cell["recall_at_10"]) for cell in measured) / len(measured)
        mrr = sum(float(cell["mrr_at_10"]) for cell in measured) / len(measured)
        ndcg = sum(float(cell["ndcg_at_10"]) for cell in measured) / len(measured)
        p95 = max(float(cell["p95_latency_ms"]) for cell in measured)
        parts.append(
            f"{mode}:recall={recall:.4f},mrr={mrr:.4f},ndcg={ndcg:.4f},p95_max={p95:.1f}ms"
        )
    rerank = report.get("rerank", {})
    parts.append(f"rerank={rerank.get('status')}")
    return " ".join(parts)
