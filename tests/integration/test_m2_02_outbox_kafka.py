from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import asyncpg
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.commerce import CatalogService, build_product_input
from app.core.config import Settings
from app.iam.tenant import TenantContext, apply_tenant_context, build_tenant_context
from app.infrastructure import (
    KafkaConsumerHaltedError,
    KafkaEventConsumer,
    KafkaProducerAdapter,
    OutboxPublisher,
    OutboxWriter,
    build_outbox_event,
    encode_event_envelope,
)
from app.iam import hash_password

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PG_PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
KAFKA_BOOTSTRAP = os.environ.get("KAFKA_TEST_BOOTSTRAP_SERVERS", "127.0.0.1:19092")
ADMIN = "cm_admin"
APP_USER = "cm_app"
MIGRATOR = "cm_migrator"
PUBLISHER = "cm_outbox_publisher"
TOPICS = ("product.events", "inventory.events")


def _run(coro):
    if sys.platform == "win32":
        previous = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        try:
            return asyncio.run(coro)
        finally:
            asyncio.set_event_loop_policy(previous)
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
        port=PG_PORT,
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
            "PG_PORT": str(PG_PORT),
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
    assert completed.returncode == 0, (completed.stdout + completed.stderr)[-1600:]


async def _prepare_outbox_database(env: dict[str, str], db_name: str) -> dict[str, Any]:
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f"CREATE DATABASE {_ident(db_name)} OWNER {_ident(MIGRATOR)}")
        await admin.execute(
            f"GRANT CONNECT, TEMPORARY ON DATABASE {_ident(db_name)} "
            f"TO {_ident(APP_USER)}, {_ident(PUBLISHER)}"
        )
    finally:
        await admin.close()
    migrator = await asyncpg.connect(
        host=HOST,
        port=PG_PORT,
        user=MIGRATOR,
        password=env["PG_MIGRATOR_PASSWORD"],
        database=db_name,
        timeout=5,
    )
    try:
        await migrator.execute(f"CREATE SCHEMA commerce AUTHORIZATION {_ident(MIGRATOR)}")
        await migrator.execute(f"GRANT USAGE ON SCHEMA commerce TO {_ident(APP_USER)}")
    finally:
        await migrator.close()
    _run_alembic(env, db_name)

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
            password_hash = hash_password("outbox-test-password", rounds=4)
            for email, name in (
                ("operator-a@example.test", "Operator A"),
                ("buyer-a@example.test", "Buyer A"),
                ("operator-b@example.test", "Operator B"),
                ("buyer-b@example.test", "Buyer B"),
            ):
                users[email] = str(
                    await admin.fetchval(
                        "INSERT INTO iam.users (email, display_name, password_hash) "
                        "VALUES ($1, $2, $3) RETURNING id",
                        email,
                        name,
                        password_hash,
                    )
                )
            for tenant_id, user_id, role in (
                (tenant_a, users["operator-a@example.test"], "operator"),
                (tenant_a, users["buyer-a@example.test"], "consumer"),
                (tenant_b, users["operator-b@example.test"], "operator"),
                (tenant_b, users["buyer-b@example.test"], "consumer"),
            ):
                await admin.execute(
                    "INSERT INTO iam.memberships (tenant_id, user_id, role) "
                    "VALUES ($1, $2, $3)",
                    tenant_id,
                    user_id,
                    role,
                )
    finally:
        await admin.close()
    return {
        "env": env,
        "db_name": db_name,
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "operator_a": users["operator-a@example.test"],
        "buyer_a": users["buyer-a@example.test"],
        "operator_b": users["operator-b@example.test"],
        "buyer_b": users["buyer-b@example.test"],
    }


@pytest.fixture
def outbox_env(isolated_test_env: dict[str, str]) -> dict[str, Any]:
    db_name = f"cmh_m202_{secrets.token_hex(4)}"
    data = _run(_prepare_outbox_database(isolated_test_env, db_name))
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


def _ctx(data: dict[str, Any], tenant_key: str, user_key: str) -> TenantContext:
    return build_tenant_context(
        data[tenant_key], user_id=data[user_key], request_id="req-m202-test"
    )


def _product_row(
    sku_id: str,
    *,
    price_minor: int = 500000,
    stock_qty: int = 3,
    status: str = "active",
    title: str | None = None,
):
    return build_product_input(
        sku_id=sku_id,
        title=title or f"测试商品 {sku_id}",
        category="laptop",
        price_minor=price_minor,
        currency="CNY",
        memory_gb=16,
        attributes={"fixture": True},
        stock_qty=stock_qty,
        status=status,
    )


