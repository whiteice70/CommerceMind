"""Elasticsearch exact-model/keyword recall with authoritative SQL backfill.

Elasticsearch is a bounded candidate source only. Authorization and every
hard condition are re-verified on current PostgreSQL rows; if ES is
unavailable or its index is stale enough to miss candidates, bounded
parameterized SQL supplies results and the outcome is marked degraded or
supplemented so an empty result is never confused with a backend failure.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from urllib.parse import quote

import httpx

from app.commerce.catalog import (
    CatalogService,
    ProductInputError,
    ProductRecord,
)
from app.core.config import Settings
from app.iam.tenant import TenantContext
from app.search.model import extract_model_hint, normalize_model

_INDEX_PATTERN = re.compile(r"^cm-[a-z0-9][a-z0-9-]{0,100}$")
MAX_QUERY_LENGTH = 200


class SearchBackendError(RuntimeError):
    """Elasticsearch was unreachable or returned an unusable response."""


@dataclass(frozen=True)
class SearchOutcome:
    items: tuple[ProductRecord, ...]
    source: str
    degraded: bool
    reason: str | None
    model_hint: str | None
    es_candidates: int = 0
    rejected_candidates: int = 0
    supplemented: int = 0

    @property
    def empty(self) -> bool:
        return not self.items


def build_index_mapping() -> dict[str, Any]:
    return {
        "settings": {
            "number_of_shards": 1,
            "number_of_replicas": 0,
        },
        "mappings": {
            "dynamic": "strict",
            "properties": {
                "tenant_id": {"type": "keyword"},
                "sku_id": {"type": "keyword"},
                "model": {"type": "keyword"},
                "title": {"type": "text"},
                "model_text": {"type": "text"},
                "category": {"type": "keyword"},
                "currency": {"type": "keyword"},
                "price_minor": {"type": "long"},
                "memory_gb": {"type": "integer"},
                "in_stock": {"type": "boolean"},
                "status": {"type": "keyword"},
                "version": {"type": "integer"},
            },
        },
    }


def build_search_query(
    *,
    tenant_id: str,
    query: str,
    model_hint: str | None,
    category: str | None,
    max_price_minor: int | None,
    memory_min_gb: int | None,
    in_stock_only: bool,
    size: int,
) -> dict[str, Any]:
    filters: list[dict[str, Any]] = [
        {"term": {"tenant_id": tenant_id}},
        {"term": {"status": "active"}},
    ]
    if category is not None:
        filters.append({"term": {"category": category}})
    if max_price_minor is not None:
        filters.append({"range": {"price_minor": {"lte": max_price_minor}}})
    if memory_min_gb is not None:
        filters.append({"range": {"memory_gb": {"gte": memory_min_gb}}})
    if in_stock_only:
        filters.append({"term": {"in_stock": True}})
    should: list[dict[str, Any]] = [
        {
            "multi_match": {
                "query": query,
                "fields": ["title^3", "model_text^2"],
                "type": "best_fields",
            }
        }
    ]
    if model_hint:
        # Exact model phrase is not rewritten or tokenized beyond lowercase.
        should.append({"term": {"model": {"value": model_hint, "boost": 50.0}}})
    return {
        "size": size,
        "query": {
            "bool": {
                "filter": filters,
                "must": [
                    {
                        "bool": {
                            "should": should,
                            "minimum_should_match": 1,
                        }
                    }
                ],
            }
        },
        "sort": ["_score", {"sku_id": "asc"}],
        "_source": ["sku_id"],
    }


def build_knowledge_index_mapping() -> dict[str, Any]:
    return {
        "settings": {"number_of_shards": 1, "number_of_replicas": 0},
        "mappings": {
            "dynamic": "strict",
            "properties": {
                "tenant_id": {"type": "keyword"},
                "chunk_id": {"type": "keyword"},
                "document_id": {"type": "keyword"},
                "version": {"type": "integer"},
                "chunk_index": {"type": "integer"},
                "page": {"type": "integer"},
                "heading": {"type": "text"},
                "title": {"type": "text"},
                "content": {"type": "text"},
                "visibility": {"type": "keyword"},
                "scope_categories": {"type": "keyword"},
                "scope_skus": {"type": "keyword"},
                "scope_regions": {"type": "keyword"},
                "scope_channels": {"type": "keyword"},
                "effective_from": {"type": "date"},
                "effective_until": {"type": "date"},
            },
        },
    }


def build_knowledge_search_query(
    *,
    tenant_id: str,
    query: str,
    allowed_visibilities: list[str],
    size: int,
) -> dict[str, Any]:
    filters: list[dict[str, Any]] = [{"term": {"tenant_id": tenant_id}}]
    if allowed_visibilities:
        filters.append({"terms": {"visibility": list(allowed_visibilities)}})
    return {
        "size": size,
        "query": {
            "bool": {
                "filter": filters,
                "must": [
                    {
                        "multi_match": {
                            "query": query,
                            "fields": ["content^2", "title", "heading"],
                            "type": "best_fields",
                        }
                    }
                ],
            }
        },
        "sort": ["_score", {"chunk_id": "asc"}],
        "_source": ["chunk_id"],
    }


class ElasticKnowledgeSearch:
    """Knowledge chunk BM25 recall over a separate strict cm-* index."""

    def __init__(
        self,
        *,
        es_url: str,
        username: str,
        password: str,
        index: str = "cm-knowledge-v1",
        timeout_sec: float = 1.5,
        enabled: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not _INDEX_PATTERN.fullmatch(index):
            raise ValueError("knowledge index must match cm-* lowercase name")
        if username == "elastic":
            raise ValueError("search runtime must use restricted app user")
        if not es_url.startswith(("http://", "https://")):
            raise ValueError("ES_URL must be http(s)")
        self._index = index
        self._timeout = timeout_sec
        self._enabled = enabled
        self._client = httpx.AsyncClient(
            base_url=es_url.rstrip("/"),
            auth=httpx.BasicAuth(username, password),
            timeout=httpx.Timeout(timeout_sec),
            trust_env=False,
            transport=transport,
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> "ElasticKnowledgeSearch":
        return cls(
            es_url=settings.es_url,
            username=settings.es_app_user,
            password=settings.es_app_password.get_secret_value(),
            index=settings.knowledge_search_index,
            timeout_sec=settings.search_timeout_sec,
            enabled=settings.search_enabled,
        )

    @property
    def index(self) -> str:
        return self._index

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._client.request(method, path, **kwargs)
        except (httpx.HTTPError, asyncio.TimeoutError) as exc:
            raise SearchBackendError(type(exc).__name__) from exc
        return response

    async def ensure_index(self) -> bool:
        response = await self._request("HEAD", f"/{self._index}")
        if response.status_code == 200:
            return False
        if response.status_code != 404:
            raise SearchBackendError(f"HEAD status {response.status_code}")
        created = await self._request(
            "PUT", f"/{self._index}", json=build_knowledge_index_mapping()
        )
        if created.status_code in (200, 201):
            return True
        if created.status_code == 400 and "resource_already_exists_exception" in created.text:
            return False
        raise SearchBackendError(f"create status {created.status_code}")

    async def delete_index(self) -> None:
        response = await self._request("DELETE", f"/{self._index}")
        if response.status_code not in (200, 404):
            raise SearchBackendError(f"delete status {response.status_code}")

    async def index_chunk(
        self,
        *,
        tenant_id: str,
        chunk_id: str,
        document_id: str,
        version: int,
        chunk_index: int,
        page: int,
        heading: str | None,
        title: str,
        content: str,
        visibility: str,
        scope_categories: Sequence[str],
        scope_skus: Sequence[str],
        scope_regions: Sequence[str],
        scope_channels: Sequence[str],
        effective_from: str,
        effective_until: str | None,
    ) -> None:
        document = {
            "tenant_id": tenant_id,
            "chunk_id": chunk_id,
            "document_id": document_id,
            "version": int(version),
            "chunk_index": int(chunk_index),
            "page": int(page),
            "heading": heading or "",
            "title": title,
            "content": content,
            "visibility": visibility,
            "scope_categories": list(scope_categories),
            "scope_skus": list(scope_skus),
            "scope_regions": list(scope_regions),
            "scope_channels": list(scope_channels),
            "effective_from": effective_from,
            "effective_until": effective_until,
        }
        doc_id = quote(f"{tenant_id}:{chunk_id}", safe="")
        response = await self._request(
            "PUT",
            f"/{self._index}/_doc/{doc_id}",
            params={"refresh": "wait_for"},
            json=document,
        )
        if response.status_code not in (200, 201):
            raise SearchBackendError(f"index status {response.status_code}")

    async def search_chunk_ids(
        self,
        *,
        tenant_id: str,
        query: str,
        allowed_visibilities: Sequence[str],
        size: int = 50,
    ) -> list[str]:
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= 50:
            raise SearchBackendError("knowledge search size is invalid")
        body = build_knowledge_search_query(
            tenant_id=tenant_id,
            query=query,
            allowed_visibilities=list(allowed_visibilities),
            size=size,
        )
        response = await self._request(
            "POST", f"/{self._index}/_search", json=body,
            params={"track_total_hits": "false"},
        )
        if response.status_code != 200:
            raise SearchBackendError(f"search status {response.status_code}")
        try:
            payload = response.json()
            hits = payload["hits"]["hits"]
            chunk_ids: list[str] = []
            for hit in hits:
                chunk_id = hit["_source"]["chunk_id"]
                if not isinstance(chunk_id, str):
                    raise ValueError("bad chunk id")
                if chunk_id not in chunk_ids:
                    chunk_ids.append(chunk_id)
            return chunk_ids
        except (KeyError, TypeError, ValueError) as exc:
            raise SearchBackendError("malformed knowledge search response") from exc


class ElasticProductSearch:
    def __init__(
        self,
        *,
        es_url: str,
        username: str,
        password: str,
        index: str = "cm-products-v1",
        timeout_sec: float = 1.5,
        max_candidates: int = 30,
        max_results: int = 5,
        enabled: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not _INDEX_PATTERN.fullmatch(index):
            raise ValueError("search index must match cm-* lowercase name")
        if username == "elastic":
            raise ValueError("search runtime must use restricted app user")
        if not es_url.startswith(("http://", "https://")):
            raise ValueError("ES_URL must be http(s)")
        self._index = index
        self._timeout = timeout_sec
        self._max_candidates = max_candidates
        self._max_results = max_results
        self._enabled = enabled
        self._client = httpx.AsyncClient(
            base_url=es_url.rstrip("/"),
            auth=httpx.BasicAuth(username, password),
            timeout=httpx.Timeout(timeout_sec),
            trust_env=False,
            transport=transport,
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> "ElasticProductSearch":
        return cls(
            es_url=settings.es_url,
            username=settings.es_app_user,
            password=settings.es_app_password.get_secret_value(),
            index=settings.search_index,
            timeout_sec=settings.search_timeout_sec,
            max_candidates=settings.search_max_candidates,
            max_results=settings.search_max_results,
            enabled=settings.search_enabled,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def index(self) -> str:
        return self._index

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._client.request(method, path, **kwargs)
        except (httpx.HTTPError, asyncio.TimeoutError) as exc:
            raise SearchBackendError(type(exc).__name__) from exc
        return response

    async def ensure_index(self) -> bool:
        """Create the index mapping if absent; returns True when created."""
        response = await self._request("HEAD", f"/{self._index}")
        if response.status_code == 200:
            return False
        if response.status_code != 404:
            raise SearchBackendError(f"HEAD status {response.status_code}")
        created = await self._request(
            "PUT", f"/{self._index}", json=build_index_mapping()
        )
        if created.status_code in (200, 201):
            return True
        if created.status_code == 400 and "resource_already_exists_exception" in created.text:
            return False
        raise SearchBackendError(f"create status {created.status_code}")

    async def delete_index(self) -> None:
        response = await self._request("DELETE", f"/{self._index}")
        if response.status_code not in (200, 404):
            raise SearchBackendError(f"delete status {response.status_code}")

    async def index_product(self, product: ProductRecord) -> None:
        model_raw = product.attributes.get("model")
        model = normalize_model(model_raw) if isinstance(model_raw, str) and model_raw.strip() else ""
        document = {
            "tenant_id": str(product.tenant_id),
            "sku_id": product.sku_id,
            "model": model,
            "title": product.title,
            "model_text": model.replace(" ", " "),
            "category": product.category,
            "currency": product.currency,
            "price_minor": product.price_minor,
            "memory_gb": product.memory_gb,
            "in_stock": product.in_stock,
            "status": product.status,
            "version": product.version,
        }
        doc_id = quote(f"{product.tenant_id}:{product.sku_id}", safe="")
        response = await self._request(
            "PUT",
            f"/{self._index}/_doc/{doc_id}",
            params={"refresh": "wait_for"},
            json=document,
        )
        if response.status_code not in (200, 201):
            raise SearchBackendError(f"index status {response.status_code}")

    async def fetch_product_document(
        self, *, tenant_id: str, sku_id: str
    ) -> dict[str, Any] | None:
        doc_id = quote(f"{tenant_id}:{sku_id}", safe="")
        response = await self._request("GET", f"/{self._index}/_doc/{doc_id}")
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise SearchBackendError(f"get status {response.status_code}")
        try:
            payload = response.json()
            source = payload.get("_source")
            return source if isinstance(source, dict) else None
        except (TypeError, ValueError) as exc:
            raise SearchBackendError("malformed product document") from exc

    async def delete_product_document(
        self, *, tenant_id: str, sku_id: str
    ) -> None:
        doc_id = quote(f"{tenant_id}:{sku_id}", safe="")
        response = await self._request(
            "DELETE",
            f"/{self._index}/_doc/{doc_id}",
            params={"refresh": "wait_for"},
        )
        if response.status_code not in (200, 404):
            raise SearchBackendError(f"delete status {response.status_code}")

    async def search_skus(
        self,
        *,
        tenant_id: str,
        query: str,
        model_hint: str | None,
        category: str | None,
        max_price_minor: int | None,
        memory_min_gb: int | None,
        in_stock_only: bool,
        size: int,
    ) -> list[str]:
        body = build_search_query(
            tenant_id=tenant_id,
            query=query,
            model_hint=model_hint,
            category=category,
            max_price_minor=max_price_minor,
            memory_min_gb=memory_min_gb,
            in_stock_only=in_stock_only,
            size=size,
        )
        response = await self._request(
            "POST", f"/{self._index}/_search", json=body, params={"track_total_hits": "false"}
        )
        if response.status_code != 200:
            raise SearchBackendError(f"search status {response.status_code}")
        try:
            payload = response.json()
            hits = payload["hits"]["hits"]
            skus: list[str] = []
            for hit in hits:
                sku = hit["_source"]["sku_id"]
                if not isinstance(sku, str):
                    raise ValueError("bad sku")
                if sku not in skus:
                    skus.append(sku)
            return skus
        except (KeyError, TypeError, ValueError) as exc:
            raise SearchBackendError("malformed search response") from exc

    @staticmethod
    def _matches_hard_filters(
        product: ProductRecord,
        *,
        category: str | None,
        max_price_minor: int | None,
        memory_min_gb: int | None,
        in_stock_only: bool,
    ) -> bool:
        if product.status != "active":
            return False
        if category is not None and product.category != category:
            return False
        if max_price_minor is not None and product.price_minor > max_price_minor:
            return False
        if memory_min_gb is not None:
            if product.memory_gb is None or product.memory_gb < memory_min_gb:
                return False
        if in_stock_only and not product.in_stock:
            return False
        return True

    async def search_products(
        self,
        catalog: CatalogService,
        context: TenantContext,
        *,
        query: str,
        exact_model: str | None = None,
        category: str | None = None,
        max_price_minor: int | None = None,
        memory_min_gb: int | None = None,
        in_stock_only: bool = True,
        limit: int | None = None,
    ) -> SearchOutcome:
        if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_LENGTH or "\x00" in query:
            raise ProductInputError("query is invalid")
        result_limit = self._max_results if limit is None else limit
        if isinstance(result_limit, bool) or not isinstance(result_limit, int) or not 1 <= result_limit <= 50:
            raise ProductInputError("limit must be in [1, 50]")
        # Authorization is checked on the primary source before ES is touched.
        await catalog.authorize_search(context)
        query = query.strip()
        model_hint = (
            normalize_model(exact_model)
            if exact_model is not None
            else extract_model_hint(query)
        )

        async def sql_search() -> list[ProductRecord]:
            return await catalog.search_products(
                context,
                query=None if model_hint else query,
                exact_model=model_hint,
                category=category,
                max_price_minor=max_price_minor,
                memory_min_gb=memory_min_gb,
                in_stock_only=in_stock_only,
                limit=result_limit,
            )

        es_ok = False
        candidate_skus: list[str] = []
        if self._enabled:
            candidate_size = min(
                50, max(self._max_candidates, result_limit * 3)
            )
            try:
                # Ensure mapping once lazily; a missing index falls back to SQL.
                await self.ensure_index()
                candidate_skus = await self.search_skus(
                    tenant_id=str(context.tenant_id),
                    query=query,
                    model_hint=model_hint,
                    category=category,
                    max_price_minor=max_price_minor,
                    memory_min_gb=memory_min_gb,
                    in_stock_only=in_stock_only,
                    size=candidate_size,
                )
                es_ok = True
            except SearchBackendError:
                es_ok = False

        if not es_ok:
            items = await sql_search()
            return SearchOutcome(
                items=tuple(items),
                source="sql_fallback",
                degraded=True,
                reason="no_match" if not items else None,
                model_hint=model_hint,
            )

        authoritative = await catalog.fetch_search_candidates(context, candidate_skus)
        validated: list[ProductRecord] = []
        rejected = 0
        for sku in candidate_skus:
            record = authoritative.get(sku)
            if record is None or not self._matches_hard_filters(
                record,
                category=category,
                max_price_minor=max_price_minor,
                memory_min_gb=memory_min_gb,
                in_stock_only=in_stock_only,
            ):
                rejected += 1
                continue
            validated.append(record)
            if len(validated) >= result_limit:
                break

        # Bounded SQL backfill catches stale-index misses (e.g. price drops)
        # and also proves a legitimate empty result on the primary source.
        supplemented = 0
        if len(validated) < result_limit:
            seen = {item.sku_id for item in validated}
            for row in await sql_search():
                if row.sku_id in seen:
                    continue
                validated.append(row)
                seen.add(row.sku_id)
                supplemented += 1
                if len(validated) >= result_limit:
                    break

        items = validated[:result_limit]
        return SearchOutcome(
            items=tuple(items),
            source="es+sql_supplement" if supplemented else "es",
            degraded=False,
            reason="no_match" if not items else None,
            model_hint=model_hint,
            es_candidates=len(candidate_skus),
            rejected_candidates=rejected,
            supplemented=supplemented,
        )
