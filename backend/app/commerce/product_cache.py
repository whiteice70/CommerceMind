"""Version-keyed product static detail cache with realtime price/stock overlay.

Only static display fields are stored in Redis. Price, stock, status, version
and timestamps always come from the authoritative catalog row on every
request, so price rises and stock depletion take effect immediately even on a
cache hit. Keys include the current product version; an old backfill can only
write its old version key and can never pollute the current key.
"""
from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, Mapping
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.commerce.catalog import (
    CatalogAccessDeniedError,
    CatalogError,
    ProductNotFoundError,
    ProductRecord,
    _normalize_sku_id,
)
from app.core.config import Settings
from app.iam.tenant import TenantContext, apply_tenant_context
from app.infrastructure.cache import (
    AsyncRedisCache,
    CacheAccessDenied,
    build_cache_key,
)

CACHE_KIND = "product_static_detail"
STATIC_TTL_SECONDS = 600

_STATIC_FIELDS = frozenset(
    {
        "version",
        "sku_id",
        "title",
        "category",
        "currency",
        "memory_gb",
        "attributes",
    }
)


class ProductVersionChanged(RuntimeError):
    """The expected static snapshot version disappeared before loading."""


def build_product_static_key(
    *,
    env: str,
    tenant_id: UUID,
    sku_id: str,
    version: int,
) -> str:
    return build_cache_key(
        env=env,
        tenant_id=str(tenant_id),
        kind=CACHE_KIND,
        version=int(version),
        scope={"sku_id": sku_id},
    )


def _valid_static_payload(value: Any, *, expected_version: int, sku_id: str) -> bool:
    if not isinstance(value, Mapping):
        return False
    if set(value.keys()) != _STATIC_FIELDS:
        return False
    if value.get("version") != expected_version or value.get("sku_id") != sku_id:
        return False
    for key in ("title", "category", "currency"):
        if not isinstance(value.get(key), str):
            return False
    memory = value.get("memory_gb")
    if memory is not None and (isinstance(memory, bool) or not isinstance(memory, int)):
        return False
    if not isinstance(value.get("attributes"), dict):
        return False
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return True


