from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.commerce import (
    CatalogService,
    InsufficientStockError,
    ProductImportForbiddenError,
    ProductInputError,
    ProductNotFoundError,
    ProductUnavailableError,
    build_product_input,
)
from app.commerce.seed import DEFAULT_SMOKE_PASSWORD, build_smoke_products
from app.iam import hash_password, verify_password
from app.iam.tenant import TenantContext, apply_tenant_context, build_tenant_context

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
ADMIN = "cm_admin"
APP_USER = "cm_app"
MIGRATOR = "cm_migrator"


def _run(coro):
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(coro)


def _ident(name: str) -> str:
    if not name.replace("_", "").isalnum():
        raise ValueError("unsafe SQL identifier in test fixture")
    if name[0].isdigit():
        raise ValueError("unsafe SQL identifier in test fixture")
    return f'"{name}"'


async def _admin_connect(env: dict[str, str], database: str) -> asyncpg.Connection:
    return await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=ADMIN,
        password=env["PG_ADMIN_PASSWORD"],
        database=database,
        timeout=5,
    )


async def _drop_database(env: dict[str, str], db_name: str) -> None:
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {_ident(db_name)} WITH (FORCE)")
    finally:
        await admin.close()


def _run_alembic(env: dict[str, str], db_name: str) -> None:
    process_env = os.environ.copy()
    for key in ("DATABASE_URL", "ALEMBIC_DATABASE_URL"):
        process_env.pop(key, None)
    process_env.update(
        {
            "PG_HOST": HOST,
            "PG_PORT": str(PORT),
            "POSTGRES_DB": db_name,
            "PG_MIGRATOR_USER": MIGRATOR,
            "PG_MIGRATOR_PASSWORD": env["PG_MIGRATOR_PASSWORD"],
        }
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ROOT / "backend" / "alembic.ini"),
            "upgrade",
            "head",
        ],
        cwd=ROOT,
        env=process_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, (completed.stdout + completed.stderr)[-1400:]


async def _prepare_empty_database(env: dict[str, str], db_name: str) -> None:
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f"CREATE DATABASE {_ident(db_name)} OWNER {_ident(MIGRATOR)}")
        await admin.execute(
            f"GRANT CONNECT, TEMPORARY ON DATABASE {_ident(db_name)} TO {_ident(APP_USER)}"
        )
    finally:
        await admin.close()
    migrator = await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=MIGRATOR,
        password=env["PG_MIGRATOR_PASSWORD"],
        database=db_name,
        timeout=5,
    )
    try:
        await migrator.execute(f"CREATE SCHEMA commerce AUTHORIZATION {MIGRATOR}")
        await migrator.execute(f"GRANT USAGE ON SCHEMA commerce TO {APP_USER}")
    finally:
        await migrator.close()
    _run_alembic(env, db_name)


async def _prepare_catalog_database(env: dict[str, str], db_name: str) -> dict:
    await _prepare_empty_database(env, db_name)
    admin = await _admin_connect(env, db_name)
    try:
        async with admin.transaction():
            tenant_a = str(
                await admin.fetchval(
                    "INSERT INTO iam.tenants (slug, name) VALUES ('shop-a', '甲店') RETURNING id"
                )
            )
            tenant_b = str(
                await admin.fetchval(
                    "INSERT INTO iam.tenants (slug, name) VALUES ('shop-b', '乙店') RETURNING id"
                )
            )
            users: dict[str, str] = {}
            for email, name in (
                ("alice@example.test", "Alice"),
                ("erin@example.test", "Erin"),
                ("bob@example.test", "Bob"),
                ("operator-a@example.test", "Operator A"),
                ("operator-b@example.test", "Operator B"),
            ):
                users[email] = str(
                    await admin.fetchval(
                        "INSERT INTO iam.users (email, display_name, password_hash) "
                        "VALUES ($1, $2, $3) RETURNING id",
                        email,
                        name,
                        hash_password("catalog-test-password", rounds=4),
                    )
                )
            memberships = (
                (tenant_a, users["alice@example.test"], "consumer"),
                (tenant_a, users["erin@example.test"], "consumer"),
                (tenant_a, users["operator-a@example.test"], "operator"),
                (tenant_b, users["bob@example.test"], "consumer"),
                (tenant_b, users["operator-b@example.test"], "operator"),
            )
            for tenant_id, user_id, role in memberships:
                await admin.execute(
                    "INSERT INTO iam.memberships (tenant_id, user_id, role) VALUES ($1, $2, $3)",
                    tenant_id,
                    user_id,
                    role,
                )
    finally:
        await admin.close()
    return {
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "alice": users["alice@example.test"],
        "erin": users["erin@example.test"],
        "bob": users["bob@example.test"],
        "operator_a": users["operator-a@example.test"],
        "operator_b": users["operator-b@example.test"],
    }