@asynccontextmanager
async def _open_catalog(data: dict[str, Any]):
    url = URL.create(
        "postgresql+asyncpg",
        username=APP_USER,
        password=data["env"]["PG_APP_PASSWORD"],
        host=HOST,
        port=PG_PORT,
        database=data["db_name"],
    )
    engine = create_async_engine(url, pool_size=4, max_overflow=0, pool_timeout=0.5)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield CatalogService(session_factory), session_factory
    finally:
        await engine.dispose()


def _settings(data: dict[str, Any], **overrides) -> Settings:
    values = {
        "outbox_db_host": HOST,
        "outbox_db_port": PG_PORT,
        "outbox_db": data["db_name"],
        "outbox_db_user": PUBLISHER,
        "outbox_db_password": SecretStr(data["env"]["OUTBOX_DB_PASSWORD"]),
        "kafka_bootstrap_servers": KAFKA_BOOTSTRAP,
        "kafka_client_id": "cmh-m202-test",
        "kafka_request_timeout_ms": 3000,
        "kafka_metadata_max_age_ms": 5000,
        "kafka_send_timeout_sec": 3.0,
        "kafka_consumer_poll_timeout_ms": 300,
        "kafka_consumer_max_messages": 100,
    }
    values.update(overrides)
    return Settings(**values)


