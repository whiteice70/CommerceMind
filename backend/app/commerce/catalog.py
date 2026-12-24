"""Tenant-scoped product catalog, inventory and bounded SQL queries.

Products are owned by one tenant; RLS enforces tenant isolation in PostgreSQL
and every statement also binds ``tenant_id`` and ``user_id`` explicitly.
Queries are parameterized, hard-filtered, always carry a bounded ``LIMIT``
(max 50) and a short local ``statement_timeout``.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.commerce.money import MoneyFormatError, normalize_currency
from app.iam.tenant import TenantContext, apply_tenant_context
from app.infrastructure.outbox import OutboxWriter, build_outbox_event

MAX_IMPORT_ROWS = 500
MAX_SEARCH_LIMIT = 50
MAX_PRICE_MINOR = 2_000_000_000
MAX_STOCK_QTY = 1_000_000
MAX_MEMORY_GB = 1_000_000
MAX_ATTRIBUTES_BYTES = 20_000
MAX_QUANTITY = 1_000_000
IMPORT_ROLES = frozenset({"operator", "tenant_admin"})
JOB_TARGETS = ("search_docs", "milvus_vectors")
VECTOR_RELEVANT_FIELDS = frozenset({"created", "title", "category", "attributes"})

_SKU_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CATEGORY_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")


class CatalogError(Exception):
    """Catalog failure with a stable code and HTTP status hint."""

    code = "CATALOG_ERROR"
    http_status = 400

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        http_status: int | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        super().__init__(message or self.code)


class ProductInputError(CatalogError):
    code = "PRODUCT_INPUT_INVALID"
    http_status = 422


class CatalogAccessDeniedError(CatalogError):
    code = "MEMBERSHIP_UNAVAILABLE"
    http_status = 403


class ProductImportForbiddenError(CatalogAccessDeniedError):
    code = "PRODUCT_IMPORT_FORBIDDEN"


class ProductNotFoundError(CatalogError):
    code = "PRODUCT_NOT_FOUND"
    http_status = 404


class ProductUnavailableError(CatalogError):
    code = "PRODUCT_UNAVAILABLE"
    http_status = 409


class InsufficientStockError(CatalogError):
    code = "INSUFFICIENT_STOCK"
    http_status = 409


class ImportLimitedError(CatalogError):
    code = "IMPORT_LIMITED"
    http_status = 429


@dataclass(frozen=True)
class ProductInput:
    sku_id: str
    title: str
    category: str
    price_minor: int
    currency: str
    memory_gb: int | None
    attributes: dict[str, Any]
    stock_qty: int
    status: str


@dataclass(frozen=True)
class ProductRecord:
    tenant_id: UUID
    sku_id: str
    title: str
    category: str
    price_minor: int
    currency: str
    memory_gb: int | None
    attributes: dict[str, Any]
    status: str
    version: int
    stock_qty: int
    in_stock: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class DeleteResult:
    sku_id: str
    deleted_version: int
    already_deleted: bool


@dataclass(frozen=True)
class ImportResult:
    inserted: int
    updated: int
    unchanged: int
    total_rows: int
    sku_ids: tuple[str, ...]


def _require_int(
    value: Any,
    field: str,
    *,
    minimum: int,
    maximum: int,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProductInputError(f"{field} must be an integer")
    if value < minimum or value > maximum:
        raise ProductInputError(f"{field} is out of range")
    return value


def _normalize_sku_id(value: Any) -> str:
    if not isinstance(value, str) or not _SKU_PATTERN.fullmatch(value):
        raise ProductInputError("sku_id is invalid")
    return value


def _normalize_category(value: Any) -> str:
    if not isinstance(value, str) or not _CATEGORY_PATTERN.fullmatch(value):
        raise ProductInputError("category is invalid")
    return value


def _normalize_attributes(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ProductInputError("attributes must be an object")
    try:
        serialized = json.dumps(dict(value), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise ProductInputError("attributes must be JSON serializable") from None
    if len(serialized.encode("utf-8")) > MAX_ATTRIBUTES_BYTES:
        raise ProductInputError("attributes are too large")
    decoded = json.loads(serialized)
    if not isinstance(decoded, dict):
        raise ProductInputError("attributes must be an object")
    return decoded


def build_product_input(
    *,
    sku_id: Any,
    title: Any,
    category: Any,
    price_minor: Any,
    currency: Any = "CNY",
    memory_gb: Any = None,
    attributes: Any = None,
    stock_qty: Any = 0,
    status: Any = "active",
) -> ProductInput:
    """Validate and normalize one product/import row."""
    sku = _normalize_sku_id(sku_id)
    if not isinstance(title, str):
        raise ProductInputError("title must be a string")
    title = title.strip()
    if not title or len(title) > 200 or "\x00" in title:
        raise ProductInputError("title is invalid")
    category = _normalize_category(category)
    price = _require_int(
        price_minor, "price_minor", minimum=1, maximum=MAX_PRICE_MINOR
    )
    try:
        currency = normalize_currency(currency)
    except MoneyFormatError as exc:
        raise ProductInputError(str(exc)) from None
    memory = (
        None
        if memory_gb is None
        else _require_int(memory_gb, "memory_gb", minimum=0, maximum=MAX_MEMORY_GB)
    )
    attributes_dict = _normalize_attributes(attributes)
    stock = _require_int(stock_qty, "stock_qty", minimum=0, maximum=MAX_STOCK_QTY)
    if status not in ("active", "inactive"):
        raise ProductInputError("status must be active or inactive")
    return ProductInput(
        sku_id=sku,
        title=title,
        category=category,
        price_minor=price,
        currency=currency,
        memory_gb=memory,
        attributes=attributes_dict,
        stock_qty=stock,
        status=status,
    )


_INPUT_FIELDS = frozenset(
    {
        "sku_id",
        "title",
        "category",
        "price_minor",
        "currency",
        "memory_gb",
        "attributes",
        "stock_qty",
        "status",
    }
)


def coerce_product_input(row: ProductInput | Mapping[str, Any]) -> ProductInput:
    if isinstance(row, ProductInput):
        return row
    if isinstance(row, Mapping):
        unknown = set(row.keys()) - _INPUT_FIELDS
        if unknown:
            raise ProductInputError("product input contains unexpected fields")
        return build_product_input(**dict(row))
    raise ProductInputError("product input must be a ProductInput or mapping")


def _decode_json(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _product_event_payload(
    row: ProductInput, version: int, changed_fields: Sequence[str]
) -> dict[str, Any]:
    return {
        "sku_id": row.sku_id,
        "version": version,
        "category": row.category,
        "price_minor": row.price_minor,
        "currency": row.currency,
        "memory_gb": row.memory_gb,
        "status": row.status,
        "changed_fields": list(changed_fields),
    }


def _inventory_event_payload(
    row: ProductInput, version: int, changed_fields: Sequence[str]
) -> dict[str, Any]:
    return {
        "sku_id": row.sku_id,
        "version": version,
        "stock_qty": row.stock_qty,
        "in_stock": row.status == "active" and row.stock_qty > 0,
        "changed_fields": list(changed_fields),
    }


class CatalogService:
    """Product/inventory import and tenant-scoped bounded reads."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        resource_guard: Any | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._resource_guard = resource_guard

    @staticmethod
    def _require_actor(context: TenantContext) -> tuple[UUID, UUID]:
        if not isinstance(context, TenantContext):
            raise CatalogAccessDeniedError(
                "tenant context is required", code="USER_CONTEXT_REQUIRED"
            )
        if not isinstance(context.tenant_id, UUID):
            raise CatalogAccessDeniedError(
                "tenant context is invalid", code="USER_CONTEXT_REQUIRED"
            )
        if context.user_id is None or not isinstance(context.user_id, UUID):
            raise CatalogAccessDeniedError(
                "user context is required", code="USER_CONTEXT_REQUIRED"
            )
        return context.tenant_id, context.user_id

    @asynccontextmanager
    async def _tenant_tx(self, context: TenantContext):
        async with self._session_factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                yield session

    async def _require_membership(
        self,
        session: AsyncSession,
        tenant_id: UUID,
        user_id: UUID,
        *,
        roles: frozenset[str] | None = None,
    ) -> str:
        role = (
            await session.execute(
                text(
                    "SELECT m.role FROM iam.memberships m "
                    "JOIN iam.tenants t ON t.id = m.tenant_id AND t.status = 'active' "
                    "JOIN iam.users u ON u.id = m.user_id AND u.status = 'active' "
                    "WHERE m.tenant_id = :tenant_id AND m.user_id = :user_id"
                ),
                {"tenant_id": tenant_id, "user_id": user_id},
            )
        ).scalar_one_or_none()
        if role is None:
            raise CatalogAccessDeniedError(
                "active membership is required for this tenant"
            )
        if roles is not None and role not in roles:
            raise ProductImportForbiddenError(
                "operator or tenant_admin role is required for product import"
            )
        return str(role)

    @staticmethod
    async def _enqueue_product_events(
        session: AsyncSession,
        tenant_id: UUID,
        row: ProductInput,
        *,
        version: int,
        product_changed_fields: Sequence[str] | None,
        stock_changed: bool,
        stock_changed_fields: Sequence[str] = ("stock_qty",),
    ) -> None:
        """Write outbox events in the caller's existing product transaction."""
        if product_changed_fields:
            await OutboxWriter.enqueue(
                session,
                build_outbox_event(
                    event_type="product.updated",
                    tenant_id=tenant_id,
                    entity_id=row.sku_id,
                    source_version=version,
                    payload=_product_event_payload(
                        row, version, product_changed_fields
                    ),
                ),
            )
        if stock_changed:
            await OutboxWriter.enqueue(
                session,
                build_outbox_event(
                    event_type="inventory.changed",
                    tenant_id=tenant_id,
                    entity_id=row.sku_id,
                    source_version=version,
                    payload=_inventory_event_payload(
                        row, version, stock_changed_fields
                    ),
                ),
            )

    @staticmethod
    async def _record_scope_change(
        session: AsyncSession,
        tenant_id: UUID,
        scopes: Sequence[str],
        *,
        entity_id: str,
        source_version: int,
        event_type: str,
        required_targets: Sequence[str],
    ) -> None:
        """Advance each affected catalog scope version in this transaction."""
        unique_scopes = sorted({scope for scope in scopes if scope})
        targets = list(dict.fromkeys(required_targets))
        for scope in unique_scopes:
            version = (
                await session.execute(
                    text(
                        "INSERT INTO catalog.scope_versions AS sv "
                        "(tenant_id, scope, current_version, updated_at) "
                        "VALUES (:tenant_id, :scope, 1, now()) "
                        "ON CONFLICT (tenant_id, scope) DO UPDATE SET "
                        "current_version = sv.current_version + 1, updated_at = now() "
                        "RETURNING current_version"
                    ),
                    {"tenant_id": tenant_id, "scope": scope},
                )
            ).scalar_one()
            await session.execute(
                text(
                    "INSERT INTO catalog.scope_changes "
                    "(tenant_id, scope, scope_version, entity_type, entity_id, "
                    "source_version, event_type, required_targets) "
                    "VALUES (:tenant_id, :scope, :scope_version, 'product', "
                    ":entity_id, :source_version, :event_type, :required_targets)"
                ),
                {
                    "tenant_id": tenant_id,
                    "scope": scope,
                    "scope_version": int(version),
                    "entity_id": entity_id,
                    "source_version": int(source_version),
                    "event_type": event_type,
                    "required_targets": targets,
                },
            )

    async def import_products(
        self,
        context: TenantContext,
        rows: Sequence[ProductInput | Mapping[str, Any]],
    ) -> ImportResult:
        """Insert/update tenant products atomically; identical re-import is a no-op."""
        tenant_id, user_id = self._require_actor(context)
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            raise ProductInputError("rows must be a sequence of products")
        if len(rows) > MAX_IMPORT_ROWS:
            raise ProductInputError(
                f"import batch exceeds the maximum of {MAX_IMPORT_ROWS} rows"
            )
        if self._resource_guard is not None:
            limit = self._resource_guard.import_limit(len(rows))
            if len(rows) > limit:
                note = getattr(self._resource_guard, "note_import_limited", None)
                if callable(note):
                    note()
                raise ImportLimitedError(
                    f"import batch exceeds current resource limit of {limit} rows"
                )
        normalized = [coerce_product_input(row) for row in rows]
        seen: set[str] = set()
        for row in normalized:
            if row.sku_id in seen:
                raise ProductInputError("duplicate sku_id within the import batch")
            seen.add(row.sku_id)
        if not normalized:
            return ImportResult(0, 0, 0, 0, ())

        inserted = 0
        updated = 0
        unchanged = 0
        async with self._tenant_tx(context) as session:
            await self._require_membership(
                session, tenant_id, user_id, roles=IMPORT_ROLES
            )
            for row in normalized:
                attributes_json = json.dumps(row.attributes, ensure_ascii=False)
                existing = (
                    await session.execute(
                        text(
                            "SELECT title, category, price_minor, currency, memory_gb, "
                            "attributes, status, version FROM catalog.products "
                            "WHERE tenant_id = :tenant_id AND sku_id = :sku_id "
                            "FOR UPDATE"
                        ),
                        {"tenant_id": tenant_id, "sku_id": row.sku_id},
                    )
                ).mappings().first()

                if existing is None:
                    inserted_row = (
                        await session.execute(
                            text(
                                "INSERT INTO catalog.products "
                                "(tenant_id, sku_id, title, category, price_minor, currency, "
                                "memory_gb, attributes, status, version) "
                                "VALUES (:tenant_id, :sku_id, :title, :category, "
                                ":price_minor, :currency, :memory_gb, "
                                "CAST(:attributes AS jsonb), :status, 1) "
                                "ON CONFLICT (tenant_id, sku_id) DO NOTHING "
                                "RETURNING sku_id"
                            ),
                            {
                                "tenant_id": tenant_id,
                                "sku_id": row.sku_id,
                                "title": row.title,
                                "category": row.category,
                                "price_minor": row.price_minor,
                                "currency": row.currency,
                                "memory_gb": row.memory_gb,
                                "attributes": attributes_json,
                                "status": row.status,
                            },
                        )
                    ).first()
                    if inserted_row is not None:
                        await session.execute(
                            text(
                                "INSERT INTO catalog.inventory "
                                "(tenant_id, sku_id, stock_qty) "
                                "VALUES (:tenant_id, :sku_id, :stock_qty) "
                                "ON CONFLICT (tenant_id, sku_id) DO UPDATE SET "
                                "stock_qty = EXCLUDED.stock_qty, updated_at = now()"
                            ),
                            {
                                "tenant_id": tenant_id,
                                "sku_id": row.sku_id,
                                "stock_qty": row.stock_qty,
                            },
                        )
                        await self._enqueue_product_events(
                            session,
                            tenant_id,
                            row,
                            version=1,
                            product_changed_fields=("created",),
                            stock_changed=True,
                            stock_changed_fields=("created",),
                        )
                        await self._record_scope_change(
                            session,
                            tenant_id,
                            ("all", f"category:{row.category}"),
                            entity_id=row.sku_id,
                            source_version=1,
                            event_type="product.updated",
                            required_targets=JOB_TARGETS,
                        )
                        inserted += 1
                        continue
                    existing = (
                        await session.execute(
                            text(
                                "SELECT title, category, price_minor, currency, memory_gb, "
                                "attributes, status, version FROM catalog.products "
                                "WHERE tenant_id = :tenant_id AND sku_id = :sku_id "
                                "FOR UPDATE"
                            ),
                            {"tenant_id": tenant_id, "sku_id": row.sku_id},
                        )
                    ).mappings().one()

                inventory = (
                    await session.execute(
                        text(
                            "SELECT stock_qty FROM catalog.inventory "
                            "WHERE tenant_id = :tenant_id AND sku_id = :sku_id "
                            "FOR UPDATE"
                        ),
                        {"tenant_id": tenant_id, "sku_id": row.sku_id},
                    )
                ).mappings().first()
                existing_stock = int(inventory["stock_qty"]) if inventory else 0
                existing_attributes = _decode_json(existing["attributes"])
                product_changed_fields: list[str] = []
                if existing["title"] != row.title:
                    product_changed_fields.append("title")
                if existing["category"] != row.category:
                    product_changed_fields.append("category")
                if int(existing["price_minor"]) != row.price_minor:
                    product_changed_fields.append("price_minor")
                if existing["currency"] != row.currency:
                    product_changed_fields.append("currency")
                if existing["memory_gb"] != row.memory_gb:
                    product_changed_fields.append("memory_gb")
                if existing_attributes != row.attributes:
                    product_changed_fields.append("attributes")
                if existing["status"] != row.status:
                    product_changed_fields.append("status")
                stock_changed = inventory is None or existing_stock != row.stock_qty
                if not product_changed_fields and not stock_changed:
                    unchanged += 1
                    continue
                new_version = int(existing["version"]) + 1

                await session.execute(
                    text(
                        "UPDATE catalog.products SET title = :title, "
                        "category = :category, price_minor = :price_minor, "
                        "currency = :currency, memory_gb = :memory_gb, "
                        "attributes = CAST(:attributes AS jsonb), status = :status, "
                        "version = version + 1, updated_at = now() "
                        "WHERE tenant_id = :tenant_id AND sku_id = :sku_id"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "sku_id": row.sku_id,
                        "title": row.title,
                        "category": row.category,
                        "price_minor": row.price_minor,
                        "currency": row.currency,
                        "memory_gb": row.memory_gb,
                        "attributes": attributes_json,
                        "status": row.status,
                    },
                )
                await session.execute(
                    text(
                        "INSERT INTO catalog.inventory (tenant_id, sku_id, stock_qty) "
                        "VALUES (:tenant_id, :sku_id, :stock_qty) "
                        "ON CONFLICT (tenant_id, sku_id) DO UPDATE SET "
                        "stock_qty = EXCLUDED.stock_qty, updated_at = now()"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "sku_id": row.sku_id,
                        "stock_qty": row.stock_qty,
                    },
                )
                await self._enqueue_product_events(
                    session,
                    tenant_id,
                    row,
                    version=new_version,
                    product_changed_fields=tuple(product_changed_fields) or None,
                    stock_changed=stock_changed,
                    stock_changed_fields=("stock_qty",),
                )
                vector_relevant = bool(
                    set(product_changed_fields) & VECTOR_RELEVANT_FIELDS
                )
                targets = JOB_TARGETS if vector_relevant else ("search_docs",)
                scopes = ["all", f"category:{row.category}"]
                old_category = existing["category"]
                if old_category != row.category:
                    scopes.append(f"category:{old_category}")
                await self._record_scope_change(
                    session,
                    tenant_id,
                    scopes,
                    entity_id=row.sku_id,
                    source_version=new_version,
                    event_type=(
                        "product.updated" if product_changed_fields else "inventory.changed"
                    ),
                    required_targets=targets,
                )
                updated += 1

        return ImportResult(
            inserted=inserted,
            updated=updated,
            unchanged=unchanged,
            total_rows=len(normalized),
            sku_ids=tuple(row.sku_id for row in normalized),
        )

    async def delete_product(
        self, context: TenantContext, sku_id: str
    ) -> DeleteResult:
        """Idempotently tombstone a product and emit product.deleted once."""
        tenant_id, user_id = self._require_actor(context)
        sku = _normalize_sku_id(sku_id)
        async with self._tenant_tx(context) as session:
            await self._require_membership(
                session, tenant_id, user_id, roles=IMPORT_ROLES
            )
            existing_tombstone = (
                await session.execute(
                    text(
                        "SELECT deleted_version FROM workers.product_tombstones "
                        "WHERE tenant_id = :tenant_id AND sku_id = :sku_id FOR UPDATE"
                    ),
                    {"tenant_id": tenant_id, "sku_id": sku},
                )
            ).scalar_one_or_none()
            if existing_tombstone is not None:
                return DeleteResult(
                    sku_id=sku,
                    deleted_version=int(existing_tombstone),
                    already_deleted=True,
                )
            product = (
                await session.execute(
                    text(
                        "SELECT status, version, category FROM catalog.products "
                        "WHERE tenant_id = :tenant_id AND sku_id = :sku_id FOR UPDATE"
                    ),
                    {"tenant_id": tenant_id, "sku_id": sku},
                )
            ).mappings().first()
            if product is None:
                raise ProductNotFoundError("product was not found")
            deleted_version = int(product["version"]) + 1
            await session.execute(
                text(
                    "UPDATE catalog.products SET status = 'inactive', "
                    "version = :version, updated_at = now() "
                    "WHERE tenant_id = :tenant_id AND sku_id = :sku_id"
                ),
                {"tenant_id": tenant_id, "sku_id": sku, "version": deleted_version},
            )
            await session.execute(
                text(
                    "INSERT INTO workers.product_tombstones "
                    "(tenant_id, sku_id, deleted_version) "
                    "VALUES (:tenant_id, :sku_id, :version)"
                ),
                {"tenant_id": tenant_id, "sku_id": sku, "version": deleted_version},
            )
            await OutboxWriter.enqueue(
                session,
                build_outbox_event(
                    event_type="product.deleted",
                    tenant_id=tenant_id,
                    entity_id=sku,
                    source_version=deleted_version,
                    payload={
                        "sku_id": sku,
                        "version": deleted_version,
                        "changed_fields": ["deleted"],
                    },
                ),
            )
            await self._record_scope_change(
                session,
                tenant_id,
                ("all", f"category:{product['category']}"),
                entity_id=sku,
                source_version=deleted_version,
                event_type="product.deleted",
                required_targets=JOB_TARGETS,
            )
        return DeleteResult(
            sku_id=sku, deleted_version=deleted_version, already_deleted=False
        )

    async def get_product(
        self, context: TenantContext, sku_id: str
    ) -> ProductRecord:
        tenant_id, user_id = self._require_actor(context)
        sku = _normalize_sku_id(sku_id)
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            row = (
                await session.execute(
                    text(
                        "SELECT p.tenant_id, p.sku_id, p.title, p.category, "
                        "p.price_minor, p.currency, p.memory_gb, p.attributes, "
                        "p.status, p.version, COALESCE(i.stock_qty, 0) AS stock_qty, "
                        "p.created_at, p.updated_at "
                        "FROM catalog.products p "
                        "LEFT JOIN catalog.inventory i "
                        "ON i.tenant_id = p.tenant_id AND i.sku_id = p.sku_id "
                        "WHERE p.tenant_id = :tenant_id AND p.sku_id = :sku_id "
                        "AND NOT EXISTS (SELECT 1 FROM workers.product_tombstones t "
                        "WHERE t.tenant_id = p.tenant_id AND t.sku_id = p.sku_id)"
                    ),
                    {"tenant_id": tenant_id, "sku_id": sku},
                )
            ).mappings().first()
        if row is None:
            raise ProductNotFoundError("product was not found")
        return self._product_record(row)

    async def require_purchasable_product(
        self,
        context: TenantContext,
        sku_id: str,
        *,
        quantity: int = 1,
    ) -> ProductRecord:
        qty = _require_int(quantity, "quantity", minimum=1, maximum=MAX_QUANTITY)
        product = await self.get_product(context, sku_id)
        if product.status != "active":
            raise ProductUnavailableError("product is not available for purchase")
        if product.stock_qty < qty:
            raise InsufficientStockError(
                "requested quantity exceeds available stock"
            )
        return product

    async def authorize_search(self, context: TenantContext) -> str:
        """Verify active membership before querying any external search index."""
        tenant_id, user_id = self._require_actor(context)
        async with self._tenant_tx(context) as session:
            return await self._require_membership(session, tenant_id, user_id)

    async def fetch_search_candidates(
        self, context: TenantContext, sku_ids: Sequence[str]
    ) -> dict[str, ProductRecord]:
        """Return authoritative rows for ranked SKUs, excluding hidden rows.

        Filters are applied by the search service on the returned authoritative
        records; this fetch only proves current visibility/tenant ownership.
        """
        tenant_id, user_id = self._require_actor(context)
        if not isinstance(sku_ids, Sequence) or isinstance(sku_ids, (str, bytes)):
            raise ProductInputError("sku_ids must be a sequence")
        if len(sku_ids) > MAX_SEARCH_LIMIT:
            raise ProductInputError("too many search candidates")
        normalized = [_normalize_sku_id(sku_id) for sku_id in sku_ids]
        if not normalized:
            return {}
        placeholders = [f":sku_{i}" for i in range(len(normalized))]
        params: dict[str, Any] = {"tenant_id": tenant_id}
        params.update({f"sku_{i}": sku for i, sku in enumerate(normalized)})
        statement = (
            "SELECT p.tenant_id, p.sku_id, p.title, p.category, p.price_minor, "
            "p.currency, p.memory_gb, p.attributes, p.status, p.version, "
            "COALESCE(i.stock_qty, 0) AS stock_qty, p.created_at, p.updated_at "
            "FROM catalog.products p "
            "LEFT JOIN catalog.inventory i "
            "ON i.tenant_id = p.tenant_id AND i.sku_id = p.sku_id "
            "WHERE p.tenant_id = :tenant_id AND p.status = 'active' "
            "AND p.sku_id IN (" + ", ".join(placeholders) + ") "
            "AND NOT EXISTS (SELECT 1 FROM workers.product_tombstones t "
            "WHERE t.tenant_id = p.tenant_id AND t.sku_id = p.sku_id)"
        )
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            rows = (await session.execute(text(statement), params)).mappings().all()
        return {row["sku_id"]: self._product_record(row) for row in rows}

    async def search_products(
        self,
        context: TenantContext,
        *,
        query: str | None = None,
        exact_model: str | None = None,
        category: str | None = None,
        max_price_minor: int | None = None,
        memory_min_gb: int | None = None,
        in_stock_only: bool = True,
        limit: int = 20,
    ) -> list[ProductRecord]:
        """Bounded parameterized catalog lookup (hard filters + LIMIT <= 50)."""
        tenant_id, user_id = self._require_actor(context)
        if category is not None:
            category = _normalize_category(category)
        if max_price_minor is not None:
            max_price_minor = _require_int(
                max_price_minor, "max_price_minor", minimum=0, maximum=MAX_PRICE_MINOR
            )
        if memory_min_gb is not None:
            memory_min_gb = _require_int(
                memory_min_gb, "memory_min_gb", minimum=0, maximum=MAX_MEMORY_GB
            )
        if not isinstance(in_stock_only, bool):
            raise ProductInputError("in_stock_only must be a boolean")
        limit = _require_int(limit, "limit", minimum=1, maximum=MAX_SEARCH_LIMIT)

        where = [
            "p.tenant_id = :tenant_id",
            "p.status = 'active'",
            "NOT EXISTS (SELECT 1 FROM workers.product_tombstones t "
            "WHERE t.tenant_id = p.tenant_id AND t.sku_id = p.sku_id)",
        ]
        params: dict[str, Any] = {"tenant_id": tenant_id, "limit": limit}
        if query is not None:
            if not isinstance(query, str) or not query.strip() or len(query) > 200 or "\x00" in query:
                raise ProductInputError("query is invalid")
            from app.search.model import escape_like

            pattern = "%" + escape_like(query.strip()) + "%"
            where.append(
                "(p.title ILIKE :query_pattern ESCAPE '\\' OR "
                "COALESCE(p.attributes->>'model', '') ILIKE :query_pattern ESCAPE '\\' OR "
                "p.sku_id ILIKE :query_pattern ESCAPE '\\')"
            )
            params["query_pattern"] = pattern
        if exact_model is not None:
            if not isinstance(exact_model, str) or not exact_model.strip() or len(exact_model.strip()) > 80:
                raise ProductInputError("exact_model is invalid")
            where.append(
                "(lower(COALESCE(p.attributes->>'model', '')) = lower(:exact_model) "
                "OR lower(p.sku_id) = lower(:exact_model))"
            )
            params["exact_model"] = exact_model.strip()
        if category is not None:
            where.append("p.category = :category")
            params["category"] = category
        if max_price_minor is not None:
            where.append("p.price_minor <= :max_price_minor")
            params["max_price_minor"] = max_price_minor
        if memory_min_gb is not None:
            where.append("p.memory_gb IS NOT NULL AND p.memory_gb >= :memory_min_gb")
            params["memory_min_gb"] = memory_min_gb
        if in_stock_only:
            where.append("COALESCE(i.stock_qty, 0) > 0")
        statement = (
            "SELECT p.tenant_id, p.sku_id, p.title, p.category, p.price_minor, "
            "p.currency, p.memory_gb, p.attributes, p.status, p.version, "
            "COALESCE(i.stock_qty, 0) AS stock_qty, p.created_at, p.updated_at "
            "FROM catalog.products p "
            "LEFT JOIN catalog.inventory i "
            "ON i.tenant_id = p.tenant_id AND i.sku_id = p.sku_id "
            "WHERE " + " AND ".join(where) + " "
            "ORDER BY p.price_minor ASC, p.sku_id ASC LIMIT :limit"
        )
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            await session.execute(text("SET LOCAL statement_timeout = '1000ms'"))
            rows = (
                await session.execute(text(statement), params)
            ).mappings().all()
        return [self._product_record(row) for row in rows]

    @staticmethod
    def _product_record(row: Mapping[str, Any]) -> ProductRecord:
        attributes = _decode_json(row["attributes"])
        stock_qty = int(row["stock_qty"])
        status = row["status"]
        return ProductRecord(
            tenant_id=row["tenant_id"],
            sku_id=row["sku_id"],
            title=row["title"],
            category=row["category"],
            price_minor=int(row["price_minor"]),
            currency=row["currency"],
            memory_gb=row["memory_gb"],
            attributes=attributes if isinstance(attributes, dict) else {},
            status=status,
            version=int(row["version"]),
            stock_qty=stock_qty,
            in_stock=status == "active" and stock_qty > 0,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
