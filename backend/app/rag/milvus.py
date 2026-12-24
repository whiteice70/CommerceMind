"""Milvus 1024-dim COSINE HNSW vector store with timeout degradation.

Collections use versioned entity IDs, tenant_id filters on every search and
a fixed 1024 dimension validated before any network call. Vector calls are
bounded by asyncio timeouts; failures degrade vector recall without raising
to the caller of :class:`VectorSearchService`.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any, Sequence

from app.commerce.catalog import CatalogService, ProductInputError
from app.iam.tenant import TenantContext
from app.rag.bge_m3 import EMBED_DIM
from app.rag.embedding import EmbeddingGuard, validate_vector

_SKU_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_KNOWLEDGE_DOC_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")
_ENTITY_ID_MAX = 256


class MilvusError(RuntimeError):
    code = "MILVUS_UNAVAILABLE"


class MilvusTimeoutError(MilvusError):
    code = "MILVUS_TIMEOUT"


class MilvusUnavailableError(MilvusError):
    code = "MILVUS_UNAVAILABLE"


@dataclass(frozen=True)
class VectorHit:
    entity_id: str
    score: float
    version: int
    tenant_id: str


@dataclass(frozen=True)
class VectorSearchResult:
    hits: tuple[VectorHit, ...]
    degraded: bool
    reason: str | None
    embedding_ms: float = 0.0

    @property
    def empty(self) -> bool:
        return not self.hits


def _tenant_text(tenant_id: Any) -> str:
    from uuid import UUID

    try:
        return str(UUID(str(tenant_id)))
    except (ValueError, TypeError):
        raise MilvusUnavailableError("invalid tenant id for vector search") from None


def _sku_text(sku_id: Any) -> str:
    if not isinstance(sku_id, str) or not _SKU_PATTERN.fullmatch(sku_id):
        raise MilvusUnavailableError("invalid entity id for vector store")
    return sku_id


class MilvusVectorStore:
    def __init__(
        self,
        *,
        uri: str,
        collection: str = "cm_product_vectors_v1",
        token: str = "",
        timeout_sec: float = 2.0,
        dim: int = EMBED_DIM,
        client: Any | None = None,
    ) -> None:
        if dim != EMBED_DIM:
            raise ValueError("Milvus vector dimension must be 1024")
        if timeout_sec <= 0:
            raise ValueError("Milvus timeout must be positive")
        if not collection or not collection.replace("_", "").isalnum() or collection[0].isdigit():
            raise ValueError("Milvus collection name is invalid")
        self._uri = uri
        self._collection = collection
        self._token = token
        self._timeout = timeout_sec
        self._dim = dim
        self._client = client
        self._ready = client is not None
        self._lock = asyncio.Lock()

    @classmethod
    def from_settings(cls, settings: Any) -> "MilvusVectorStore":
        return cls(
            uri=settings.milvus_uri,
            collection=settings.milvus_collection,
            token=settings.milvus_token.get_secret_value(),
            timeout_sec=settings.milvus_timeout_sec,
            dim=settings.embed_dim,
        )

    @property
    def collection(self) -> str:
        return self._collection

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from pymilvus import MilvusClient
            except ImportError as exc:
                raise MilvusUnavailableError("pymilvus is not installed") from None
            try:
                self._client = MilvusClient(uri=self._uri, token=self._token)
            except Exception as exc:  # noqa: BLE001 - classify without leaking token
                raise MilvusUnavailableError(type(exc).__name__) from None
        return self._client

    async def _call(self, fn, *args, timeout: float | None = None, **kwargs):
        effective = self._timeout if timeout is None else timeout
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn, *args, **kwargs), timeout=effective)
        except asyncio.TimeoutError:
            raise MilvusTimeoutError("Milvus operation timed out") from None
        except MilvusError:
            raise
        except Exception as exc:  # noqa: BLE001 - no secret leaks
            text = str(exc).lower()
            if "timeout" in text or "deadline" in text:
                raise MilvusTimeoutError(type(exc).__name__) from None
            raise MilvusUnavailableError(type(exc).__name__) from None

    async def ensure_collection(self) -> None:
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            def _prepare() -> None:
                from pymilvus import DataType, MilvusClient

                client = self._get_client()
                if not client.has_collection(self._collection):
                    schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
                    schema.add_field("id", DataType.VARCHAR, is_primary=True, max_length=256)
                    schema.add_field("tenant_id", DataType.VARCHAR, max_length=64)
                    schema.add_field("entity_type", DataType.VARCHAR, max_length=32)
                    schema.add_field("entity_id", DataType.VARCHAR, max_length=64)
                    schema.add_field("version", DataType.INT64)
                    schema.add_field("dense_vector", DataType.FLOAT_VECTOR, dim=self._dim)
                    schema.add_field("content", DataType.VARCHAR, max_length=4000)
                    schema.add_field("deleted", DataType.BOOL)
                    index_params = client.prepare_index_params()
                    index_params.add_index(
                        field_name="dense_vector", index_type="HNSW",
                        metric_type="COSINE", params={"M": 16, "efConstruction": 200},
                    )
                    client.create_collection(
                        collection_name=self._collection,
                        schema=schema,
                        index_params=index_params,
                        consistency_level="Strong",
                    )
                client.load_collection(self._collection)
                self._ready = True

            await self._call(_prepare, timeout=max(self._timeout, 10.0))

    async def drop_collection(self) -> None:
        """Drop the configured collection (test/maintenance cleanup only)."""
        try:
            await self._call(
                lambda: self._get_client().drop_collection(self._collection)
            )
        except MilvusError:
            pass
        self._ready = False

    async def close(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            try:
                await self._call(lambda: self._client.close())
            except MilvusError:
                pass

    async def upsert_product(
        self,
        *,
        tenant_id: str,
        sku_id: str,
        version: int,
        vector: Sequence[float],
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        tenant = _tenant_text(tenant_id)
        sku = _sku_text(sku_id)
        if isinstance(version, bool) or not isinstance(version, int) or version <= 0:
            raise MilvusUnavailableError("vector version must be positive")
        checked = validate_vector(list(vector), dim=self._dim)
        if not isinstance(content, str) or not content.strip() or len(content) > 4000:
            raise MilvusUnavailableError("vector content is invalid")
        doc_id = f"{tenant}:{sku}:v{version}"
        if len(doc_id) > _ENTITY_ID_MAX:
            raise MilvusUnavailableError("vector entity id is too long")
        await self.ensure_collection()
        row = {
            "id": doc_id,
            "tenant_id": tenant,
            "entity_type": "product",
            "entity_id": sku,
            "version": version,
            "dense_vector": list(checked),
            "content": content,
            "deleted": False,
        }
        await self._call(self._get_client().upsert, collection_name=self._collection, data=[row])
        return doc_id

    async def delete_product(self, *, tenant_id: str, sku_id: str, version: int) -> int:
        tenant = _tenant_text(tenant_id)
        sku = _sku_text(sku_id)
        await self.ensure_collection()
        filter_expr = f'tenant_id == "{tenant}" and entity_id == "{sku}"'
        result = await self._call(
            self._get_client().delete, collection_name=self._collection, filter=filter_expr
        )
        if isinstance(result, dict):
            return int(result.get("delete_count", result.get("delete_cnt", 0)))
        try:
            return int(result)
        except (TypeError, ValueError):
            return 0

    async def search(
        self,
        *,
        tenant_id: str,
        vector: Sequence[float],
        limit: int = 50,
    ) -> list[VectorHit]:
        return await self._search(
            tenant_id=tenant_id, vector=vector, limit=limit, entity_type=None
        )

    async def search_knowledge_chunks(
        self,
        *,
        tenant_id: str,
        vector: Sequence[float],
        limit: int = 50,
    ) -> list[VectorHit]:
        return await self._search(
            tenant_id=tenant_id,
            vector=vector,
            limit=limit,
            entity_type="knowledge_chunk",
        )

    async def upsert_knowledge_chunk(
        self,
        *,
        tenant_id: str,
        document_id: str,
        chunk_id: str,
        version: int,
        vector: Sequence[float],
        content: str,
    ) -> str:
        tenant = _tenant_text(tenant_id)
        if not _KNOWLEDGE_DOC_PATTERN.fullmatch(document_id):
            raise MilvusUnavailableError("knowledge document id is invalid")
        chunk = _sku_text(chunk_id)
        if isinstance(version, bool) or not isinstance(version, int) or version <= 0:
            raise MilvusUnavailableError("vector version must be positive")
        checked = validate_vector(list(vector), dim=self._dim)
        if not isinstance(content, str) or not content.strip():
            raise MilvusUnavailableError("vector content is invalid")
        doc_id = f"{tenant}:{chunk}:v{version}"
        if len(doc_id) > _ENTITY_ID_MAX:
            raise MilvusUnavailableError("vector entity id is too long")
        await self.ensure_collection()
        row = {
            "id": doc_id,
            "tenant_id": tenant,
            "entity_type": "knowledge_chunk",
            "entity_id": chunk,
            "version": version,
            "dense_vector": list(checked),
            "content": content[:4000],
            "deleted": False,
        }
        await self._call(self._get_client().upsert, collection_name=self._collection, data=[row])
        return doc_id

    async def fetch_vector(
        self, *, tenant_id: str, sku_id: str, version: int
    ) -> dict[str, Any] | None:
        tenant = _tenant_text(tenant_id)
        sku = _sku_text(sku_id)
        if isinstance(version, bool) or not isinstance(version, int) or version <= 0:
            raise MilvusUnavailableError("vector version must be positive")
        await self.ensure_collection()
        doc_id = f"{tenant}:{sku}:v{version}"
        try:
            raw = await self._call(
                self._get_client().get,
                collection_name=self._collection,
                ids=[doc_id],
                output_fields=["id", "entity_id", "version", "tenant_id", "deleted"],
            )
        except MilvusError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise MilvusUnavailableError(type(exc).__name__) from None
        if not raw:
            return None
        item = raw[0]
        if not isinstance(item, dict):
            return None
        return {
            "id": item.get("id", doc_id),
            "entity_id": item.get("entity_id", sku),
            "version": int(item.get("version", 0)),
            "tenant_id": item.get("tenant_id", tenant),
            "deleted": bool(item.get("deleted", False)),
        }

    async def list_product_vectors(
        self, *, tenant_id: str, sku_id: str
    ) -> list[dict[str, Any]]:
        tenant = _tenant_text(tenant_id)
        sku = _sku_text(sku_id)
        await self.ensure_collection()
        filter_expr = (
            f'tenant_id == "{tenant}" and entity_type == "product" '
            f'and entity_id == "{sku}"'
        )
        try:
            raw = await self._call(
                self._get_client().query,
                collection_name=self._collection,
                filter=filter_expr,
                output_fields=["id", "entity_id", "version", "tenant_id", "deleted"],
            )
        except MilvusError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise MilvusUnavailableError(type(exc).__name__) from None
        rows: list[dict[str, Any]] = []
        for item in raw or []:
            if not isinstance(item, dict):
                continue
            rows.append(
                {
                    "id": item.get("id"),
                    "entity_id": item.get("entity_id"),
                    "version": int(item.get("version", 0)),
                    "tenant_id": item.get("tenant_id"),
                    "deleted": bool(item.get("deleted", False)),
                }
            )
        return rows

    async def _search(
        self,
        *,
        tenant_id: str,
        vector: Sequence[float],
        limit: int,
        entity_type: str | None,
    ) -> list[VectorHit]:
        tenant = _tenant_text(tenant_id)
        checked = validate_vector(list(vector), dim=self._dim)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise MilvusUnavailableError("vector search limit must be in [1, 200]")
        await self.ensure_collection()
        conditions = [f'tenant_id == "{tenant}"', "deleted == false"]
        if entity_type is not None:
            if not entity_type.replace("_", "").isalnum():
                raise MilvusUnavailableError("vector entity type is invalid")
            conditions.append(f'entity_type == "{entity_type}"')
        filter_expr = " and ".join(conditions)
        raw = await self._call(
            self._get_client().search,
            collection_name=self._collection,
            data=[list(checked)],
            anns_field="dense_vector",
            search_params={"metric_type": "COSINE", "params": {"ef": 64}},
            limit=limit,
            filter=filter_expr,
            output_fields=["entity_id", "version", "tenant_id", "deleted"],
        )
        hits: list[VectorHit] = []
        try:
            for group in raw or []:
                for item in group:
                    if isinstance(item, dict):
                        entity = item.get("entity", item)
                        score = item.get("distance", item.get("score", 0.0))
                    else:
                        entity = getattr(item, "entity", {}) or {}
                        score = getattr(item, "distance", 0.0)
                    if entity.get("deleted") is True or entity.get("tenant_id") != tenant:
                        continue
                    sku = _sku_text(entity.get("entity_id"))
                    version = int(entity.get("version", 0))
                    hit = VectorHit(
                        entity_id=sku, score=float(score), version=version, tenant_id=tenant
                    )
                    if hit not in hits:
                        hits.append(hit)
        except (TypeError, ValueError, MilvusError) as exc:
            if isinstance(exc, MilvusError):
                raise
            raise MilvusUnavailableError("Milvus search result malformed") from None
        return hits


class VectorSearchService:
    def __init__(
        self,
        *,
        guard: EmbeddingGuard,
        store: MilvusVectorStore,
        catalog: CatalogService,
        default_limit: int = 50,
    ) -> None:
        if not 1 <= default_limit <= 200:
            raise ValueError("default_limit must be in [1, 200]")
        self._guard = guard
        self._store = store
        self._catalog = catalog
        self._default_limit = default_limit

    async def search_products(
        self,
        context: TenantContext,
        query: str,
        *,
        limit: int | None = None,
    ) -> VectorSearchResult:
        if not isinstance(query, str) or not query.strip() or len(query) > 500 or "\x00" in query:
            raise ProductInputError("query is invalid")
        result_limit = self._default_limit if limit is None else limit
        if isinstance(result_limit, bool) or not isinstance(result_limit, int) or not 1 <= result_limit <= 200:
            raise ProductInputError("limit must be in [1, 200]")
        await self._catalog.authorize_search(context)
        embedded = await self._guard.embed_query(query.strip())
        if embedded is None:
            return VectorSearchResult(
                hits=(), degraded=True, reason=self._guard.reason or "embedding_unavailable"
            )
        try:
            hits = await self._store.search(
                tenant_id=str(context.tenant_id),
                vector=embedded.vectors[0],
                limit=result_limit,
            )
        except MilvusTimeoutError:
            return VectorSearchResult(
                hits=(), degraded=True, reason="milvus_timeout",
                embedding_ms=embedded.elapsed_ms,
            )
        except MilvusUnavailableError:
            return VectorSearchResult(
                hits=(), degraded=True, reason="milvus_unavailable",
                embedding_ms=embedded.elapsed_ms,
            )
        return VectorSearchResult(
            hits=tuple(hits), degraded=False, reason=None,
            embedding_ms=embedded.elapsed_ms,
        )
