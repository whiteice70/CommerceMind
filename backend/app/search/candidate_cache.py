"""Shared search-candidate cache keyed by request, versions and authorization.

The cache only stores complete result lists (SKU order and retrieval metadata);
hits always re-verify membership and re-read live price/stock from PostgreSQL.
Keys include catalog scope version, contiguous target versions, index/collection
generation, embedding model/preprocess version, filters and authorization
scope. Writes are abandoned when the initial version snapshot changed while the
request was loading.
"""
from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Mapping, Sequence

from app.iam.tenant import TenantContext
from app.infrastructure.cache import AsyncRedisCache, CacheStats, build_cache_key
from app.rag.vector_cache import normalize_query_text
from app.search.readiness import ScopeSnapshot

CANDIDATE_CACHE_FORMAT_VERSION = "v1"
CANDIDATE_CACHE_KIND = "search_candidates"
CANDIDATE_TTL_SECONDS = 180
_SKU_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REQUIRED_PAYLOAD_FIELDS = frozenset(
    {
        "sku_ids",
        "source",
        "routes",
        "degraded",
        "exhaustive",
        "rejected_candidates",
        "supplemented",
        "limit",
        "verified_candidates",
        "model_hint",
        "vector_cache_status",
        "cacheable",
        "catalog_version",
        "scope",
    }
)


def candidate_cache_scope(
    *,
    query: str,
    category: str | None,
    max_price_minor: int | None,
    memory_min_gb: int | None,
    in_stock_only: bool,
    exact_model: str | None,
    limit: int,
    region: str | None,
    language: str,
    auth_scope: str,
    snapshot: ScopeSnapshot,
    index_name: str,
    milvus_collection: str,
    embedding_model: str,
    preprocess_version: str,
) -> dict[str, Any]:
    return {
        "query": normalize_query_text(query),
        "filters": {
            "category": category,
            "max_price_minor": max_price_minor,
            "memory_min_gb": memory_min_gb,
            "in_stock_only": bool(in_stock_only),
            "exact_model": exact_model,
        },
        "sort": "relevance",
        "limit": int(limit),
        "region": region,
        "language": language,
        "authorization_scope": auth_scope,
        "catalog_scope": snapshot.scope,
        "catalog_version": snapshot.catalog_version,
        "target_versions": {
            "search_docs": snapshot.target_version("search_docs"),
            "milvus_vectors": snapshot.target_version("milvus_vectors"),
        },
        "index_name": index_name,
        "milvus_collection": milvus_collection,
        "embedding_model": embedding_model,
        "preprocess_version": preprocess_version,
    }


def build_candidate_cache_key(
    *,
    env: str,
    tenant_id: Any,
    query: str,
    category: str | None,
    max_price_minor: int | None,
    memory_min_gb: int | None,
    in_stock_only: bool,
    exact_model: str | None,
    limit: int,
    region: str | None,
    language: str,
    auth_scope: str,
    snapshot: ScopeSnapshot,
    index_name: str,
    milvus_collection: str,
    embedding_model: str,
    preprocess_version: str,
) -> str:
    scope = candidate_cache_scope(
        query=query,
        category=category,
        max_price_minor=max_price_minor,
        memory_min_gb=memory_min_gb,
        in_stock_only=in_stock_only,
        exact_model=exact_model,
        limit=limit,
        region=region,
        language=language,
        auth_scope=auth_scope,
        snapshot=snapshot,
        index_name=index_name,
        milvus_collection=milvus_collection,
        embedding_model=embedding_model,
        preprocess_version=preprocess_version,
    )
    return build_cache_key(
        env=env,
        tenant_id=str(tenant_id),
        kind=CANDIDATE_CACHE_KIND,
        version=CANDIDATE_CACHE_FORMAT_VERSION,
        scope=scope,
    )


def validate_candidate_payload(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    if set(value.keys()) != _REQUIRED_PAYLOAD_FIELDS:
        return False
    sku_ids = value.get("sku_ids")
    if not isinstance(sku_ids, list) or len(sku_ids) > 50:
        return False
    if len(set(sku_ids)) != len(sku_ids):
        return False
    if any(
        not isinstance(sku, str) or not _SKU_PATTERN.fullmatch(sku)
        for sku in sku_ids
    ):
        return False
    for key in ("source", "vector_cache_status", "scope"):
        if not isinstance(value.get(key), str) or not value.get(key):
            return False
    for key in ("degraded", "exhaustive", "cacheable"):
        if not isinstance(value.get(key), bool):
            return False
    for key in (
        "rejected_candidates",
        "supplemented",
        "limit",
        "verified_candidates",
        "catalog_version",
    ):
        item = value.get(key)
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            return False
    if value["limit"] > 50 or len(sku_ids) > value["limit"]:
        return False
    model_hint = value.get("model_hint")
    if model_hint is not None and not isinstance(model_hint, str):
        return False
    routes = value.get("routes")
    if not isinstance(routes, list) or len(routes) > 4:
        return False
    for route in routes:
        if not isinstance(route, Mapping):
            return False
        if set(route.keys()) != {"name", "available", "count", "reason"}:
            return False
        if not isinstance(route.get("name"), str):
            return False
        if not isinstance(route.get("available"), bool):
            return False
        count = route.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return False
        reason = route.get("reason")
        if reason is not None and not isinstance(reason, str):
            return False
    return True


class SearchCandidateCache:
    def __init__(
        self,
        cache: AsyncRedisCache,
        *,
        env: str,
        ttl_seconds: int = CANDIDATE_TTL_SECONDS,
    ) -> None:
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= CANDIDATE_TTL_SECONDS:
            raise ValueError(f"candidate cache ttl must be in [1, {CANDIDATE_TTL_SECONDS}]")
        if not isinstance(env, str) or not env:
            raise ValueError("env is required")
        self._cache = cache
        self._env = env
        self._ttl = ttl_seconds

    @property
    def env(self) -> str:
        return self._env

    @property
    def ttl_seconds(self) -> int:
        return self._ttl

    @property
    def cache(self) -> AsyncRedisCache:
        return self._cache

    @property
    def stats(self) -> CacheStats:
        return self._cache.stats

    async def get_or_load(
        self,
        key: str,
        *,
        loader: Callable[[], Awaitable[Any]],
        validate: Callable[[Any], bool],
        allow_write: Callable[[], Awaitable[bool]] | None = None,
    ) -> tuple[Any, str]:
        before = self._cache.stats.snapshot()
        value = await self._cache.get_or_load(
            key,
            loader,
            ttl_seconds=self._ttl,
            validate=validate,
            allow_write=allow_write,
        )
        after = self._cache.stats.snapshot()
        if after["hit"] > before["hit"]:
            status = "HIT"
        elif after["coalesced"] > before["coalesced"]:
            status = "COALESCED"
        elif after["bypass"] > before["bypass"]:
            status = "BYPASS"
        elif after["error"] > before["error"]:
            status = "ERROR"
        else:
            status = "MISS"
        return value, status

    async def aclose(self) -> None:
        await self._cache.aclose()
