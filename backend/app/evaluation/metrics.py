"""Ranking metrics for the fixed retrieval evaluation (K=10)."""
from __future__ import annotations

import math
from typing import Any, Iterable, Sequence

EVAL_K = 10


def _unique(ranked_ids: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in ranked_ids:
        if not isinstance(item, str) or item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return ordered


def evaluate_ranking(
    ranked_ids: Sequence[str],
    relevant_ids: Iterable[str],
    *,
    k: int = EVAL_K,
) -> dict[str, float]:
    if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= 100:
        raise ValueError("k must be in [1, 100]")
    relevant = {item for item in relevant_ids if isinstance(item, str)}
    if not relevant:
        raise ValueError("relevant_ids must not be empty")
    ranked = _unique(ranked_ids)[:k]
    hits = [1 if item in relevant else 0 for item in ranked]
    recall = sum(hits) / len(relevant)
    reciprocal = 0.0
    for rank, hit in enumerate(hits, start=1):
        if hit:
            reciprocal = 1.0 / rank
            break
    dcg = 0.0
    for rank, hit in enumerate(hits, start=1):
        if hit:
            dcg += 1.0 / math.log2(rank + 1)
    ideal_hits = min(len(relevant), k)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_hits + 1))
    ndcg = dcg / idcg if idcg > 0 else 0.0
    return {
        "recall": round(recall, 6),
        "mrr": round(reciprocal, 6),
        "ndcg": round(ndcg, 6),
    }


def percentile(values: Sequence[float], percentile_value: float = 95.0) -> float:
    if not 0 < percentile_value <= 100:
        raise ValueError("percentile must be in (0, 100]")
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    rank = math.ceil(percentile_value / 100.0 * len(ordered))
    index = max(0, min(len(ordered) - 1, rank - 1))
    return ordered[index]


def aggregate_metrics(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {
            "query_count": 0,
            "recall_at_10": 0.0,
            "mrr_at_10": 0.0,
            "ndcg_at_10": 0.0,
            "p95_latency_ms": 0.0,
        }
    count = len(rows)
    return {
        "query_count": count,
        "recall_at_10": round(sum(float(row["recall"]) for row in rows) / count, 6),
        "mrr_at_10": round(sum(float(row["mrr"]) for row in rows) / count, 6),
        "ndcg_at_10": round(sum(float(row["ndcg"]) for row in rows) / count, 6),
        "p95_latency_ms": round(
            percentile([float(row["latency_ms"]) for row in rows], 95.0), 3
        ),
    }
