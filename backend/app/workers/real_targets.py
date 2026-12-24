"""Real Elasticsearch/Milvus product index target executor for Worker jobs.

Enabled by ``INDEX_REAL_TARGETS=1``. Each target is written conditionally:
the job's authoritative version check happens in ``execute_claim`` before this
module runs, and the target is inspected first so a crash after write can be
completed as already-verified without rewriting. Versioned Milvus entity IDs
and authoritative version checks prevent stale workers or retries from
overwriting a newer result.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.commerce.catalog import ProductRecord
from app.core.config import Settings
from app.rag import MilvusVectorStore, RemoteEmbeddingClient
from app.search import ElasticProductSearch


@dataclass(frozen=True)
class RealTargetResult:
    rejection: str | None = None
    wrote: bool = False
    already_verified: bool = False


async def apply_real_product_target(
    settings: Settings,
    *,
    tenant_id: Any,
    sku_id: str,
    source_version: int,
    target: str,
    operation: str,
    product: ProductRecord | None = None,
) -> RealTargetResult:
    if target == "search_docs":
        return await _apply_search_target(
            settings,
            tenant_id=str(tenant_id),
            sku_id=sku_id,
            source_version=source_version,
            operation=operation,
            product=product,
        )
    if target == "milvus_vectors":
        return await _apply_vector_target(
            settings,
            tenant_id=str(tenant_id),
            sku_id=sku_id,
            source_version=source_version,
            operation=operation,
            product=product,
        )
    return RealTargetResult(rejection="UnknownTarget")


async def _apply_search_target(
    settings: Settings,
    *,
    tenant_id: str,
    sku_id: str,
    source_version: int,
    operation: str,
    product: ProductRecord | None,
) -> RealTargetResult:
    es = ElasticProductSearch(
        es_url=settings.es_url,
        username=settings.es_app_user,
        password=settings.es_app_password.get_secret_value(),
        index=settings.search_index,
        timeout_sec=settings.search_timeout_sec,
        max_candidates=settings.search_max_candidates,
        max_results=settings.search_max_results,
        enabled=True,
    )
    try:
        await es.ensure_index()
        existing = await es.fetch_product_document(tenant_id=tenant_id, sku_id=sku_id)
        if operation == "delete":
            if existing is None:
                return RealTargetResult(already_verified=True)
            if int(existing.get("version", 0)) > source_version:
                return RealTargetResult(rejection="ConditionalWriteRejected")
            await es.delete_product_document(tenant_id=tenant_id, sku_id=sku_id)
            if await es.fetch_product_document(tenant_id=tenant_id, sku_id=sku_id) is not None:
                raise RuntimeError("TargetVerificationFailed")
            return RealTargetResult(wrote=True)
        if product is None:
            return RealTargetResult(rejection="ProductMissing")
        if existing is not None:
            existing_version = int(existing.get("version", 0))
            if existing_version > source_version:
                return RealTargetResult(rejection="ConditionalWriteRejected")
            if existing_version == source_version:
                return RealTargetResult(already_verified=True)
        await es.index_product(product)
        verified = await es.fetch_product_document(tenant_id=tenant_id, sku_id=sku_id)
        if verified is None or int(verified.get("version", 0)) != source_version:
            raise RuntimeError("TargetVerificationFailed")
        return RealTargetResult(wrote=True)
    finally:
        await es.aclose()


async def _apply_vector_target(
    settings: Settings,
    *,
    tenant_id: str,
    sku_id: str,
    source_version: int,
    operation: str,
    product: ProductRecord | None,
) -> RealTargetResult:
    store = MilvusVectorStore(
        uri=settings.milvus_uri,
        collection=settings.milvus_collection,
        token=settings.milvus_token.get_secret_value(),
        timeout_sec=settings.milvus_timeout_sec,
        dim=settings.embed_dim,
    )
    try:
        if operation == "delete":
            rows = await store.list_product_vectors(tenant_id=tenant_id, sku_id=sku_id)
            if not rows:
                return RealTargetResult(already_verified=True)
            if any(int(row.get("version", 0)) > source_version for row in rows):
                return RealTargetResult(rejection="ConditionalWriteRejected")
            await store.delete_product(
                tenant_id=tenant_id, sku_id=sku_id, version=source_version
            )
            remaining = await store.list_product_vectors(
                tenant_id=tenant_id, sku_id=sku_id
            )
            if remaining:
                raise RuntimeError("TargetVerificationFailed")
            return RealTargetResult(wrote=True)
        if product is None:
            return RealTargetResult(rejection="ProductMissing")
        existing = await store.fetch_vector(
            tenant_id=tenant_id, sku_id=sku_id, version=source_version
        )
        if existing is not None and not existing.get("deleted") and int(
            existing.get("version", 0)
        ) == source_version:
            return RealTargetResult(already_verified=True)
        rows = await store.list_product_vectors(tenant_id=tenant_id, sku_id=sku_id)
        if any(
            int(row.get("version", 0)) > source_version and not row.get("deleted")
            for row in rows
        ):
            return RealTargetResult(rejection="ConditionalWriteRejected")
        model = product.attributes.get("model")
        embed_text = f"{product.title} {model if isinstance(model, str) else ''}".strip()
        embed_client = RemoteEmbeddingClient(
            settings.embed_service_url,
            model=settings.embed_model,
            dim=settings.embed_dim,
            timeout_sec=settings.embed_timeout_sec,
            batch_size=max(1, min(settings.embed_batch, 8)),
            max_length=settings.embed_max_length,
        )
        try:
            embedded = await embed_client.embed([embed_text], batch_size=1)
            vector = embedded.vectors[0]
        finally:
            await embed_client.aclose()
        await store.upsert_product(
            tenant_id=tenant_id,
            sku_id=sku_id,
            version=source_version,
            vector=vector,
            content=product.title,
        )
        verified = await store.fetch_vector(
            tenant_id=tenant_id, sku_id=sku_id, version=source_version
        )
        if (
            verified is None
            or verified.get("deleted")
            or int(verified.get("version", 0)) != source_version
        ):
            raise RuntimeError("TargetVerificationFailed")
        return RealTargetResult(wrote=True)
    finally:
        await store.close()