@asynccontextmanager
async def _open_publisher(data: dict[str, Any], **overrides):
    settings = _settings(data, **overrides)
    engine = create_async_engine(
        settings.outbox_sqlalchemy_url(),
        pool_size=1,
        max_overflow=0,
        pool_timeout=3.0,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield session_factory, settings
    finally:
        await engine.dispose()


async def _admin_fetch(data: dict[str, Any], query: str, *args):
    admin = await _admin_connect(data["env"], data["db_name"])
    try:
        return await admin.fetch(query, *args)
    finally:
        await admin.close()


async def _admin_execute(data: dict[str, Any], query: str, *args):
    admin = await _admin_connect(data["env"], data["db_name"])
    try:
        await admin.execute(query, *args)
    finally:
        await admin.close()


async def _outbox_rows(
    data: dict[str, Any], tenant_id: str | None = None
) -> list[dict[str, Any]]:
    if tenant_id is None:
        rows = await _admin_fetch(
            data,
            "SELECT id, event_id, tenant_id, topic, event_type, entity_type, "
            "entity_id, source_version, partition_key, payload, occurred_at, "
            "created_at, available_at, claimed_by, lease_until, publish_attempts, "
            "last_attempt_at, last_error, published_at "
            "FROM events.outbox ORDER BY id",
        )
    else:
        rows = await _admin_fetch(
            data,
            "SELECT id, event_id, tenant_id, topic, event_type, entity_type, "
            "entity_id, source_version, partition_key, payload, occurred_at, "
            "created_at, available_at, claimed_by, lease_until, publish_attempts, "
            "last_attempt_at, last_error, published_at "
            "FROM events.outbox WHERE tenant_id = $1 ORDER BY id",
            tenant_id,
        )
    result = []
    for row in rows:
        item = dict(row)
        item["event_id"] = str(item["event_id"])
        item["tenant_id"] = str(item["tenant_id"])
        if isinstance(item["payload"], str):
            item["payload"] = json.loads(item["payload"])
        result.append(item)
    return result


async def _consume_until(
    consumer: KafkaEventConsumer,
    handler,
    predicate,
    *,
    timeout: float = 20.0,
    max_messages: int = 100,
) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for kafka events")
        result = await consumer.consume_available(
            handler, max_messages=max_messages, timeout_ms=300
        )
        assert result.failed == 0 and not result.halted, result.as_dict()


async def _stop_quietly(obj, timeout: float = 5.0) -> None:
    stop = getattr(obj, "stop", None)
    if stop is None:
        return
    try:
        await asyncio.wait_for(stop(), timeout=timeout)
    except Exception:
        pass


def test_outbox_events_written_in_same_transaction_and_roll_back_with_catalog(
    outbox_env: dict[str, Any],
):
    async def scenario():
        data = outbox_env
        tenant_a = data["tenant_a"]
        tenant_b = data["tenant_b"]
        async with _open_catalog(data) as (service, _):
            operator_a = _ctx(data, "tenant_a", "operator_a")
            operator_b = _ctx(data, "tenant_b", "operator_b")

            first = await service.import_products(
                operator_a,
                [
                    _product_row("P01", price_minor=500000, stock_qty=3),
                    _product_row("P02", price_minor=579900, stock_qty=2),
                ],
            )
            assert (first.inserted, first.updated, first.unchanged) == (2, 0, 0)
            rows = await _outbox_rows(data, tenant_a)
            assert [
                (r["event_type"], r["entity_id"], r["source_version"], r["topic"], r["entity_type"])
                for r in rows
            ] == [
                ("product.updated", "P01", 1, "product.events", "product"),
                ("inventory.changed", "P01", 1, "inventory.events", "inventory"),
                ("product.updated", "P02", 1, "product.events", "product"),
                ("inventory.changed", "P02", 1, "inventory.events", "inventory"),
            ]
            for row in rows:
                assert row["tenant_id"] == tenant_a
                assert row["partition_key"] == (
                    f"{tenant_a}:{row['entity_type']}:{row['entity_id']}"
                )
                assert row["published_at"] is None
                assert row["publish_attempts"] == 0
                assert row["claimed_by"] is None and row["lease_until"] is None
            assert rows[0]["payload"] == {
                "sku_id": "P01",
                "version": 1,
                "category": "laptop",
                "price_minor": 500000,
                "currency": "CNY",
                "memory_gb": 16,
                "status": "active",
                "changed_fields": ["created"],
            }
            assert rows[1]["payload"] == {
                "sku_id": "P01",
                "version": 1,
                "stock_qty": 3,
                "in_stock": True,
                "changed_fields": ["created"],
            }

            # Identical re-import changes nothing and emits no new events.
            again = await service.import_products(
                operator_a,
                [
                    _product_row("P01", price_minor=500000, stock_qty=3),
                    _product_row("P02", price_minor=579900, stock_qty=2),
                ],
            )
            assert again.unchanged == 2
            assert len(await _outbox_rows(data, tenant_a)) == 4
            assert (await service.get_product(operator_a, "P01")).version == 1

            # Product-only change: one product.updated event with the new version.
            await service.import_products(
                operator_a, [_product_row("P01", price_minor=610000, stock_qty=3)]
            )
            rows = await _outbox_rows(data, tenant_a)
            assert len(rows) == 5
            latest = rows[-1]
            assert (
                latest["event_type"],
                latest["entity_id"],
                latest["source_version"],
            ) == ("product.updated", "P01", 2)
            assert latest["payload"]["changed_fields"] == ["price_minor"]
            assert latest["payload"]["price_minor"] == 610000

            # Stock-only change: one inventory.changed event.
            await service.import_products(
                operator_a, [_product_row("P02", price_minor=579900, stock_qty=7)]
            )
            rows = await _outbox_rows(data, tenant_a)
            assert len(rows) == 6
            latest = rows[-1]
            assert (
                latest["event_type"],
                latest["entity_id"],
                latest["source_version"],
            ) == ("inventory.changed", "P02", 2)
            assert latest["payload"] == {
                "sku_id": "P02",
                "version": 2,
                "stock_qty": 7,
                "in_stock": True,
                "changed_fields": ["stock_qty"],
            }

            # Combined update emits both events with the same new version.
            await service.import_products(
                operator_a, [_product_row("P01", price_minor=620000, stock_qty=1)]
            )
            rows = await _outbox_rows(data, tenant_a)
            assert len(rows) == 8
            assert [
                (r["event_type"], r["entity_id"], r["source_version"])
                for r in rows[-2:]
            ] == [
                ("product.updated", "P01", 3),
                ("inventory.changed", "P01", 3),
            ]
            assert rows[-2]["payload"]["changed_fields"] == ["price_minor"]
            assert rows[-1]["payload"]["stock_qty"] == 1

            # Another tenant gets its own event rows with the same sku_id.
            await service.import_products(
                operator_b, [_product_row("P01", price_minor=399900, stock_qty=4)]
            )
            assert len(await _outbox_rows(data, tenant_b)) == 2
            assert len(await _outbox_rows(data, tenant_a)) == 8

            # Outbox write failure rolls back the product/inventory change in
            # the same transaction; restoring the grant lets a retry commit both.
            await _admin_execute(
                data, "REVOKE INSERT ON TABLE events.outbox FROM cm_app"
            )
            try:
                with pytest.raises(Exception):
                    await service.import_products(
                        operator_a,
                        [_product_row("P01", price_minor=999900, stock_qty=9)],
                    )
            finally:
                await _admin_execute(
                    data, "GRANT INSERT ON TABLE events.outbox TO cm_app"
                )
            unchanged = await service.get_product(operator_a, "P01")
            assert unchanged.price_minor == 620000
            assert unchanged.stock_qty == 1
            assert unchanged.version == 3
            assert len(await _outbox_rows(data, tenant_a)) == 8

            await service.import_products(
                operator_a, [_product_row("P01", price_minor=999900, stock_qty=9)]
            )
            final = await service.get_product(operator_a, "P01")
            assert final.price_minor == 999900 and final.stock_qty == 9
            assert final.version == 4
            rows = await _outbox_rows(data, tenant_a)
            assert len(rows) == 10
            assert [
                (r["event_type"], r["source_version"]) for r in rows[-2:]
            ] == [("product.updated", 4), ("inventory.changed", 4)]

    _run(scenario())


def test_outbox_rls_and_publisher_role_least_privilege(outbox_env: dict[str, Any]):
    async def scenario():
        data = outbox_env
        tenant_a = data["tenant_a"]
        tenant_b = data["tenant_b"]
        async with _open_catalog(data) as (service, session_factory):
            operator_a = _ctx(data, "tenant_a", "operator_a")
            operator_b = _ctx(data, "tenant_b", "operator_b")
            buyer_a = _ctx(data, "tenant_a", "buyer_a")
            buyer_b = _ctx(data, "tenant_b", "buyer_b")
            await service.import_products(
                operator_a, [_product_row("P01", price_minor=500000, stock_qty=3)]
            )
            await service.import_products(
                operator_b, [_product_row("P01", price_minor=399900, stock_qty=4)]
            )

            async def visible_outbox(context: TenantContext) -> list[str]:
                async with session_factory() as session:
                    async with session.begin():
                        await apply_tenant_context(session, context)
                        result = await session.execute(
                            text(
                                "SELECT tenant_id, event_type FROM events.outbox ORDER BY id"
                            )
                        )
                        return [
                            f"{row['tenant_id']}:{row['event_type']}"
                            for row in result.mappings().all()
                        ]

            visible_a = await visible_outbox(operator_a)
            visible_b = await visible_outbox(operator_b)
            assert len(visible_a) == 2 and all(item.startswith(tenant_a) for item in visible_a)
            assert len(visible_b) == 2 and all(item.startswith(tenant_b) for item in visible_b)
            assert len(await visible_outbox(buyer_a)) == 2
            assert len(await visible_outbox(buyer_b)) == 2

            # cm_app cannot write another tenant's row while scoped to tenant A.
            async with session_factory() as session:
                async with session.begin():
                    await apply_tenant_context(session, operator_a)
                    with pytest.raises(Exception):
                        await OutboxWriter.enqueue(
                            session,
                            build_outbox_event(
                                event_type="product.updated",
                                tenant_id=tenant_b,
                                entity_id="X9",
                                source_version=1,
                                payload={"sku_id": "X9"},
                            ),
                        )
            assert len(await _outbox_rows(data)) == 4

            # Business role is append-only: no update or delete on outbox rows.
            for statement in (
                "UPDATE events.outbox SET published_at = now()",
                "DELETE FROM events.outbox",
            ):
                async with session_factory() as session:
                    async with session.begin():
                        await apply_tenant_context(session, operator_a)
                        with pytest.raises(Exception):
                            await session.execute(text(statement))
            rows = await _outbox_rows(data)
            assert len(rows) == 4
            assert all(row["published_at"] is None for row in rows)

            role = (
                await _admin_fetch(
                    data,
                    "SELECT rolsuper, rolcreatedb, rolcreaterole, rolbypassrls, rolcanlogin "
                    "FROM pg_roles WHERE rolname = $1",
                    PUBLISHER,
                )
            )[0]
            assert role["rolcanlogin"] is True
            assert role["rolsuper"] is False
            assert role["rolcreatedb"] is False
            assert role["rolcreaterole"] is False
            assert role["rolbypassrls"] is False

        # Dedicated publisher role reads across tenants, updates bookkeeping
        # columns only, and cannot insert/delete or alter event content.
        publisher_conn = await asyncpg.connect(
            host=HOST,
            port=PG_PORT,
            user=PUBLISHER,
            password=data["env"]["OUTBOX_DB_PASSWORD"],
            database=data["db_name"],
            timeout=5,
        )
        try:
            seen = await publisher_conn.fetch(
                "SELECT id, tenant_id, payload FROM events.outbox ORDER BY id"
            )
            assert len(seen) == 4
            assert {str(row["tenant_id"]) for row in seen} == {tenant_a, tenant_b}
            first_id = int(seen[0]["id"])
            with pytest.raises(asyncpg.PostgresError):
                await publisher_conn.execute(
                    "INSERT INTO events.outbox "
                    "(event_id, tenant_id, topic, event_type, entity_type, entity_id, "
                    "source_version, partition_key, payload) "
                    "VALUES ($1, $2, 'product.events', 'product.updated', 'product', "
                    "'P99', 1, 'key', '{}'::jsonb)",
                    str(uuid4()),
                    tenant_a,
                )
            with pytest.raises(asyncpg.PostgresError):
                await publisher_conn.execute(
                    "UPDATE events.outbox SET payload = '{}'::jsonb WHERE id = $1",
                    first_id,
                )
            with pytest.raises(asyncpg.PostgresError):
                await publisher_conn.execute(
                    "UPDATE events.outbox SET event_type = 'product.deleted' WHERE id = $1",
                    first_id,
                )
            with pytest.raises(asyncpg.PostgresError):
                await publisher_conn.execute("DELETE FROM events.outbox WHERE id = $1", first_id)
            await publisher_conn.execute(
                "UPDATE events.outbox SET claimed_by = 'lease-check', "
                "lease_until = now() + interval '5 seconds' WHERE id = $1",
                first_id,
            )
            await publisher_conn.execute(
                "UPDATE events.outbox SET claimed_by = NULL, lease_until = NULL, "
                "last_error = NULL WHERE id = $1",
                first_id,
            )
        finally:
            await publisher_conn.close()
        assert len(await _outbox_rows(data)) == 4

    _run(scenario())


def test_outbox_publisher_and_consumer_roundtrip_across_restart(
    outbox_env: dict[str, Any],
):
    async def scenario():
        data = outbox_env
        tenant_a = data["tenant_a"]
        async with _open_catalog(data) as (service, _), _open_publisher(data) as (
            pub_sf,
            settings,
        ):
            operator_a = _ctx(data, "tenant_a", "operator_a")
            await service.import_products(
                operator_a, [_product_row("P01", price_minor=500000, stock_qty=3)]
            )
            await service.import_products(
                operator_a, [_product_row("P01", price_minor=610000, stock_qty=1)]
            )
            expected = await _outbox_rows(data, tenant_a)
            assert len(expected) == 4
            expected_ids = [row["event_id"] for row in expected]
            group_id = f"cmh-m202-roundtrip-{uuid4().hex}"
            producer = KafkaProducerAdapter.from_settings(settings)
            consumer = KafkaEventConsumer.from_settings(
                settings,
                topics=TOPICS,
                group_id=group_id,
                auto_offset_reset="earliest",
            )
            publisher = OutboxPublisher(
                pub_sf, producer, owner_id="m202-pub-1", batch_size=50, lease_seconds=5.0
            )
            await producer.start()
            await consumer.start()
            collected: list[dict[str, Any]] = []

            async def handler(event):
                if event["tenant_id"] == tenant_a:
                    collected.append(event)

            try:
                result = await publisher.run_once()
                assert (
                    result.claimed,
                    result.published,
                    result.failed,
                    result.deferred,
                    result.pending,
                ) == (4, 4, 0, 0, 0)
                assert result.oldest_pending_age_seconds is None

                rows = await _outbox_rows(data, tenant_a)
                assert all(
                    row["published_at"] is not None
                    and row["publish_attempts"] == 1
                    and row["last_error"] is None
                    and row["claimed_by"] is None
                    and row["lease_until"] is None
                    for row in rows
                )

                await _consume_until(
                    consumer, handler, lambda: len(collected) >= 4, timeout=20.0
                )
                assert len(collected) == 4
                assert {event["event_id"] for event in collected} == set(expected_ids)
                product_events = [
                    event for event in collected if event["event_type"] == "product.updated"
                ]
                inventory_events = [
                    event for event in collected if event["event_type"] == "inventory.changed"
                ]
                assert [event["source_version"] for event in product_events] == [1, 2]
                assert [event["source_version"] for event in inventory_events] == [1, 2]
                assert all(event["schema_version"] == 1 for event in collected)
                assert all(
                    event["occurred_at"].endswith("Z")
                    and event["entity_type"]
                    == ("product" if event["event_type"] == "product.updated" else "inventory")
                    for event in collected
                )
                assert product_events[1]["payload"]["changed_fields"] == ["price_minor"]
                assert inventory_events[1]["payload"]["stock_qty"] == 1

                noop = await publisher.run_once()
                assert (noop.claimed, noop.published, noop.failed, noop.pending) == (
                    0,
                    0,
                    0,
                    0,
                )
                await consumer.stop()

                # A new event after the group committed offsets is consumed by
                # a restarted consumer with no duplicates of prior events.
                await service.import_products(
                    operator_a, [_product_row("P01", price_minor=700000, stock_qty=1)]
                )
                new_rows = await _outbox_rows(data, tenant_a)
                assert len(new_rows) == 5
                new_event_id = new_rows[-1]["event_id"]
                assert new_rows[-1]["event_type"] == "product.updated"
                assert new_rows[-1]["source_version"] == 3
                second = await publisher.run_once()
                assert (second.claimed, second.published, second.pending) == (1, 1, 0)

                consumer2 = KafkaEventConsumer.from_settings(
                    settings,
                    topics=TOPICS,
                    group_id=group_id,
                    auto_offset_reset="earliest",
                )
                await consumer2.start()
                collected2: list[dict[str, Any]] = []

                async def handler2(event):
                    if event["tenant_id"] == tenant_a:
                        collected2.append(event)

                try:
                    await _consume_until(
                        consumer2, handler2, lambda: len(collected2) >= 1, timeout=20.0
                    )
                    assert len(collected2) == 1
                    assert collected2[0]["event_id"] == new_event_id
                    assert collected2[0]["source_version"] == 3
                    assert collected2[0]["event_id"] not in set(expected_ids)
                finally:
                    await _stop_quietly(consumer2)
            finally:
                await _stop_quietly(consumer)
                await _stop_quietly(producer)

    _run(scenario())


def test_outbox_publisher_respects_active_lease_and_reclaims_expired_claim(
    outbox_env: dict[str, Any],
):
    async def scenario():
        data = outbox_env
        tenant_a = data["tenant_a"]
        async with _open_catalog(data) as (service, _), _open_publisher(data) as (
            pub_sf,
            settings,
        ):
            operator_a = _ctx(data, "tenant_a", "operator_a")
            await service.import_products(
                operator_a, [_product_row("P01", price_minor=500000, stock_qty=3)]
            )
            rows = await _outbox_rows(data, tenant_a)
            assert len(rows) == 2
            ids = [int(row["id"]) for row in rows]
            await _admin_execute(
                data,
                "UPDATE events.outbox SET claimed_by = 'crashed-publisher', "
                "lease_until = now() + interval '30 seconds' WHERE id = ANY($1::bigint[])",
                ids,
            )
            producer = KafkaProducerAdapter.from_settings(settings)
            await producer.start()
            publisher = OutboxPublisher(
                pub_sf, producer, owner_id="m202-lease-publisher", batch_size=50
            )
            try:
                skipped = await publisher.run_once()
                assert (
                    skipped.claimed,
                    skipped.published,
                    skipped.failed,
                    skipped.pending,
                ) == (0, 0, 0, 2)
                held = await _outbox_rows(data, tenant_a)
                assert all(
                    row["claimed_by"] == "crashed-publisher"
                    and row["published_at"] is None
                    for row in held
                )
                await _admin_execute(
                    data,
                    "UPDATE events.outbox SET lease_until = now() - interval '1 second' "
                    "WHERE id = ANY($1::bigint[])",
                    ids,
                )
                reclaimed = await publisher.run_once()
                assert (
                    reclaimed.claimed,
                    reclaimed.published,
                    reclaimed.failed,
                    reclaimed.pending,
                ) == (2, 2, 0, 0)
                published = await _outbox_rows(data, tenant_a)
                assert all(
                    row["published_at"] is not None
                    and row["claimed_by"] is None
                    and row["lease_until"] is None
                    for row in published
                )
            finally:
                await _stop_quietly(producer)

    _run(scenario())


def test_consumer_handler_failure_halts_and_resumes_without_gap(
    isolated_test_env: dict[str, str],
):
    async def scenario():
        settings = Settings(
            kafka_bootstrap_servers=KAFKA_BOOTSTRAP,
            kafka_client_id="cmh-m202-fail-test",
            kafka_request_timeout_ms=3000,
            kafka_metadata_max_age_ms=5000,
            kafka_send_timeout_sec=3.0,
            kafka_consumer_poll_timeout_ms=300,
            kafka_consumer_max_messages=100,
        )
        tenant = uuid4()
        events = [
            build_outbox_event(
                event_type="product.updated",
                tenant_id=tenant,
                entity_id="P01",
                source_version=version,
                payload={"sku_id": "P01", "version": version},
            )
            for version in (1, 2, 3)
        ]
        group_id = f"cmh-m202-failure-{uuid4().hex}"
        producer = KafkaProducerAdapter.from_settings(settings)
        await producer.start()
        try:
            for event in events:
                await producer.send_and_wait(
                    "product.events",
                    f"{tenant}:product:P01".encode("utf-8"),
                    encode_event_envelope(event),
                )
            consumer1 = KafkaEventConsumer.from_settings(
                settings,
                topics=("product.events",),
                group_id=group_id,
                auto_offset_reset="earliest",
            )
            await consumer1.start()
            seen_first: list[str] = []
            failed_id = str(events[1].event_id)

            async def failing_handler(event):
                if event["tenant_id"] != str(tenant):
                    return
                if event["event_id"] == failed_id:
                    raise ValueError("intentional handler failure")
                seen_first.append(event["event_id"])

            failure_result = None
            deadline = time.monotonic() + 20.0
            try:
                while time.monotonic() < deadline:
                    result = await consumer1.consume_available(
                        failing_handler, max_messages=100, timeout_ms=300
                    )
                    if result.failed:
                        failure_result = result
                        break
                assert failure_result is not None, "expected handler failure"
                assert failure_result.failed == 1
                assert failure_result.halted is True
                assert failure_result.last_error_type == "ValueError"
                assert seen_first == [str(events[0].event_id)]
                assert consumer1.halted is True
                with pytest.raises(KafkaConsumerHaltedError):
                    await consumer1.consume_available(failing_handler)
            finally:
                await _stop_quietly(consumer1)

            consumer2 = KafkaEventConsumer.from_settings(
                settings,
                topics=("product.events",),
                group_id=group_id,
                auto_offset_reset="earliest",
            )
            await consumer2.start()
            seen_second: list[str] = []

            async def resumed_handler(event):
                if event["tenant_id"] == str(tenant):
                    seen_second.append(event["event_id"])

            try:
                await _consume_until(
                    consumer2,
                    resumed_handler,
                    lambda: len(seen_second) >= 2,
                    timeout=20.0,
                )
                assert seen_second == [
                    str(events[1].event_id),
                    str(events[2].event_id),
                ]
                assert str(events[0].event_id) not in seen_second
            finally:
                await _stop_quietly(consumer2)
        finally:
            await _stop_quietly(producer)

    _run(scenario())


def _teststack(action: str, timeout: int = 180) -> None:
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "teststack.py"), action],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert completed.returncode == 0, (
        f"teststack {action} failed rc={completed.returncode}: "
        f"{(completed.stdout + completed.stderr)[-800:]}"
    )