@pytest.fixture
def catalog_env(isolated_test_env: dict[str, str]) -> dict:
    db_name = f"cmh_m201_{secrets.token_hex(4)}"
    ids = _run(_prepare_catalog_database(isolated_test_env, db_name))
    try:
        yield {"env": isolated_test_env, "db_name": db_name, **ids}
    finally:
        _run(_drop_database(isolated_test_env, db_name))


@pytest.fixture
def empty_migrated_env(isolated_test_env: dict[str, str]) -> dict:
    db_name = f"cmh_m201s_{secrets.token_hex(4)}"
    _run(_prepare_empty_database(isolated_test_env, db_name))
    try:
        yield {"env": isolated_test_env, "db_name": db_name}
    finally:
        _run(_drop_database(isolated_test_env, db_name))


@dataclass
class CatalogHarness:
    engine: Any
    session_factory: Any
    service: CatalogService


@asynccontextmanager
async def open_catalog_harness(data: dict):
    url = URL.create(
        "postgresql+asyncpg",
        username=APP_USER,
        password=data["env"]["PG_APP_PASSWORD"],
        host=HOST,
        port=PORT,
        database=data["db_name"],
    )
    engine = create_async_engine(url, pool_size=4, max_overflow=0, pool_timeout=2.0)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield CatalogHarness(
            engine=engine,
            session_factory=session_factory,
            service=CatalogService(session_factory),
        )
    finally:
        await engine.dispose()


def _ctx(data: dict, tenant_key: str, user_key: str) -> TenantContext:
    return build_tenant_context(
        data[tenant_key], user_id=data[user_key], request_id="req-catalog-test"
    )


def _product_row(
    sku_id: str,
    *,
    title: str | None = None,
    category: str = "laptop",
    price_minor: int = 500000,
    memory_gb: int | None = 16,
    stock_qty: int = 3,
    status: str = "active",
):
    return build_product_input(
        sku_id=sku_id,
        title=title or f"测试商品 {sku_id}",
        category=category,
        price_minor=price_minor,
        memory_gb=memory_gb,
        attributes={"fixture": True},
        stock_qty=stock_qty,
        status=status,
    )


async def _admin_fetch(data: dict, query: str, *args):
    admin = await _admin_connect(data["env"], data["db_name"])
    try:
        return await admin.fetch(query, *args)
    finally:
        await admin.close()


async def _catalog_counts(data: dict) -> dict[str, int]:
    rows = await _admin_fetch(
        data,
        "SELECT "
        "(SELECT count(*) FROM catalog.products) AS products, "
        "(SELECT count(*) FROM catalog.inventory) AS inventory",
    )
    return {"products": int(rows[0]["products"]), "inventory": int(rows[0]["inventory"])}