class ProductDetailCache:
    """Tenant-scoped static detail cache over the shared Redis cache layer."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        cache: AsyncRedisCache,
        *,
        env: str,
        ttl_seconds: int = STATIC_TTL_SECONDS,
    ) -> None:
        if not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= STATIC_TTL_SECONDS:
            raise ValueError("static cache ttl must be in [1, 600]")
        self._factory = session_factory
        self._cache = cache
        self._env = env
        self._ttl = ttl_seconds

    @classmethod
    def from_settings(
        cls, session_factory: async_sessionmaker[AsyncSession], settings: Settings
    ) -> "ProductDetailCache":
        return cls(
            session_factory,
            AsyncRedisCache.from_settings(settings),
            env=settings.app_env,
            ttl_seconds=STATIC_TTL_SECONDS,
        )

    @property
    def cache(self) -> AsyncRedisCache:
        return self._cache

    async def _authorize(self, context: TenantContext) -> bool:
        async with self._factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                row = (
                    await session.execute(
                        text(
                            "SELECT 1 FROM iam.memberships m "
                            "JOIN iam.tenants t ON t.id = m.tenant_id AND t.status = 'active' "
                            "JOIN iam.users u ON u.id = m.user_id AND u.status = 'active' "
                            "WHERE m.tenant_id = :tenant_id AND m.user_id = :user_id"
                        ),
                        {"tenant_id": context.tenant_id, "user_id": context.user_id},
                    )
                ).first()
        return row is not None

    async def _read_authoritative(
        self, context: TenantContext, sku_id: str
    ) -> ProductRecord:
        if not isinstance(context, TenantContext) or context.tenant_id is None:
            raise CatalogAccessDeniedError("tenant context is required")
        if not isinstance(context.user_id, UUID):
            raise CatalogAccessDeniedError(
                "user context is required", code="USER_CONTEXT_REQUIRED"
            )
        async with self._factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                row = (
                    await session.execute(
                        text(
                            "SELECT p.sku_id, p.title, p.category, p.price_minor, "
                            "p.currency, p.memory_gb, p.attributes, p.status, p.version, "
                            "COALESCE(i.stock_qty, 0) AS stock_qty, "
                            "p.created_at, p.updated_at "
                            "FROM iam.memberships m "
                            "JOIN iam.tenants t ON t.id = m.tenant_id AND t.status = 'active' "
                            "JOIN iam.users u ON u.id = m.user_id AND u.status = 'active' "
                            "LEFT JOIN catalog.products p "
                            "ON p.tenant_id = m.tenant_id AND p.sku_id = :sku_id "
                            "AND NOT EXISTS (SELECT 1 FROM workers.product_tombstones tb "
                            "WHERE tb.tenant_id = p.tenant_id AND tb.sku_id = p.sku_id) "
                            "LEFT JOIN catalog.inventory i "
                            "ON i.tenant_id = p.tenant_id AND i.sku_id = p.sku_id "
                            "WHERE m.tenant_id = :tenant_id AND m.user_id = :user_id"
                        ),
                        {
                            "tenant_id": context.tenant_id,
                            "user_id": context.user_id,
                            "sku_id": sku_id,
                        },
                    )
                ).mappings().first()
        if row is None:
            raise CatalogAccessDeniedError("active membership is required for this tenant")
        if row["sku_id"] is None:
            raise ProductNotFoundError("product was not found")
        attributes = row["attributes"]
        if isinstance(attributes, str):
            attributes = json.loads(attributes)
        stock_qty = int(row["stock_qty"])
        return ProductRecord(
            tenant_id=context.tenant_id,
            sku_id=row["sku_id"],
            title=row["title"],
            category=row["category"],
            price_minor=int(row["price_minor"]),
            currency=row["currency"],
            memory_gb=row["memory_gb"],
            attributes=attributes if isinstance(attributes, dict) else {},
            status=row["status"],
            version=int(row["version"]),
            stock_qty=stock_qty,
            in_stock=row["status"] == "active" and stock_qty > 0,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def _load_static_snapshot(
        self, tenant_id: UUID, sku_id: str, *, expected_version: int
    ) -> dict[str, Any]:
        context = TenantContext(tenant_id=tenant_id, user_id=None, request_id="cache-load")
        async with self._factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                row = (
                    await session.execute(
                        text(
                            "SELECT sku_id, version, title, category, currency, "
                            "memory_gb, attributes FROM catalog.products "
                            "WHERE tenant_id = :tenant_id AND sku_id = :sku_id "
                            "AND version = :version AND NOT EXISTS ("
                            "SELECT 1 FROM workers.product_tombstones tb "
                            "WHERE tb.tenant_id = catalog.products.tenant_id "
                            "AND tb.sku_id = catalog.products.sku_id)"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "sku_id": sku_id,
                            "version": expected_version,
                        },
                    )
                ).mappings().first()
        if row is None:
            raise ProductVersionChanged("product version changed before static load")
        attributes = row["attributes"]
        if isinstance(attributes, str):
            attributes = json.loads(attributes)
        return {
            "version": int(row["version"]),
            "sku_id": row["sku_id"],
            "title": row["title"],
            "category": row["category"],
            "currency": row["currency"],
            "memory_gb": row["memory_gb"],
            "attributes": attributes if isinstance(attributes, dict) else {},
        }

    @staticmethod
    def _merge(latest: ProductRecord, static: Mapping[str, Any]) -> ProductRecord:
        return replace(
            latest,
            title=str(static["title"]),
            category=str(static["category"]),
            currency=str(static["currency"]),
            memory_gb=static.get("memory_gb"),
            attributes=dict(static["attributes"]),
        )

    async def get_product_detail(
        self, context: TenantContext, sku_id: str
    ) -> ProductRecord:
        """Read realtime price/stock from PostgreSQL and static fields via cache."""
        sku = _normalize_sku_id(sku_id)
        for _attempt in range(3):
            latest = await self._read_authoritative(context, sku)
            expected_version = latest.version
            key = build_product_static_key(
                env=self._env,
                tenant_id=context.tenant_id,
                sku_id=sku,
                version=expected_version,
            )

            async def loader(
                tenant_id: UUID = context.tenant_id,
                expected: int = expected_version,
            ) -> dict[str, Any]:
                return await self._load_static_snapshot(
                    tenant_id, sku, expected_version=expected
                )

            try:
                static = await self._cache.get_or_load(
                    key,
                    loader,
                    ttl_seconds=self._ttl,
                    authorize=lambda ctx=context: self._authorize(ctx),
                    validate=lambda payload, v=expected_version: _valid_static_payload(
                        payload, expected_version=v, sku_id=sku
                    ),
                )
            except CacheAccessDenied:
                raise CatalogAccessDeniedError(
                    "cache access denied by primary authorization"
                ) from None
            except ProductVersionChanged:
                continue
            if not _valid_static_payload(
                static, expected_version=expected_version, sku_id=sku
            ):
                continue
            # Re-read realtime fields after loading so a price/stock change or
            # deletion during the load is immediate and old snapshots cannot
            # be merged into the response.
            current = await self._read_authoritative(context, sku)
            if current.version != expected_version:
                continue
            return self._merge(current, static)
        raise CatalogError(
            "product changed repeatedly while reading",
            code="PRODUCT_VERSION_CONFLICT",
            http_status=409,
        )