def test_fault_f10_kafka_paused_outbox_retained_and_catches_up(
    outbox_env: dict[str, Any],
):
    async def scenario():
        data = outbox_env
        tenant_a = data["tenant_a"]
        settings = _settings(
            data,
            kafka_send_timeout_sec=1.0,
            kafka_request_timeout_ms=1200,
            kafka_metadata_max_age_ms=2000,
        )
        pub_engine = create_async_engine(
            settings.outbox_sqlalchemy_url(),
            pool_size=1,
            max_overflow=0,
            pool_timeout=3.0,
        )
        pub_sf = async_sessionmaker(pub_engine, expire_on_commit=False)
        producer = KafkaProducerAdapter.from_settings(settings)
        resumed_producer = None
        consumer = None
        kafka_stopped = False
        try:
            async with _open_catalog(data) as (service, _):
                operator_a = _ctx(data, "tenant_a", "operator_a")
                await service.import_products(
                    operator_a, [_product_row("P01", price_minor=500000, stock_qty=3)]
                )
                publisher = OutboxPublisher(
                    pub_sf, producer, owner_id="m202-f10", batch_size=50, lease_seconds=5.0
                )
                await producer.start()
                baseline = await publisher.run_once()
                assert (baseline.claimed, baseline.published, baseline.failed, baseline.pending) == (
                    2,
                    2,
                    0,
                    0,
                )

                # Pause the real isolated Kafka broker.
                await asyncio.to_thread(_teststack, "stop-kafka")
                kafka_stopped = True

                # Committed catalog updates still write outbox rows while paused.
                await service.import_products(
                    operator_a, [_product_row("P01", price_minor=610000, stock_qty=4)]
                )
                await service.import_products(
                    operator_a, [_product_row("P01", price_minor=620000, stock_qty=5)]
                )
                rows = await _outbox_rows(data, tenant_a)
                assert len(rows) == 6
                pending_rows = [row for row in rows if row["published_at"] is None]
                assert len(pending_rows) == 4
                pending_before, age_before = await publisher.pending_stats()
                assert pending_before == 4 and age_before is not None
                await asyncio.sleep(0.5)
                pending_wait, age_after_wait = await publisher.pending_stats()
                assert pending_wait == 4 and age_after_wait is not None
                assert age_after_wait > age_before

                # Publishing fails within the bounded timeout and retains all
                # committed rows; only the head row records the failed attempt.
                started = time.monotonic()
                failed_result = await publisher.run_once()
                elapsed = time.monotonic() - started
                assert elapsed < 10.0
                assert (
                    failed_result.claimed,
                    failed_result.published,
                    failed_result.failed,
                    failed_result.deferred,
                    failed_result.pending,
                ) == (4, 0, 1, 3, 4)
                assert failed_result.oldest_pending_age_seconds is not None
                assert failed_result.oldest_pending_age_seconds >= age_after_wait

                rows_after_failure = await _outbox_rows(data, tenant_a)
                pending_after_failure = [
                    row for row in rows_after_failure if row["published_at"] is None
                ]
                assert len(pending_after_failure) == 4
                assert all(
                    row["claimed_by"] is None and row["lease_until"] is None
                    for row in pending_after_failure
                )
                assert pending_after_failure[0]["publish_attempts"] == 1
                assert pending_after_failure[0]["last_error"] is not None
                assert len(pending_after_failure[0]["last_error"]) <= 128
                assert all(
                    row["publish_attempts"] == 0
                    for row in pending_after_failure[1:]
                )
                _, age_before_restart = await publisher.pending_stats()
                assert age_before_restart is not None and age_before_restart > 0

                # Restart Kafka and resume publishing from the retained outbox.
                await asyncio.to_thread(_teststack, "start-kafka")
                kafka_stopped = False
                await _stop_quietly(producer, timeout=8.0)

                resumed_producer = KafkaProducerAdapter.from_settings(settings)
                await resumed_producer.start()
                resumed_publisher = OutboxPublisher(
                    pub_sf,
                    resumed_producer,
                    owner_id="m202-f10-resumed",
                    batch_size=50,
                    lease_seconds=5.0,
                )
                resumed = await resumed_publisher.run_once()
                assert (
                    resumed.claimed,
                    resumed.published,
                    resumed.failed,
                    resumed.deferred,
                    resumed.pending,
                ) == (4, 4, 0, 0, 0)
                assert resumed.oldest_pending_age_seconds is None
                pending_after, age_after = await resumed_publisher.pending_stats()
                assert (pending_after, age_after) == (0, None)
                assert (age_after or 0.0) < age_before_restart

                all_rows = await _outbox_rows(data, tenant_a)
                assert len(all_rows) == 6
                assert all(row["published_at"] is not None for row in all_rows)
                assert all(row["claimed_by"] is None for row in all_rows)

                # Restarted consumer receives every event with no gap, ordered
                # per entity/version across both surviving and resumed batches.
                group_id = f"cmh-m202-f10-{uuid4().hex}"
                consumer = KafkaEventConsumer.from_settings(
                    settings,
                    topics=TOPICS,
                    group_id=group_id,
                    auto_offset_reset="earliest",
                )
                await consumer.start()
                collected: list[dict[str, Any]] = []

                async def handler(event):
                    if event["tenant_id"] == tenant_a:
                        collected.append(event)

                await _consume_until(
                    consumer, handler, lambda: len(collected) >= 6, timeout=20.0
                )
                assert len(collected) == 6
                assert {event["event_id"] for event in collected} == {
                    row["event_id"] for row in all_rows
                }
                product_events = [
                    event for event in collected if event["event_type"] == "product.updated"
                ]
                inventory_events = [
                    event for event in collected if event["event_type"] == "inventory.changed"
                ]
                assert [event["source_version"] for event in product_events] == [1, 2, 3]
                assert [event["source_version"] for event in inventory_events] == [1, 2, 3]
                assert product_events[-1]["payload"]["price_minor"] == 620000
                assert inventory_events[-1]["payload"]["stock_qty"] == 5
        finally:
            if kafka_stopped:
                try:
                    await asyncio.to_thread(_teststack, "start-kafka")
                except Exception:
                    pass
            if consumer is not None:
                await _stop_quietly(consumer)
            if resumed_producer is not None:
                await _stop_quietly(resumed_producer)
            await _stop_quietly(producer)
            await pub_engine.dispose()

    _run(scenario())