def test_import_products_is_idempotent_per_store_updates_version_and_guards_role(catalog_env):
    async def scenario():
        async with open_catalog_harness(catalog_env) as h:
            operator_a = _ctx(catalog_env, "tenant_a", "operator_a")
            buyer_a = _ctx(catalog_env, "tenant_a", "alice")
            operator_b = _ctx(catalog_env, "tenant_b", "operator_b")

            rows_a = [
                _product_row("P01", price_minor=549900, memory_gb=16, stock_qty=5),
                _product_row("P02", price_minor=579900, memory_gb=32, stock_qty=3),
            ]
            first = await h.service.import_products(operator_a, rows_a)
            assert (first.inserted, first.updated, first.unchanged, first.total_rows) == (
                2,
                0,
                0,
                2,
            )
            assert first.sku_ids == ("P01", "P02")
            assert await _catalog_counts(catalog_env) == {"products": 2, "inventory": 2}

            p01 = await h.service.get_product(operator_a, "P01")
            assert p01.price_minor == 549900
            assert p01.currency == "CNY"
            assert p01.memory_gb == 16
            assert p01.stock_qty == 5
            assert p01.version == 1
            assert p01.in_stock is True

            # Re-importing identical rows adds no rows and does not bump versions.
            second = await h.service.import_products(operator_a, rows_a)
            assert (second.inserted, second.updated, second.unchanged) == (0, 0, 2)
            assert (await h.service.get_product(operator_a, "P01")).version == 1
            assert (await h.service.get_product(operator_a, "P02")).version == 1
            assert await _catalog_counts(catalog_env) == {"products": 2, "inventory": 2}

            # The same SKU id in another store is an independent row.
            other_store = await h.service.import_products(
                operator_b,
                [_product_row("P01", price_minor=399900, memory_gb=32, stock_qty=4)],
            )
            assert (other_store.inserted, other_store.updated, other_store.unchanged) == (
                1,
                0,
                0,
            )
            assert await _catalog_counts(catalog_env) == {"products": 3, "inventory": 3}
            assert (await h.service.get_product(operator_a, "P01")).price_minor == 549900
            assert (await h.service.get_product(operator_b, "P01")).price_minor == 399900

            # Buyer role is not allowed to import; bad batches are rejected atomically.
            with pytest.raises(ProductImportForbiddenError):
                await h.service.import_products(
                    buyer_a, [_product_row("P99", price_minor=100000)]
                )
            with pytest.raises(ProductInputError):
                await h.service.import_products(
                    operator_a, [_product_row("DUP"), _product_row("DUP")]
                )
            with pytest.raises(ProductInputError):
                await h.service.import_products(
                    operator_a,
                    [build_product_input(**{"sku_id": "BAD", "title": "x", "category": "laptop", "price_minor": 0})],
                )
            assert await _catalog_counts(catalog_env) == {"products": 3, "inventory": 3}

            # Changing price/stock updates the row, bumps version once, adds no rows.
            changed_rows = [
                _product_row("P01", price_minor=559900, memory_gb=16, stock_qty=7),
                _product_row("P02", price_minor=579900, memory_gb=32, stock_qty=3),
            ]
            updated = await h.service.import_products(operator_a, changed_rows)
            assert (updated.inserted, updated.updated, updated.unchanged) == (0, 1, 1)
            assert await _catalog_counts(catalog_env) == {"products": 3, "inventory": 3}
            p01 = await h.service.get_product(operator_a, "P01")
            assert p01.price_minor == 559900
            assert p01.stock_qty == 7
            assert p01.version == 2
            assert (await h.service.get_product(operator_a, "P02")).version == 1

            again = await h.service.import_products(operator_a, changed_rows)
            assert (again.inserted, again.updated, again.unchanged) == (0, 0, 2)
            assert (await h.service.get_product(operator_a, "P01")).version == 2

            empty = await h.service.import_products(operator_a, [])
            assert (empty.inserted, empty.updated, empty.unchanged, empty.total_rows) == (
                0,
                0,
                0,
                0,
            )

    _run(scenario())


