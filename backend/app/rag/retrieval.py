"""Hybrid ES+Milvus retrieval, RRF fusion, verified candidates and SQL backfill.

Ordinary product search never calls Neo4j. Compatibility evidence is fetched
only for an explicit pair after tenant authorization and candidate visibility
checks. Failures degrade to the remaining route or bounded SQL, and a degraded
outcome is never marked exhaustive (no claim that the store has no stock).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from app.commerce.catalog import CatalogService, ProductInputError, ProductRecord
from app.iam.tenant import TenantContext
from app.rag.embedding import EmbeddingError, EmbeddingGuard
from app.rag.graph import CompatibilityOutcome, GraphError
from app.rag.milvus import MilvusError, MilvusVectorStore
from app.search.elastic import ElasticProductSearch, SearchBackendError
from app.search.model import extract_model_hint, normalize_model

RRF_K = 60


@dataclass(frozen=True)
class HybridSearchRequest:
    query: str
    category: str | None = None
    max_price_minor: int | None = None
    memory_min_gb: int | None = None
    in_stock_only: bool = True
    exact_model: str | None = None
    limit: int | None = None
    compatibility_pair: tuple[str, str] | None = None


@dataclass(frozen=True)
class RouteStatus:
    name: str
    available: bool
    count: int
    reason: str | None = None


@dataclass(frozen=True)
class HybridSearchResult:
    items: tuple[ProductRecord, ...]
    source: str
    routes: tuple[RouteStatus, ...]
    degraded: bool
    exhaustive: bool
    rejected_candidates: int
    supplemented: int
    limit: int
    verified_candidates: int
    graph_used: bool
    compatibility: CompatibilityOutcome | None = None
    model_hint: str | None = None

    @property
    def empty(self) -> bool:
        return not self.items


def reciprocal_rank_fusion(
    route_rankings: Sequence[Sequence[str]],
    *,
    exact_model_skus: Sequence[str] | set[str] | frozenset[str] = frozenset(),
) -> list[tuple[str, float]]:
    """RRF 1/(60+rank) sum; ties prefer exact model then stable SKU ID."""
    exact = frozenset(exact_model_skus)
    scores: dict[str, float] = {}
    for ranking in route_rankings:
        seen: set[str] = set()
        rank = 0
        for sku in ranking:
            if not isinstance(sku, str) or not sku or sku in seen:
                continue
            seen.add(sku)
            rank += 1
            scores[sku] = scores.get(sku, 0.0) + 1.0 / (RRF_K + rank)
    return sorted(
        scores.items(),
        key=lambda item: (-item[1], 0 if item[0] in exact else 1, item[0]),
    )


def _matches_hard_filters(
    product: ProductRecord,
    request: HybridSearchRequest,
) -> bool:
    if product.status != "active":
        return False
    if request.category is not None and product.category != request.category:
        return False
    if request.max_price_minor is not None and product.price_minor > request.max_price_minor:
        return False
    if request.memory_min_gb is not None:
        if product.memory_gb is None or product.memory_gb < request.memory_min_gb:
            return False
    if request.in_stock_only and not product.in_stock:
        return False
    return True


class HybridSearchService:
    def __init__(
        self,
        *,
        catalog: CatalogService,
        es_search: ElasticProductSearch | None,
        embedding_guard: EmbeddingGuard | None,
        vector_store: MilvusVectorStore | None,
        graph_store: Any | None = None,
        route_timeout_sec: float = 1.5,
        candidate_limit: int = 50,
        verify_limit: int = 30,
        target_limit: int = 5,
    ) -> None:
        if route_timeout_sec <= 0:
            raise ValueError("route timeout must be positive")
        if not 1 <= target_limit <= verify_limit <= candidate_limit <= 50:
            raise ValueError("retrieval limits must satisfy 1 <= target <= verify <= candidate <= 50")
        self._catalog = catalog
        self._es = es_search
        self._guard = embedding_guard
        self._store = vector_store
        self._graph = graph_store
        self._route_timeout = route_timeout_sec
        self._candidate_limit = candidate_limit
        self._verify_limit = verify_limit
        self._target_limit = target_limit

    async def _es_route(self, context: TenantContext, request: HybridSearchRequest,
                        model_hint: str | None) -> tuple[RouteStatus, list[str]]:
        if self._es is None:
            return RouteStatus("es", False, 0, "disabled"), []
        try:
            await asyncio.wait_for(self._es.ensure_index(), timeout=self._route_timeout)
            skus = await asyncio.wait_for(
                self._es.search_skus(
                    tenant_id=str(context.tenant_id), query=request.query,
                    model_hint=model_hint, category=request.category,
                    max_price_minor=request.max_price_minor,
                    memory_min_gb=request.memory_min_gb,
                    in_stock_only=request.in_stock_only,
                    size=self._candidate_limit,
                ),
                timeout=self._route_timeout,
            )
            return RouteStatus("es", True, len(skus), None), list(skus)
        except asyncio.TimeoutError:
            return RouteStatus("es", False, 0, "es_timeout"), []
        except SearchBackendError:
            return RouteStatus("es", False, 0, "es_unavailable"), []
        except Exception as exc:  # noqa: BLE001 - route failure must degrade only this route
            return RouteStatus("es", False, 0, f"es_{type(exc).__name__.lower()}"), []

    async def _vector_route(self, context: TenantContext, request: HybridSearchRequest
                            ) -> tuple[RouteStatus, list[str]]:
        if self._guard is None or self._store is None:
            return RouteStatus("vector", False, 0, "disabled"), []
        if getattr(self._guard, "paused", False):
            return RouteStatus("vector", False, 0, getattr(self._guard, "reason", None) or "embedding_unavailable"), []
        try:
            embedded = await asyncio.wait_for(
                self._guard.embed_query(request.query), timeout=self._route_timeout
            )
        except asyncio.TimeoutError:
            note = getattr(self._guard, "note_failure", None)
            if callable(note):
                note("embedding_timeout")
            return RouteStatus("vector", False, 0, "embedding_timeout"), []
        except (EmbeddingError, Exception) as exc:  # noqa: BLE001
            return RouteStatus("vector", False, 0, getattr(exc, "code", "embedding_error").lower()), []
        if embedded is None:
            return RouteStatus("vector", False, 0, getattr(self._guard, "reason", None) or "embedding_unavailable"), []
        try:
            hits = await asyncio.wait_for(
                self._store.search(
                    tenant_id=str(context.tenant_id),
                    vector=embedded.vectors[0],
                    limit=self._candidate_limit,
                ),
                timeout=self._route_timeout,
            )
            skus = [hit.entity_id for hit in hits]
            return RouteStatus("vector", True, len(skus), None), skus
        except asyncio.TimeoutError:
            return RouteStatus("vector", False, 0, "milvus_timeout"), []
        except MilvusError as exc:
            return RouteStatus("vector", False, 0, exc.code.lower()), []
        except Exception as exc:  # noqa: BLE001
            return RouteStatus("vector", False, 0, f"vector_{type(exc).__name__.lower()}"), []

    async def _sql_search(
        self, context: TenantContext, request: HybridSearchRequest,
        model_hint: str | None, limit: int,
    ) -> list[ProductRecord]:
        return await self._catalog.search_products(
            context,
            query=None if model_hint else request.query,
            exact_model=model_hint,
            category=request.category,
            max_price_minor=request.max_price_minor,
            memory_min_gb=request.memory_min_gb,
            in_stock_only=request.in_stock_only,
            limit=limit,
        )

    async def _compatibility(
        self,
        context: TenantContext,
        request: HybridSearchRequest,
        model_hint: str | None,
    ) -> tuple[CompatibilityOutcome | None, bool]:
        if request.compatibility_pair is None:
            return None, False
        left, right = request.compatibility_pair
        # Product-looking refs must be visible to this tenant before graph use.
        product_refs = [r for r in (left, right) if not str(r).startswith("std:")]
        if product_refs:
            visible = await self._catalog.fetch_search_candidates(context, product_refs)
            if any(ref not in visible for ref in product_refs):
                return CompatibilityOutcome(
                    "unknown", (), False, "reference_not_visible"
                ), False
        if self._graph is None:
            return CompatibilityOutcome("unknown", (), True, "graph_unavailable"), False
        try:
            return await self._graph.check_compatibility(context, left, right), True
        except GraphError:
            return CompatibilityOutcome("unknown", (), True, "graph_unavailable"), True
        except Exception:  # noqa: BLE001 - no compatibility promise on graph failure
            return CompatibilityOutcome("unknown", (), True, "graph_unavailable"), True

    async def search(
        self, context: TenantContext, request: HybridSearchRequest
    ) -> HybridSearchResult:
        if not isinstance(request.query, str) or not request.query.strip() or len(request.query) > 200 or "\x00" in request.query:
            raise ProductInputError("query is invalid")
        limit = self._target_limit if request.limit is None else request.limit
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= self._target_limit:
            raise ProductInputError(f"limit must be in [1, {self._target_limit}]")
        if request.compatibility_pair is not None:
            if (not isinstance(request.compatibility_pair, tuple)
                    or len(request.compatibility_pair) != 2
                    or any(not isinstance(x, str) or not x for x in request.compatibility_pair)):
                raise ProductInputError("compatibility_pair must contain two references")
        await self._catalog.authorize_search(context)
        query = request.query.strip()
        model_hint = (
            normalize_model(request.exact_model)
            if request.exact_model is not None
            else extract_model_hint(query)
        )
        (es_status, es_skus), (vec_status, vec_skus) = await asyncio.gather(
            self._es_route(context, request, model_hint),
            self._vector_route(context, request),
        )
        routes = (es_status, vec_status)
        es_ok, vec_ok = es_status.available, vec_status.available

        if not es_ok and not vec_ok:
            items = await self._sql_search(context, request, model_hint, limit)
            compat, graph_used = await self._compatibility(context, request, model_hint)
            return HybridSearchResult(
                items=tuple(items), source="sql_fallback", routes=routes,
                degraded=True, exhaustive=False, rejected_candidates=0,
                supplemented=0, limit=limit, verified_candidates=0,
                graph_used=graph_used, compatibility=compat, model_hint=model_hint,
            )

        fused_scores: dict[str, float] = {}
        if es_ok and vec_ok:
            fused = reciprocal_rank_fusion([es_skus, vec_skus])
            fused_scores = dict(fused)
            candidate_skus = [sku for sku, _ in fused[: self._verify_limit]]
        else:
            ranking = es_skus if es_ok else vec_skus
            candidate_skus = []
            seen: set[str] = set()
            for sku in ranking:
                if sku not in seen:
                    seen.add(sku)
                    candidate_skus.append(sku)
                if len(candidate_skus) >= self._verify_limit:
                    break

        authoritative = await self._catalog.fetch_search_candidates(context, candidate_skus)
        if es_ok and vec_ok:
            exact_models = {
                sku for sku, record in authoritative.items()
                if model_hint is not None and isinstance(record.attributes.get("model"), str)
                and normalize_model(record.attributes["model"]) == model_hint
            }
            ordered = [sku for sku, _ in reciprocal_rank_fusion(
                [es_skus, vec_skus], exact_model_skus=exact_models
            ) if sku in authoritative]
        else:
            ordered = [sku for sku in candidate_skus if sku in authoritative]

        validated: list[ProductRecord] = []
        rejected = 0
        for sku in ordered:
            record = authoritative[sku]
            if not _matches_hard_filters(record, request):
                rejected += 1
                continue
            validated.append(record)
            if len(validated) >= limit:
                break

        supplemented = 0
        if len(validated) < limit:
            seen = {item.sku_id for item in validated}
            for row in await self._sql_search(context, request, model_hint, limit):
                if row.sku_id in seen:
                    continue
                if not _matches_hard_filters(row, request):
                    continue
                validated.append(row)
                seen.add(row.sku_id)
                supplemented += 1
                if len(validated) >= limit:
                    break

        base_source = "hybrid" if es_ok and vec_ok else ("es_only" if es_ok else "vector_only")
        source = f"{base_source}+sql_supplement" if supplemented else base_source
        compat, graph_used = await self._compatibility(context, request, model_hint)
        route_degraded = not (es_ok and vec_ok)
        degraded = route_degraded or bool(compat is not None and compat.degraded)
        return HybridSearchResult(
            items=tuple(validated[:limit]),
            source=source,
            routes=routes,
            degraded=degraded,
            exhaustive=bool(es_ok and vec_ok),
            rejected_candidates=rejected,
            supplemented=supplemented,
            limit=limit,
            verified_candidates=len(candidate_skus),
            graph_used=graph_used,
            compatibility=compat,
            model_hint=model_hint,
        )
