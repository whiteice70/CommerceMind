"""Synthetic smoke dataset (identity + product/inventory samples).

The dataset is deterministic and idempotent: repeated runs reuse existing
tenants/users by natural keys and call CatalogService.import_products, which
leaves unchanged products and versions untouched.
"""
from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.commerce.catalog import CatalogService
from app.commerce.money import yuan_to_minor
from app.iam.passwords import hash_password
from app.iam.tenant import build_tenant_context

# Synthetic local-development sample password. It is not a production secret.
DEFAULT_SMOKE_PASSWORD = "Smoke-Local-Demo-2026"

SMOKE_TENANTS: tuple[tuple[str, str], ...] = (
    ("shop-a", "甲店"),
    ("shop-b", "乙店"),
)

SMOKE_USERS: tuple[dict[str, str], ...] = (
    {
        "email": "buyer-a@example.test",
        "display_name": "甲店买家",
        "tenant_slug": "shop-a",
        "role": "consumer",
    },
    {
        "email": "buyer-a2@example.test",
        "display_name": "甲店买家二",
        "tenant_slug": "shop-a",
        "role": "consumer",
    },
    {
        "email": "operator-a@example.test",
        "display_name": "甲店运营",
        "tenant_slug": "shop-a",
        "role": "operator",
    },
    {
        "email": "buyer-b@example.test",
        "display_name": "乙店买家",
        "tenant_slug": "shop-b",
        "role": "consumer",
    },
    {
        "email": "operator-b@example.test",
        "display_name": "乙店运营",
        "tenant_slug": "shop-b",
        "role": "operator",
    },
)

# Design section 9 synthetic catalog: A(P01 5499/16GB, P02 5799/32GB,
# P03 6299/32GB), B(P01 3999/32GB). Amounts are authored in yuan strings.
SMOKE_PRODUCT_SPECS: dict[str, tuple[dict[str, Any], ...]] = {
    "shop-a": (
        {
            "sku_id": "P01",
            "title": "甲店 P01 16GB 编程本",
            "category": "laptop",
            "price_yuan": "5499",
            "memory_gb": 16,
            "attributes": {"usage": ["programming"], "screen_inch": 14},
            "stock_qty": 5,
        },
        {
            "sku_id": "P02",
            "title": "甲店 P02 32GB 编程本",
            "category": "laptop",
            "price_yuan": "5799",
            "memory_gb": 32,
            "attributes": {"usage": ["programming"], "screen_inch": 14},
            "stock_qty": 3,
        },
        {
            "sku_id": "P03",
            "title": "甲店 P03 32GB 轻薄本",
            "category": "laptop",
            "price_yuan": "6299",
            "memory_gb": 32,
            "attributes": {"usage": ["office"], "screen_inch": 13},
            "stock_qty": 2,
        },
    ),
    "shop-b": (
        {
            "sku_id": "P01",
            "title": "乙店 P01 32GB 编程本",
            "category": "laptop",
            "price_yuan": "3999",
            "memory_gb": 32,
            "attributes": {"usage": ["programming"], "screen_inch": 15},
            "stock_qty": 4,
        },
    ),
}


class SeedError(RuntimeError):
    """Seed operation failed or was refused."""


def build_smoke_products():
    from app.commerce.catalog import ProductInput, build_product_input

    result: dict[str, tuple[ProductInput, ...]] = {}
    for tenant_slug, specs in SMOKE_PRODUCT_SPECS.items():
        rows: list[ProductInput] = []
        for spec in specs:
            rows.append(
                build_product_input(
                    sku_id=spec["sku_id"],
                    title=spec["title"],
                    category=spec["category"],
                    price_minor=yuan_to_minor(spec["price_yuan"], currency="CNY"),
                    currency="CNY",
                    memory_gb=spec["memory_gb"],
                    attributes=spec["attributes"],
                    stock_qty=spec["stock_qty"],
                    status=spec.get("status", "active"),
                )
            )
        result[tenant_slug] = tuple(rows)
    return result