def test_price_units_currency_and_inventory_are_stored_as_integer_minor_units(catalog_env):
    async def scenario():
        async with open_catalog_harness(catalog_env) as h:
            operator_a = _ctx(catalog_env, "tenant_a", "operator_a")
            buyer_a = _ctx(catalog_env, "tenant_a", "alice")
            smoke_a = build_smoke_products()["shop-a"]
            result = await h.service.import_products(operator_a, smoke_a)
            assert (result.inserted, result.updated, result.unchanged) == (3, 0, 0)

            expected = {
                "P01": (549900, 16, 5),
                "P02": (579900, 32, 3),
                "P03": (629900, 32, 2),
            }
            for sku, (price_minor, memory_gb, stock) in expected.items():
                product = await h.service.get_product(buyer_a, sku)
                assert product.price_minor == price_minor
                assert product.currency == "CNY"
                assert product.memory_gb == memory_gb
                assert product.stock_qty == stock
                assert product.category == "laptop"
                assert product.attributes.get("usage")

            rows = await _admin_fetch(
                catalog_env,
                "SELECT sku_id, price_minor, pg_typeof(price_minor)::text AS price_type, "
                "currency, version FROM catalog.products "
                "WHERE tenant_id = $1 ORDER BY sku_id",
                catalog_env["tenant_a"],
            )
            assert [row["sku_id"] for row in rows] == ["P01", "P02", "P03"]
            assert [(int(r["price_minor"]), r["price_type"], r["currency"], int(r["version"])) for r in rows] == [
                (549900, "integer", "CNY", 1),
                (579900, "integer", "CNY", 1),
                (629900, "integer", "CNY", 1),
            ]
            inv_rows = await _admin_fetch(
                catalog_env,
                "SELECT sku_id, stock_qty FROM catalog.inventory "
                "WHERE tenant_id = $1 ORDER BY sku_id",
                catalog_env["tenant_a"],
            )
            assert [(r["sku_id"], int(r["stock_qty"])) for r in inv_rows] == [
                ("P01", 5),
                ("P02", 3),
                ("P03", 2),
            ]

    _run(scenario())


