"""Hybrid ES+Milvus retrieval, RRF fusion, verified candidates and SQL backfill.

Ordinary product search never calls Neo4j. Compatibility evidence is fetched
only for an explicit pair after tenant authorization and candidate visibility
checks. Failures degrade to the remaining route or bounded SQL, and a degraded
outcome is never marked exhaustive (no claim that the store has no stock).

Short-lived query vector reuse is bounded in-process per session, and shared
search candidates are cached only when catalog scope versions prove every
required index target is contiguous and no source change is pending. Cache hits
always re-verify membership and re-read live price/stock from PostgreSQL.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, replace
from typing import Any, Mapping, Sequence

from app.commerce.catalog import CatalogService, ProductInputError, ProductRecord
from app.iam.tenant import TenantContext
from app.rag.embedding import EmbeddingError, EmbeddingGuard
from app.rag.graph import CompatibilityOutcome, GraphError
from app.rag.milvus import MilvusError, MilvusVectorStore
from app.rag.vector_cache import (
    QUERY_PREPROCESS_VERSION,
    is_sensitive_query,
    validate_session_id,
)
from app.search.elastic import ElasticProductSearch, SearchBackendError
from app.search.model import extract_model_hint, normalize_model

RRF_K = 60
_DEFAULT_EMBEDDING_MODEL = "BAAI/bge-m3"
_DEFAULT_INDEX = "cm-products-v1"
_DEFAULT_COLLECTION = "cm_product_vectors_v1"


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
    region: str | None = None
    language: str = "zh"
    session_id: str | None = None
    sensitive: bool = False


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
    cache_status: str = "BYPASS"
    vector_cache_status: str = "BYPASS"
    coverage_complete: bool = True
    catalog_version: int = 0
    rerank_status: str = "disabled"
    rerank_applied: bool = False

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
        vector_cache: Any | None = None,
        candidate_cache: Any | None = None,
        readiness: Any | None = None,
        reranker: Any | None = None,
        embedding_model: str = _DEFAULT_EMBEDDING_MODEL,
        preprocess_version: str = QUERY_PREPROCESS_VERSION,
        index_name: str = _DEFAULT_INDEX,
        vector_collection: str = _DEFAULT_COLLECTION,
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
        self._vector_cache = vector_cache
        self._candidate_cache = candidate_cache
        self._readiness = readiness
        self._reranker = reranker
        self._rerank_top_n = (
            min(10, int(getattr(reranker, "top_n", 10))) if reranker is not None else 0
        )
        self._embedding_model = embedding_model
        self._preprocess_version = preprocess_version
        self._index_name = index_name
        self._vector_collection = vector_collection

    async def _es_route(
        self,
        context: TenantContext,
        request: HybridSearchRequest,
        model_hint: str | None,
    ) -> tuple[RouteStatus, list[str]]:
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

    async def _vector_route(
        self,
        context: TenantContext,
        request: HybridSearchRequest,
        query: str,
        sensitive: bool,
    ) -> tuple[RouteStatus, list[str], str]:
        if self._guard is None or self._store is None:
            return RouteStatus("vector", False, 0, "disabled"), [], "BYPASS"
        if getattr(self._guard, "paused", False):
            return (
                RouteStatus(
                    "vector", False, 0,
                    getattr(self._guard, "reason", None) or "embedding_unavailable",
                ),
                [],
                "BYPASS",
            )
        cache_usable = (
            self._vector_cache is not None
            and request.session_id is not None
            and not sensitive
        )
        if self._vector_cache is not None and sensitive:
            self._vector_cache.note_bypass()
        vector: Sequence[float] | None = None
        cache_status = "BYPASS"
        if cache_usable:
            cached = self._vector_cache.lookup(
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                session_id=request.session_id,
                query=query,
                model=self._embedding_model,
                preprocess_version=self._preprocess_version,
            )
            if cached is not None:
                vector = cached
                cache_status = "HIT"
            else:
                cache_status = "MISS"
        if vector is None:
            try:
                embedded = await asyncio.wait_for(
                    self._guard.embed_query(query), timeout=self._route_timeout
                )
            except asyncio.TimeoutError:
                note = getattr(self._guard, "note_failure", None)
                if callable(note):
                    note("embedding_timeout")
                return RouteStatus("vector", False, 0, "embedding_timeout"), [], cache_status
            except (EmbeddingError, Exception) as exc:  # noqa: BLE001
                return (
                    RouteStatus("vector", False, 0, getattr(exc, "code", "embedding_error").lower()),
                    [],
                    cache_status,
                )
            if embedded is None:
                return (
                    RouteStatus(
                        "vector", False, 0,
                        getattr(self._guard, "reason", None) or "embedding_unavailable",
                    ),
                    [],
                    cache_status,
                )
            vector = embedded.vectors[0]
            if cache_usable:
                try:
                    self._vector_cache.store(
                        tenant_id=context.tenant_id,
                        user_id=context.user_id,
                        session_id=request.session_id,
                        query=query,
                        vector=vector,
                        model=self._embedding_model,
                        preprocess_version=self._preprocess_version,
                    )
                except ValueError:
                    cache_status = "BYPASS"
        try:
            hits = await asyncio.wait_for(
                self._store.search(
                    tenant_id=str(context.tenant_id),
                    vector=vector,
                    limit=self._candidate_limit,
                ),
                timeout=self._route_timeout,
            )
            skus = [hit.entity_id for hit in hits]
            return RouteStatus("vector", True, len(skus), None), skus, cache_status
        except asyncio.TimeoutError:
            return RouteStatus("vector", False, 0, "milvus_timeout"), [], cache_status
        except MilvusError as exc:
            return RouteStatus("vector", False, 0, exc.code.lower()), [], cache_status
        except Exception as exc:  # noqa: BLE001
            return (
                RouteStatus("vector", False, 0, f"vector_{type(exc).__name__.lower()}"),
                [],
                cache_status,
            )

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

    async def _run_live(
        self,
        context: TenantContext,
        request: HybridSearchRequest,
        query: str,
        model_hint: str | None,
        sensitive: bool,
        *,
        limit: int,
        snapshot: Any | None,
        force_supplement: bool,
    ) -> HybridSearchResult:
        coverage_complete = bool(snapshot.ready) if snapshot is not None else True
        catalog_version = int(snapshot.catalog_version) if snapshot is not None else 0
        (es_status, es_skus), (vec_status, vec_skus, vec_cache_status) = await asyncio.gather(
            self._es_route(context, request, model_hint),
            self._vector_route(context, request, query, sensitive),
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
                cache_status="BYPASS",
                vector_cache_status=vec_cache_status,
                coverage_complete=coverage_complete,
                catalog_version=catalog_version,
                rerank_status=(
                    "disabled" if self._reranker is None else "skipped_no_candidates"
                ),
                rerank_applied=False,
            )

        fused: dict[str, float] = {}
        if es_ok and vec_ok:
            scored = reciprocal_rank_fusion([es_skus, vec_skus])
            fused = dict(scored)
            candidate_skus = [sku for sku, _ in scored[: self._verify_limit]]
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

        collect_limit = (
            max(limit, min(self._rerank_top_n, self._verify_limit))
            if self._reranker is not None
            else limit
        )
        validated: list[ProductRecord] = []
        rejected = 0
        for sku in ordered:
            record = authoritative[sku]
            if not _matches_hard_filters(record, request):
                rejected += 1
                continue
            validated.append(record)
            if len(validated) >= collect_limit:
                break

        supplemented = 0
        if len(validated) < limit or force_supplement:
            seen = {item.sku_id for item in validated}
            for row in await self._sql_search(context, request, model_hint, collect_limit):
                if row.sku_id in seen:
                    continue
                if not _matches_hard_filters(row, request):
                    continue
                validated.append(row)
                seen.add(row.sku_id)
                supplemented += 1
                if len(validated) >= collect_limit:
                    break

        rerank_status = "disabled" if self._reranker is None else "skipped_no_candidates"
        rerank_applied = False
        rerank_degraded = False
        if self._reranker is not None and validated:
            head = validated[: self._rerank_top_n]
            documents = [self._rerank_text(record) for record in head]
            try:
                outcome = await self._reranker.rerank(query, documents)
            except Exception:  # noqa: BLE001 - rerank failure falls back to RRF
                outcome = None
            if outcome is None:
                rerank_status = "error_fallback"
                rerank_degraded = True
            else:
                rerank_status = str(getattr(outcome, "status", "error_fallback"))
                rerank_applied = bool(getattr(outcome, "applied", False))
                rerank_degraded = bool(getattr(outcome, "degraded", False))
                if rerank_applied:
                    order = [
                        int(index)
                        for index in getattr(outcome, "order", ())
                        if isinstance(index, int) and 0 <= index < len(head)
                    ]
                    seen_ids: set[str] = set()
                    reordered: list[ProductRecord] = []
                    for index in order:
                        record = head[index]
                        if record.sku_id not in seen_ids:
                            seen_ids.add(record.sku_id)
                            reordered.append(record)
                    for record in head:
                        if record.sku_id not in seen_ids:
                            seen_ids.add(record.sku_id)
                            reordered.append(record)
                    for record in validated[self._rerank_top_n:]:
                        if record.sku_id not in seen_ids:
                            seen_ids.add(record.sku_id)
                            reordered.append(record)
                    validated = reordered

        base_source = "hybrid" if es_ok and vec_ok else ("es_only" if es_ok else "vector_only")
        source = f"{base_source}+sql_supplement" if supplemented else base_source
        compat, graph_used = await self._compatibility(context, request, model_hint)
        route_degraded = not (es_ok and vec_ok)
        degraded = (
            route_degraded
            or bool(compat is not None and compat.degraded)
            or rerank_degraded
        )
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
            cache_status="BYPASS",
            vector_cache_status=vec_cache_status,
            coverage_complete=coverage_complete,
            catalog_version=catalog_version,
            rerank_status=rerank_status,
            rerank_applied=rerank_applied,
        )

    @staticmethod
    def _rerank_text(record: ProductRecord) -> str:
        attributes = json.dumps(
            record.attributes, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        memory = f"{record.memory_gb}GB" if record.memory_gb is not None else ""
        return f"{record.title} {record.category} {memory} {attributes}"[:2000]

    @staticmethod
    def _result_to_payload(result: HybridSearchResult, snapshot: Any) -> dict[str, Any]:
        cacheable = bool(
            result.items
            and result.exhaustive
            and not result.degraded
            and result.compatibility is None
            and result.source != "sql_fallback"
        )
        return {
            "sku_ids": [item.sku_id for item in result.items],
            "source": result.source,
            "routes": [
                {
                    "name": route.name,
                    "available": bool(route.available),
                    "count": int(route.count),
                    "reason": route.reason,
                }
                for route in result.routes
            ],
            "degraded": bool(result.degraded),
            "exhaustive": bool(result.exhaustive),
            "rejected_candidates": int(result.rejected_candidates),
            "supplemented": int(result.supplemented),
            "limit": int(result.limit),
            "verified_candidates": int(result.verified_candidates),
            "model_hint": result.model_hint,
            "vector_cache_status": result.vector_cache_status,
            "cacheable": cacheable,
            "catalog_version": int(snapshot.catalog_version),
            "scope": snapshot.scope,
        }

    async def _materialize(
        self,
        context: TenantContext,
        request: HybridSearchRequest,
        payload: Mapping[str, Any],
        status: str,
        snapshot: Any,
        auth_scope: str,
    ) -> HybridSearchResult | None:
        sku_ids = list(payload["sku_ids"])
        if sku_ids:
            records = await self._catalog.fetch_search_candidates(context, sku_ids)
            items: list[ProductRecord] = []
            for sku in sku_ids:
                record = records.get(sku)
                if record is None or not _matches_hard_filters(record, request):
                    return None
                items.append(record)
        else:
            items = []
        routes = tuple(
            RouteStatus(
                name=route["name"],
                available=bool(route["available"]),
                count=int(route["count"]),
                reason=route.get("reason"),
            )
            for route in payload["routes"]
        )
        return HybridSearchResult(
            items=tuple(items),
            source=str(payload["source"]),
            routes=routes,
            degraded=bool(payload["degraded"]),
            exhaustive=bool(payload["exhaustive"]),
            rejected_candidates=int(payload["rejected_candidates"]),
            supplemented=int(payload["supplemented"]),
            limit=int(payload["limit"]),
            verified_candidates=int(payload["verified_candidates"]),
            graph_used=False,
            compatibility=None,
            model_hint=payload.get("model_hint"),
            cache_status=status,
            vector_cache_status=str(payload.get("vector_cache_status", "BYPASS")),
            coverage_complete=True,
            catalog_version=int(snapshot.catalog_version),
        )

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
        if request.region is not None:
            if (not isinstance(request.region, str)
                    or not 1 <= len(request.region.strip()) <= 32
                    or "\x00" in request.region):
                raise ProductInputError("region is invalid")
        if not isinstance(request.language, str) or not 1 <= len(request.language) <= 16:
            raise ProductInputError("language is invalid")
        if not isinstance(request.sensitive, bool):
            raise ProductInputError("sensitive must be a boolean")
        if request.session_id is not None:
            try:
                validate_session_id(request.session_id)
            except ValueError:
                raise ProductInputError("session_id is invalid") from None

        role = await self._catalog.authorize_search(context)
        auth_scope = str(role) if isinstance(role, str) and role else "member"
        query = request.query.strip()
        model_hint = (
            normalize_model(request.exact_model)
            if request.exact_model is not None
            else extract_model_hint(query)
        )
        sensitive = is_sensitive_query(query, request.sensitive)
        cache_enabled = self._candidate_cache is not None and self._readiness is not None
        cache_eligible = (
            cache_enabled
            and self._reranker is None
            and request.compatibility_pair is None
            and not sensitive
        )
        if not cache_eligible:
            return await self._run_live(
                context, request, query, model_hint, sensitive,
                limit=limit, snapshot=None, force_supplement=False,
            )

        snapshot: Any | None = None
        try:
            snapshot = await self._readiness.read_snapshot(context, request.category)
        except Exception:  # noqa: BLE001 - cannot prove completeness -> bypass cache
            snapshot = None
        if snapshot is None:
            live = await self._run_live(
                context, request, query, model_hint, sensitive,
                limit=limit, snapshot=None, force_supplement=True,
            )
            return replace(live, cache_status="BYPASS", coverage_complete=False)
        if not snapshot.ready:
            live = await self._run_live(
                context, request, query, model_hint, sensitive,
                limit=limit, snapshot=snapshot, force_supplement=True,
            )
            return replace(
                live,
                cache_status="BYPASS",
                coverage_complete=False,
                catalog_version=int(snapshot.catalog_version),
            )

        from app.search.candidate_cache import (
            build_candidate_cache_key,
            validate_candidate_payload,
        )

        key = build_candidate_cache_key(
            env=getattr(self._candidate_cache, "env", "development"),
            tenant_id=context.tenant_id,
            query=query,
            category=request.category,
            max_price_minor=request.max_price_minor,
            memory_min_gb=request.memory_min_gb,
            in_stock_only=request.in_stock_only,
            exact_model=model_hint,
            limit=limit,
            region=request.region,
            language=request.language,
            auth_scope=auth_scope,
            snapshot=snapshot,
            index_name=self._index_name,
            milvus_collection=self._vector_collection,
            embedding_model=self._embedding_model,
            preprocess_version=self._preprocess_version,
        )
        loaded: dict[str, Any] = {}

        async def loader() -> dict[str, Any]:
            live = await self._run_live(
                context, request, query, model_hint, sensitive,
                limit=limit, snapshot=snapshot, force_supplement=False,
            )
            payload = self._result_to_payload(live, snapshot)
            loaded["payload"] = payload
            return payload

        async def allow_write() -> bool:
            payload = loaded.get("payload")
            if not payload or not payload.get("cacheable") or not payload.get("sku_ids"):
                return False
            try:
                current = await self._readiness.read_snapshot(context, request.category)
            except Exception:  # noqa: BLE001
                return False
            return current.same_sequence(snapshot)

        payload, status = await self._candidate_cache.get_or_load(
            key,
            loader=loader,
            validate=validate_candidate_payload,
            allow_write=allow_write,
        )
        materialized = await self._materialize(
            context, request, payload, status, snapshot, auth_scope
        )
        if materialized is None:
            live = await self._run_live(
                context, request, query, model_hint, sensitive,
                limit=limit, snapshot=snapshot, force_supplement=True,
            )
            return replace(
                live,
                cache_status="BYPASS",
                coverage_complete=True,
                catalog_version=int(snapshot.catalog_version),
            )
        return materialized