async def seed_smoke(
    database_url: Any,
    *,
    password: str | None = None,
) -> dict[str, Any]:
    """Seed the deterministic smoke identity and product dataset."""
    active_password = password or DEFAULT_SMOKE_PASSWORD
    engine = create_async_engine(database_url, pool_size=2, max_overflow=0)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenants_created = 0
    tenants_existing = 0
    users_created = 0
    users_existing = 0
    memberships_created = 0
    memberships_unchanged = 0
    memberships_updated = 0
    tenant_ids: dict[str, UUID] = {}
    operator_ids: dict[str, UUID] = {}
    try:
        async with session_factory() as session:
            async with session.begin():
                is_superuser = (
                    await session.execute(
                        text(
                            "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
                        )
                    )
                ).scalar_one_or_none()
                if not is_superuser:
                    raise SeedError(
                        "smoke seed requires the admin superuser database role"
                    )

                for slug, name in SMOKE_TENANTS:
                    row = (
                        await session.execute(
                            text(
                                "SELECT id, name FROM iam.tenants WHERE slug = :slug"
                            ),
                            {"slug": slug},
                        )
                    ).mappings().first()
                    if row is None:
                        tenant_id = uuid4()
                        await session.execute(
                            text(
                                "INSERT INTO iam.tenants (id, slug, name) "
                                "VALUES (:id, :slug, :name)"
                            ),
                            {"id": tenant_id, "slug": slug, "name": name},
                        )
                        tenants_created += 1
                    else:
                        tenant_id = row["id"]
                        tenants_existing += 1
                        if row["name"] != name:
                            await session.execute(
                                text(
                                    "UPDATE iam.tenants SET name = :name, "
                                    "updated_at = now() WHERE id = :id"
                                ),
                                {"id": tenant_id, "name": name},
                            )
                    tenant_ids[slug] = tenant_id

                user_ids: dict[str, UUID] = {}
                for spec in SMOKE_USERS:
                    row = (
                        await session.execute(
                            text(
                                "SELECT id FROM iam.users "
                                "WHERE lower(email) = lower(:email)"
                            ),
                            {"email": spec["email"]},
                        )
                    ).mappings().first()
                    if row is None:
                        user_id = uuid4()
                        password_hash = hash_password(active_password, rounds=4)
                        await session.execute(
                            text(
                                "INSERT INTO iam.users "
                                "(id, email, display_name, password_hash) "
                                "VALUES (:id, :email, :display_name, :password_hash)"
                            ),
                            {
                                "id": user_id,
                                "email": spec["email"],
                                "display_name": spec["display_name"],
                                "password_hash": password_hash,
                            },
                        )
                        users_created += 1
                    else:
                        user_id = row["id"]
                        users_existing += 1
                    user_ids[spec["email"]] = user_id

                for spec in SMOKE_USERS:
                    tenant_id = tenant_ids[spec["tenant_slug"]]
                    user_id = user_ids[spec["email"]]
                    existing = (
                        await session.execute(
                            text(
                                "SELECT role FROM iam.memberships "
                                "WHERE tenant_id = :tenant_id AND user_id = :user_id"
                            ),
                            {"tenant_id": tenant_id, "user_id": user_id},
                        )
                    ).scalar_one_or_none()
                    if existing is None:
                        await session.execute(
                            text(
                                "INSERT INTO iam.memberships (tenant_id, user_id, role) "
                                "VALUES (:tenant_id, :user_id, :role)"
                            ),
                            {
                                "tenant_id": tenant_id,
                                "user_id": user_id,
                                "role": spec["role"],
                            },
                        )
                        memberships_created += 1
                    elif existing != spec["role"]:
                        await session.execute(
                            text(
                                "UPDATE iam.memberships SET role = :role, "
                                "updated_at = now() WHERE tenant_id = :tenant_id "
                                "AND user_id = :user_id"
                            ),
                            {
                                "tenant_id": tenant_id,
                                "user_id": user_id,
                                "role": spec["role"],
                            },
                        )
                        memberships_updated += 1
                    else:
                        memberships_unchanged += 1
                    if spec["role"] in ("operator", "tenant_admin"):
                        operator_ids.setdefault(spec["tenant_slug"], user_id)

        products_by_tenant = build_smoke_products()
        catalog = CatalogService(session_factory)
        product_summary = {
            "inserted": 0,
            "updated": 0,
            "unchanged": 0,
            "total": 0,
        }
        for slug, rows in products_by_tenant.items():
            operator_id = operator_ids.get(slug)
            if operator_id is None:
                raise SeedError(f"smoke dataset has no operator for store {slug}")
            context = build_tenant_context(
                tenant_ids[slug], user_id=operator_id, request_id="seed-smoke"
            )
            result = await catalog.import_products(context, rows)
            product_summary["inserted"] += result.inserted
            product_summary["updated"] += result.updated
            product_summary["unchanged"] += result.unchanged
            product_summary["total"] += result.total_rows
        return {
            "dataset": "smoke",
            "tenants": {
                "created": tenants_created,
                "existing": tenants_existing,
                "total": len(SMOKE_TENANTS),
            },
            "users": {
                "created": users_created,
                "existing": users_existing,
                "total": len(SMOKE_USERS),
            },
            "memberships": {
                "created": memberships_created,
                "updated": memberships_updated,
                "unchanged": memberships_unchanged,
                "total": len(SMOKE_USERS),
            },
            "products": product_summary,
        }
    finally:
        await engine.dispose()