def test_bounded_search_applies_hard_filters_stock_limit_and_tenant_isolation(catalog_env):
    async def scenario():
        async with open_catalog_harness(catalog_env) as h:
            operator_a = _ctx(catalog_env, "tenant_a", "operator_a")
            operator_b = _ctx(catalog_env, "tenant_b", "operator_b")
            buyer_a = _ctx(catalog_env, "tenant_a", "alice")
            buyer_b = _ctx(catalog_env, "tenant_b", "bob")

            rows_a = [
                _product_row("P01", price_minor=549900, memory_gb=16, stock_qty=5),
                _product_row("P02", price_minor=579900, memory_gb=32, stock_qty=3),
                _product_row("P03", price_minor=629900, memory_gb=32, stock_qty=0),
                _product_row("P04", price_minor=500000, memory_gb=32, stock_qty=4, status="inactive"),
                _product_row("P05", price_minor=450000, memory_gb=64, stock_qty=1),
            ]
            mouse_rows = [
                _product_row(
                    f"M{i:02d}",
                    title=f"合成鼠标 M{i:02d}",
                    category="mouse",
                    price_minor=100000 + i * 1000,
                    memory_gb=None,
                    stock_qty=1,
                )
                for i in range(1, 26)
            ]
            await h.service.import_products(operator_a, [*rows_a, *mouse_rows])
            await h.service.import_products(
                operator_b,
                [
                    _product_row("P01", price_minor=399900, memory_gb=32, stock_qty=4),
                    _product_row("P90", price_minor=100000, memory_gb=64, stock_qty=9),
                ],
            )

            laptops = await h.service.search_products(
                buyer_a, category="laptop", limit=20
            )
            assert [item.sku_id for item in laptops] == ["P05", "P01", "P02"]
            assert all(item.stock_qty > 0 and item.status == "active" for item in laptops)

            filtered = await h.service.search_products(
                buyer_a,
                category="laptop",
                max_price_minor=550000,
                memory_min_gb=32,
                limit=20,
            )
            assert [item.sku_id for item in filtered] == ["P05"]

            # Out-of-stock is excluded by default and included only when asked.
            with_out_of_stock = await h.service.search_products(
                buyer_a,
                category="laptop",
                in_stock_only=False,
                limit=20,
            )
            assert [item.sku_id for item in with_out_of_stock] == [
                "P05",
                "P01",
                "P02",
                "P03",
            ]

            # Legal empty result is an empty list, not an exception.
            assert (
                await h.service.search_products(
                    buyer_a, category="laptop", max_price_minor=1, limit=20
                )
                == []
            )
            assert (
                await h.service.search_products(buyer_a, category="no_such_cat")
                == []
            )

            # LIMIT is validated and bounded (max 50); ordering is stable.
            assert len(await h.service.search_products(buyer_a, category="mouse")) == 20
            limited = await h.service.search_products(
                buyer_a, category="mouse", limit=5
            )
            assert [item.sku_id for item in limited] == [
                "M01",
                "M02",
                "M03",
                "M04",
                "M05",
            ]
            assert len(
                await h.service.search_products(buyer_a, category="mouse", limit=50)
            ) == 25
            for bad_limit in (0, -1, 51, True, 2.5, "5"):
                with pytest.raises(ProductInputError):
                    await h.service.search_products(buyer_a, limit=bad_limit)
            for bad_args in (
                {"category": "laptop' OR '1'='1"},
                {"category": "Laptop"},
                {"max_price_minor": -1},
                {"max_price_minor": True},
                {"memory_min_gb": -1},
                {"memory_min_gb": "32"},
                {"in_stock_only": "yes"},
            ):
                with pytest.raises(ProductInputError):
                    await h.service.search_products(buyer_a, **bad_args)

            # Tenant B only sees its own store; cross-tenant rows stay hidden.
            b_laptops = await h.service.search_products(
                buyer_b, category="laptop", limit=20
            )
            assert [item.sku_id for item in b_laptops] == ["P90", "P01"]
            assert [item.price_minor for item in b_laptops] == [100000, 399900]

            async with h.session_factory() as session:
                async with session.begin():
                    await apply_tenant_context(session, buyer_b)
                    hidden = (
                        await session.execute(
                            text(
                                "SELECT count(*) FROM catalog.products "
                                "WHERE tenant_id = :tenant_id"
                            ),
                            {"tenant_id": catalog_env["tenant_a"]},
                        )
                    ).scalar_one()
                    all_visible = (
                        await session.execute(
                            text("SELECT count(*) FROM catalog.products")
                        )
                    ).scalar_one()
            assert hidden == 0
            assert all_visible == 2

    _run(scenario())


def test_out_of_stock_inactive_and_cross_tenant_products_are_rejected(catalog_env):
    async def scenario():
        async with open_catalog_harness(catalog_env) as h:
            operator_a = _ctx(catalog_env, "tenant_a", "operator_a")
            operator_b = _ctx(catalog_env, "tenant_b", "operator_b")
            buyer_a = _ctx(catalog_env, "tenant_a", "alice")
            buyer_a2 = _ctx(catalog_env, "tenant_a", "erin")
            buyer_b = _ctx(catalog_env, "tenant_b", "bob")

            await h.service.import_products(
                operator_a,
                [
                    _product_row("P01", price_minor=549900, stock_qty=2),
                    _product_row("P02", price_minor=579900, stock_qty=0),
                    _product_row("P03", price_minor=629900, stock_qty=1, status="inactive"),
                    _product_row("AONLY", price_minor=300000, stock_qty=3),
                ],
            )
            await h.service.import_products(
                operator_b,
                [
                    _product_row("P01", price_minor=399900, stock_qty=10),
                    _product_row("BONLY", price_minor=200000, stock_qty=5),
                ],
            )

            purchasable = await h.service.require_purchasable_product(
                buyer_a, "P01", quantity=2
            )
            assert purchasable.price_minor == 549900
            assert purchasable.stock_qty == 2 and purchasable.in_stock is True

            for sku in ("BONLY", "MISSING"):
                with pytest.raises(ProductNotFoundError):
                    await h.service.get_product(buyer_a, sku)

            with pytest.raises(InsufficientStockError):
                await h.service.require_purchasable_product(buyer_a, "P01", quantity=3)
            with pytest.raises(InsufficientStockError):
                await h.service.require_purchasable_product(buyer_a, "P02", quantity=1)
            with pytest.raises(ProductUnavailableError):
                await h.service.require_purchasable_product(buyer_a, "P03", quantity=1)
            with pytest.raises(ProductNotFoundError):
                await h.service.require_purchasable_product(buyer_a, "BONLY")

            detail_out = await h.service.get_product(buyer_a, "P02")
            assert detail_out.stock_qty == 0 and detail_out.in_stock is False
            detail_inactive = await h.service.get_product(buyer_a, "P03")
            assert detail_inactive.status == "inactive" and detail_inactive.in_stock is False

            # Same-store, different-user reads follow membership + tenant scope.
            erin_p01 = await h.service.get_product(buyer_a2, "P01")
            assert erin_p01.stock_qty == 2
            with pytest.raises(InsufficientStockError):
                await h.service.require_purchasable_product(buyer_a2, "P02")

            # Other store sees its own P01 and its own BONLY, never A's AONLY.
            bob_p01 = await h.service.require_purchasable_product(
                buyer_b, "P01", quantity=4
            )
            assert bob_p01.price_minor == 399900 and bob_p01.stock_qty == 10
            assert (
                await h.service.require_purchasable_product(buyer_b, "BONLY")
            ).price_minor == 200000
            with pytest.raises(ProductNotFoundError):
                await h.service.get_product(buyer_b, "AONLY")

            for bad_quantity in (0, -1, True, 1.5, "1", 1_000_001):
                with pytest.raises(ProductInputError):
                    await h.service.require_purchasable_product(
                        buyer_a, "P01", quantity=bad_quantity
                    )
            with pytest.raises(ProductInputError):
                await h.service.get_product(buyer_a, "bad sku")

    _run(scenario())


def test_seed_cli_smoke_is_idempotent_correct_units_and_never_prints_secrets(empty_migrated_env):
    env = empty_migrated_env["env"]
    db_name = empty_migrated_env["db_name"]
    script = ROOT / "scripts" / "seed.py"

    process_env = os.environ.copy()
    for key in list(process_env):
        if key.startswith("PG_") or key in ("POSTGRES_DB", "DATABASE_URL", "CM_SEED_PASSWORD"):
            process_env.pop(key)
    process_env.update(
        {
            "PG_HOST": HOST,
            "PG_PORT": str(PORT),
            "POSTGRES_DB": db_name,
            "PG_ADMIN_USER": ADMIN,
            "PG_ADMIN_PASSWORD": env["PG_ADMIN_PASSWORD"],
        }
    )

    first = subprocess.run(
        [sys.executable, str(script), "--dataset", "smoke"],
        cwd=ROOT,
        env=process_env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert first.returncode == 0, (first.stdout + first.stderr)[-1400:]
    summary = json.loads(first.stdout)
    assert summary["dataset"] == "smoke"
    assert summary["tenants"] == {"created": 2, "existing": 0, "total": 2}
    assert summary["users"] == {"created": 5, "existing": 0, "total": 5}
    assert summary["memberships"]["created"] == 5
    assert summary["products"] == {
        "inserted": 4,
        "updated": 0,
        "unchanged": 0,
        "total": 4,
    }
    combined_first = first.stdout + first.stderr
    assert env["PG_ADMIN_PASSWORD"] not in combined_first
    assert DEFAULT_SMOKE_PASSWORD not in combined_first
    assert "$2b$" not in combined_first

    async def inspect_after_first():
        admin = await _admin_connect(env, db_name)
        try:
            tenants = await admin.fetch(
                "SELECT slug, name FROM iam.tenants ORDER BY slug"
            )
            users = await admin.fetch(
                "SELECT email, password_hash FROM iam.users ORDER BY email"
            )
            memberships = await admin.fetch(
                "SELECT t.slug, u.email, m.role FROM iam.memberships m "
                "JOIN iam.tenants t ON t.id = m.tenant_id "
                "JOIN iam.users u ON u.id = m.user_id ORDER BY t.slug, u.email"
            )
            products = await admin.fetch(
                "SELECT t.slug, p.sku_id, p.price_minor, "
                "pg_typeof(p.price_minor)::text AS price_type, p.currency, "
                "p.memory_gb, p.version, i.stock_qty "
                "FROM catalog.products p "
                "JOIN catalog.inventory i ON i.tenant_id = p.tenant_id AND i.sku_id = p.sku_id "
                "JOIN iam.tenants t ON t.id = p.tenant_id "
                "ORDER BY t.slug, p.sku_id"
            )
        finally:
            await admin.close()
        return tenants, users, memberships, products

    tenants, users, memberships, products = _run(inspect_after_first())
    assert [(r["slug"], r["name"]) for r in tenants] == [
        ("shop-a", "甲店"),
        ("shop-b", "乙店"),
    ]
    assert len(users) == 5
    assert all(r["password_hash"].startswith("$2b$") for r in users)
    hash_by_email = {r["email"]: r["password_hash"] for r in users}
    assert verify_password(DEFAULT_SMOKE_PASSWORD, hash_by_email["buyer-a@example.test"])
    assert not verify_password("wrong-password", hash_by_email["buyer-a@example.test"])
    assert [(r["slug"], r["email"], r["role"]) for r in memberships] == [
        ("shop-a", "buyer-a2@example.test", "consumer"),
        ("shop-a", "buyer-a@example.test", "consumer"),
        ("shop-a", "operator-a@example.test", "operator"),
        ("shop-b", "buyer-b@example.test", "consumer"),
        ("shop-b", "operator-b@example.test", "operator"),
    ]
    assert [
        (
            r["slug"],
            r["sku_id"],
            int(r["price_minor"]),
            r["price_type"],
            r["currency"],
            int(r["memory_gb"]),
            int(r["version"]),
            int(r["stock_qty"]),
        )
        for r in products
    ] == [
        ("shop-a", "P01", 549900, "integer", "CNY", 16, 1, 5),
        ("shop-a", "P02", 579900, "integer", "CNY", 32, 1, 3),
        ("shop-a", "P03", 629900, "integer", "CNY", 32, 1, 2),
        ("shop-b", "P01", 399900, "integer", "CNY", 32, 1, 4),
    ]
    first_hashes = hash_by_email

    second = subprocess.run(
        [sys.executable, str(script), "--dataset", "smoke"],
        cwd=ROOT,
        env=process_env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert second.returncode == 0, (second.stdout + second.stderr)[-1400:]
    second_summary = json.loads(second.stdout)
    assert second_summary["tenants"] == {"created": 0, "existing": 2, "total": 2}
    assert second_summary["users"] == {"created": 0, "existing": 5, "total": 5}
    assert second_summary["memberships"] == {
        "created": 0,
        "updated": 0,
        "unchanged": 5,
        "total": 5,
    }
    assert second_summary["products"] == {
        "inserted": 0,
        "updated": 0,
        "unchanged": 4,
        "total": 4,
    }
    combined_second = second.stdout + second.stderr
    assert env["PG_ADMIN_PASSWORD"] not in combined_second
    assert DEFAULT_SMOKE_PASSWORD not in combined_second
    assert "$2b$" not in combined_second

    tenants2, users2, memberships2, products2 = _run(inspect_after_first())
    assert len(tenants2) == 2 and len(users2) == 5 and len(memberships2) == 5
    assert len(products2) == 4
    assert [int(r["version"]) for r in products2] == [1, 1, 1, 1]
    assert {r["email"]: r["password_hash"] for r in users2} == first_hashes

    invalid = subprocess.run(
        [sys.executable, str(script), "--dataset", "unknown"],
        cwd=ROOT,
        env=process_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert invalid.returncode == 2
    assert "unsupported dataset" in (invalid.stdout + invalid.stderr).lower()
