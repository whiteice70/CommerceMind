from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import subprocess
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import TypedDict
from uuid import UUID

import asyncpg
import psycopg
import pytest
from langgraph.graph import END, START, StateGraph
from psycopg_pool import PoolTimeout
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import create_async_engine

from app.agent import (
    CheckpointAccessDeniedError,
    CrossTenantThreadError,
    MissingTenantContextError,
    REGISTRY_TABLE,
    REQUIRED_SAVER_TABLES,
    REQUIRED_TABLES,
    build_thread_key,
    migrate_checkpoint,
    open_checkpoint_runtime,
)
from app.core.config import Settings
from app.iam import hash_password
from app.iam.audit import record_security_event

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
ADMIN = "cm_admin"
BUSINESS_APP = "cm_app"
BUSINESS_MIGRATOR = "cm_migrator"
TENANT_A = "11111111-1111-4111-8111-111111111111"
TENANT_B = "22222222-2222-4222-8222-222222222222"


def _run(coro):
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(coro)


def _ident(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name or ""):
        raise ValueError("unsafe SQL identifier in test fixture")
    return f'"{name}"'


def _checkpoint_settings(env: dict[str, str], db_name: str) -> Settings:
    return Settings(
        checkpoint_db_host=HOST,
        checkpoint_db_port=PORT,
        checkpoint_db=db_name,
        checkpoint_db_user=env["CHECKPOINT_APP_USER"],
        checkpoint_app_password=env["CHECKPOINT_APP_PASSWORD"],
        checkpoint_migrator_user=env["CHECKPOINT_MIGRATOR_USER"],
        checkpoint_migrator_password=env["CHECKPOINT_MIGRATOR_PASSWORD"],
        checkpoint_pool_min_size=1,
        checkpoint_pool_max_size=4,
        checkpoint_pool_timeout_sec=2.0,
        checkpoint_connect_timeout_sec=5,
    )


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


async def _prepare_checkpoint_database(env: dict[str, str], db_name: str) -> None:
    migrator = env["CHECKPOINT_MIGRATOR_USER"]
    app = env["CHECKPOINT_APP_USER"]
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(
            f"CREATE DATABASE {_ident(db_name)} OWNER {_ident(migrator)}"
        )
        await admin.execute(
            f"REVOKE ALL ON DATABASE {_ident(db_name)} FROM PUBLIC"
        )
        await admin.execute(
            f"GRANT CONNECT, TEMPORARY ON DATABASE {_ident(db_name)} "
            f"TO {_ident(migrator)}, {_ident(app)}"
        )
    finally:
        await admin.close()
    admin = await _admin_connect(env, db_name)
    try:
        await admin.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
        await admin.execute(
            f"GRANT CREATE ON SCHEMA public TO {_ident(migrator)}"
        )
        await admin.execute(f"GRANT USAGE ON SCHEMA public TO {_ident(app)}")
        await admin.execute(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {_ident(migrator)} IN SCHEMA public "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {_ident(app)}"
        )
        await admin.execute(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {_ident(migrator)} IN SCHEMA public "
            f"GRANT USAGE, SELECT ON SEQUENCES TO {_ident(app)}"
        )
        await admin.execute(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {_ident(migrator)} IN SCHEMA public "
            f"GRANT EXECUTE ON FUNCTIONS TO {_ident(app)}"
        )
    finally:
        await admin.close()


async def _checkpoint_scoped_count(pool, scoped_thread_id: str) -> dict[str, int]:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            "SELECT "
            "(SELECT count(*) FROM public.checkpoints WHERE thread_id = %s) AS checkpoints, "
            "(SELECT count(*) FROM public.checkpoint_blobs WHERE thread_id = %s) AS blobs, "
            "(SELECT count(*) FROM public.checkpoint_writes WHERE thread_id = %s) AS writes",
            (scoped_thread_id, scoped_thread_id, scoped_thread_id),
        )
        row = await cursor.fetchone()
    assert row is not None
    return {key: int(row[key]) for key in ("checkpoints", "blobs", "writes")}


class _FixedState(TypedDict, total=False):
    budget_minor: int
    memory_min_gb: int
    steps: int


def _apply_fixed_step(state: _FixedState) -> dict[str, int]:
    return {"steps": int(state.get("steps", 0)) + 1}


def _build_fixed_graph(checkpointer):
    builder = StateGraph(_FixedState)
    builder.add_node("apply", _apply_fixed_step)
    builder.add_edge(START, "apply")
    builder.add_edge("apply", END)
    return builder.compile(checkpointer=checkpointer)


@pytest.fixture
def checkpoint_db(isolated_test_env: dict[str, str]) -> dict:
    db_name = f"cmh_cp_{secrets.token_hex(4)}"
    _run(_prepare_checkpoint_database(isolated_test_env, db_name))
    try:
        yield {
            "env": isolated_test_env,
            "db_name": db_name,
            "settings": _checkpoint_settings(isolated_test_env, db_name),
        }
    finally:
        _run(_drop_database(isolated_test_env, db_name))


def _run_alembic(env: dict[str, str], db_name: str) -> None:
    process_env = os.environ.copy()
    for key in ("DATABASE_URL", "ALEMBIC_DATABASE_URL"):
        process_env.pop(key, None)
    process_env.update(
        {
            "PG_HOST": HOST,
            "PG_PORT": str(PORT),
            "POSTGRES_DB": db_name,
            "PG_MIGRATOR_USER": BUSINESS_MIGRATOR,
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
    assert completed.returncode == 0, (completed.stdout + completed.stderr)[-1200:]


async def _prepare_business_database(env: dict[str, str], db_name: str) -> dict:
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(
            f"CREATE DATABASE {_ident(db_name)} OWNER {_ident(BUSINESS_MIGRATOR)}"
        )
        await admin.execute(
            f"GRANT CONNECT, TEMPORARY ON DATABASE {_ident(db_name)} "
            f"TO {_ident(BUSINESS_APP)}"
        )
    finally:
        await admin.close()
    migrator = await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=BUSINESS_MIGRATOR,
        password=env["PG_MIGRATOR_PASSWORD"],
        database=db_name,
        timeout=5,
    )
    try:
        await migrator.execute(
            f"CREATE SCHEMA commerce AUTHORIZATION {BUSINESS_MIGRATOR}"
        )
        await migrator.execute(
            f"GRANT USAGE ON SCHEMA commerce TO {BUSINESS_APP}"
        )
    finally:
        await migrator.close()
    _run_alembic(env, db_name)

    admin = await _admin_connect(env, db_name)
    try:
        async with admin.transaction():
            tenant_a = str(
                await admin.fetchval(
                    "INSERT INTO iam.tenants (slug, name) VALUES ('shop-a', '店铺 A') RETURNING id"
                )
            )
            tenant_b = str(
                await admin.fetchval(
                    "INSERT INTO iam.tenants (slug, name) VALUES ('shop-b', '店铺 B') RETURNING id"
                )
            )
            alice = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name, password_hash) "
                    "VALUES ('alice@example.test', 'Alice', $1) RETURNING id",
                    hash_password("alice-checkpoint-password", rounds=4),
                )
            )
            bob = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name, password_hash) "
                    "VALUES ('bob@example.test', 'Bob', $1) RETURNING id",
                    hash_password("bob-checkpoint-password", rounds=4),
                )
            )
    finally:
        await admin.close()
    return {
        "env": env,
        "db_name": db_name,
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "alice": alice,
        "bob": bob,
    }


@pytest.fixture
def business_db(isolated_test_env: dict[str, str]) -> dict:
    db_name = f"cmh_m104b_{secrets.token_hex(4)}"
    data = _run(_prepare_business_database(isolated_test_env, db_name))
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


def test_migration_from_zero_grants_runtime_dml_without_ddl_and_is_idempotent(checkpoint_db):
    env = checkpoint_db["env"]
    db_name = checkpoint_db["db_name"]
    settings = checkpoint_db["settings"]

    async def inspect_before():
        connection = await asyncpg.connect(
            host=HOST,
            port=PORT,
            user=env["CHECKPOINT_APP_USER"],
            password=env["CHECKPOINT_APP_PASSWORD"],
            database=db_name,
            timeout=5,
        )
        try:
            assert await connection.fetchval("SELECT to_regclass('public.checkpoints')") is None
            assert await connection.fetchval("SELECT to_regclass('public.cm_thread_owners')") is None
            with pytest.raises(asyncpg.PostgresError) as excinfo:
                await connection.execute("CREATE TABLE public.runtime_ddl (id int)")
            assert excinfo.value.sqlstate == "42501"
        finally:
            await connection.close()

    _run(inspect_before())

    migration = _run(migrate_checkpoint(settings))
    assert migration.database == db_name
    assert set(REQUIRED_TABLES) <= set(migration.tables)
    assert REGISTRY_TABLE in migration.tables
    assert migration.schema_version >= 0
    assert migration.app_role_can_connect is True
    assert migration.app_role_has_dml is True
    assert migration.app_role_has_ddl is False
    assert migration.tables == tuple(sorted(migration.tables))

    async def inspect_after_first_migration():
        runtime = await open_checkpoint_runtime(settings)
        try:
            async with runtime.pool.connection() as connection:
                assert connection.autocommit is True
                cursor = await connection.execute(
                    "SELECT current_user AS current_user, current_database() AS database, "
                    "1 AS probe"
                )
                row = await cursor.fetchone()
                assert isinstance(row, dict)
                assert row["current_user"] == env["CHECKPOINT_APP_USER"]
                assert row["database"] == db_name
                assert row["probe"] == 1
                never_ddl = [
                    "CREATE TABLE public.runtime_ddl_denied (id int)",
                    "ALTER TABLE public.checkpoints ADD COLUMN evil text",
                    "DROP TABLE public.cm_thread_owners",
                    "CREATE SCHEMA runtime_denied",
                    "CREATE INDEX runtime_idx ON public.checkpoints (thread_id)",
                    "INSERT INTO public.checkpoint_migrations (v) VALUES (99999)",
                    "UPDATE public.cm_thread_owners SET tenant_id = tenant_id",
                    "DELETE FROM public.cm_thread_owners",
                ]
                for statement in never_ddl:
                    with pytest.raises(psycopg.Error) as excinfo:
                        await connection.execute(statement)
                    assert excinfo.value.sqlstate == "42501", statement
            wrapper = runtime.wrap(_build_fixed_graph(runtime.saver))
            saved = await wrapper.ainvoke(
                {"budget_minor": 600000, "steps": 0},
                tenant_id=TENANT_A,
                thread_id="conv-migration-1",
            )
            assert saved == {"budget_minor": 600000, "steps": 1}
        finally:
            await runtime.aclose()

    _run(inspect_after_first_migration())

    async def owner_check():
        connection = await _admin_connect(env, db_name)
        try:
            rows = await connection.fetch(
                "SELECT tablename, tableowner FROM pg_tables "
                "WHERE schemaname = 'public' ORDER BY tablename"
            )
        finally:
            await connection.close()
        return {row["tablename"]: row["tableowner"] for row in rows}

    owners = _run(owner_check())
    for table in REQUIRED_TABLES:
        assert owners[table] == env["CHECKPOINT_MIGRATOR_USER"]

    second = _run(migrate_checkpoint(settings))
    assert second.schema_version == migration.schema_version
    assert second.tables == migration.tables
    assert second.app_role_has_ddl is False

    async def read_after_second_migration():
        runtime = await open_checkpoint_runtime(settings)
        try:
            wrapper = runtime.wrap(_build_fixed_graph(runtime.saver))
            snapshot = await wrapper.aget_state(
                tenant_id=TENANT_A, thread_id="conv-migration-1"
            )
            assert dict(snapshot.values) == {"budget_minor": 600000, "steps": 1}
            return snapshot.config["configurable"]["checkpoint_id"]
        finally:
            await runtime.aclose()

    checkpoint_id = _run(read_after_second_migration())
    assert isinstance(checkpoint_id, str) and checkpoint_id


def test_pool_is_bounded_four_with_autocommit_dict_rows_and_recovers_after_saturation(
    checkpoint_db,
):
    settings = checkpoint_db["settings"]

    async def scenario():
        runtime = await open_checkpoint_runtime(settings, verify=False)
        try:
            stats = runtime.pool.get_stats()
            assert stats["pool_min"] == 1
            assert stats["pool_max"] == 4
            assert stats["pool_size"] >= 1
            async with AsyncExitStack() as stack:
                for _ in range(4):
                    await stack.enter_async_context(runtime.pool.connection(timeout=2.0))
                assert runtime.pool.get_stats()["pool_size"] == 4
                assert runtime.pool.get_stats()["pool_available"] == 0
                with pytest.raises(PoolTimeout):
                    async with runtime.pool.connection(timeout=0.2):
                        pass
            async with runtime.pool.connection(timeout=1.0) as connection:
                assert connection.autocommit is True
                cursor = await connection.execute("SELECT 7 AS value")
                row = await cursor.fetchone()
                assert isinstance(row, dict)
                assert row == {"value": 7}
            assert runtime.pool.get_stats()["pool_available"] == 4
        finally:
            await runtime.aclose()

    _run(scenario())


def test_fixed_graph_survives_restart_and_reads_back_same_tenant_thread(checkpoint_db):
    settings = checkpoint_db["settings"]
    _run(migrate_checkpoint(settings))
    scoped = build_thread_key(TENANT_A, "conv-fixed-0001").scoped_thread_id

    async def first_process():
        runtime = await open_checkpoint_runtime(settings)
        try:
            wrapper = runtime.wrap(_build_fixed_graph(runtime.saver))
            result = await wrapper.ainvoke(
                {"budget_minor": 600000, "memory_min_gb": 16, "steps": 0},
                tenant_id=TENANT_A,
                thread_id="conv-fixed-0001",
                request_id="req-fixed-1",
            )
            assert result == {
                "budget_minor": 600000,
                "memory_min_gb": 16,
                "steps": 1,
            }
            snapshot = await wrapper.aget_state(
                tenant_id=TENANT_A, thread_id="conv-fixed-0001"
            )
            assert dict(snapshot.values) == result
            return snapshot.config["configurable"]["checkpoint_id"]
        finally:
            await runtime.aclose()

    checkpoint_id_before = _run(first_process())

    async def second_process():
        runtime = await open_checkpoint_runtime(settings, verify=True)
        try:
            wrapper = runtime.wrap(_build_fixed_graph(runtime.saver))
            snapshot = await wrapper.aget_state(
                tenant_id=TENANT_A, thread_id="conv-fixed-0001"
            )
            assert dict(snapshot.values) == {
                "budget_minor": 600000,
                "memory_min_gb": 16,
                "steps": 1,
            }
            assert (
                snapshot.config["configurable"]["checkpoint_id"]
                == checkpoint_id_before
            )
            followup = await wrapper.ainvoke(
                {"memory_min_gb": 32},
                tenant_id=TENANT_A,
                thread_id="conv-fixed-0001",
            )
            assert followup == {
                "budget_minor": 600000,
                "memory_min_gb": 32,
                "steps": 2,
            }
            async with runtime.pool.connection() as connection:
                cursor = await connection.execute(
                    "SELECT count(*) AS c FROM public.checkpoints "
                    "WHERE thread_id = %s",
                    ("conv-fixed-0001",),
                )
                raw_rows = await cursor.fetchone()
                cursor = await connection.execute(
                    "SELECT tenant_id::text AS tenant_id FROM public.cm_thread_owners "
                    "WHERE thread_id = %s",
                    ("conv-fixed-0001",),
                )
                owner = await cursor.fetchone()
            assert raw_rows["c"] == 0
            assert owner["tenant_id"] == TENANT_A
            return dict(followup)
        finally:
            await runtime.aclose()

    followup = _run(second_process())
    assert followup["steps"] == 2

    async def third_process():
        runtime = await open_checkpoint_runtime(settings)
        try:
            wrapper = runtime.wrap(_build_fixed_graph(runtime.saver))
            snapshot = await wrapper.aget_state(
                tenant_id=TENANT_A, thread_id="conv-fixed-0001"
            )
            assert dict(snapshot.values) == {
                "budget_minor": 600000,
                "memory_min_gb": 32,
                "steps": 2,
            }
            async with runtime.pool.connection() as connection:
                cursor = await connection.execute(
                    "SELECT count(*) AS c FROM public.checkpoints "
                    "WHERE thread_id = %s",
                    ("conv-fixed-0001",),
                )
                assert (await cursor.fetchone())["c"] == 0
                cursor = await connection.execute(
                    "SELECT count(*) AS c FROM public.checkpoints "
                    "WHERE thread_id = %s",
                    (scoped,),
                )
                assert (await cursor.fetchone())["c"] >= 2
            return True
        finally:
            await runtime.aclose()

    assert _run(third_process())


def test_cross_tenant_and_missing_context_denied_and_security_events_recorded(
    checkpoint_db, business_db
):
    settings = checkpoint_db["settings"]
    env = checkpoint_db["env"]
    _run(migrate_checkpoint(settings))
    tenant_a = business_db["tenant_a"]
    tenant_b = business_db["tenant_b"]
    alice = business_db["alice"]
    bob = business_db["bob"]

    async def scenario():
        url = URL.create(
            "postgresql+asyncpg",
            username=BUSINESS_APP,
            password=env["PG_APP_PASSWORD"],
            host=HOST,
            port=PORT,
            database=business_db["db_name"],
        )
        business_engine = create_async_engine(url, pool_size=2, max_overflow=0)

        async def security_sink(
            *, event_type, reason, request_id, tenant_id, actor_user_id
        ):
            async with business_engine.begin() as connection:
                await record_security_event(
                    connection,
                    event_type=event_type,
                    reason=reason,
                    request_id=request_id,
                    tenant_id=tenant_id,
                    actor_user_id=actor_user_id,
                )

        runtime = await open_checkpoint_runtime(
            settings, security_events=security_sink
        )
        try:
            wrapper = runtime.wrap(_build_fixed_graph(runtime.saver))
            saved = await wrapper.ainvoke(
                {"budget_minor": 500000, "steps": 0},
                tenant_id=tenant_a,
                thread_id="shared-conv-1",
                actor_user_id=alice,
                request_id="req-a-1",
            )
            assert saved["steps"] == 1

            with pytest.raises(CrossTenantThreadError) as exc_info:
                await wrapper.ainvoke(
                    {"budget_minor": 999999},
                    tenant_id=tenant_b,
                    thread_id="shared-conv-1",
                    actor_user_id=bob,
                    request_id="req-b-1",
                )
            assert exc_info.value.code == "checkpoint_cross_tenant_denied"

            with pytest.raises(CrossTenantThreadError):
                await wrapper.aget_state(
                    tenant_id=tenant_b,
                    thread_id="shared-conv-1",
                    actor_user_id=bob,
                    request_id="req-b-2",
                )

            with pytest.raises(MissingTenantContextError):
                await wrapper.ainvoke(
                    {"budget_minor": 1},
                    tenant_id=None,
                    thread_id="missing-context-conv",
                    actor_user_id=bob,
                    request_id="req-missing-1",
                )

            with pytest.raises(MissingTenantContextError):
                await wrapper.aget_state(
                    tenant_id="not-a-uuid",
                    thread_id="missing-context-conv",
                    actor_user_id=bob,
                    request_id="req-missing-2",
                )

            with pytest.raises(CheckpointAccessDeniedError):
                await wrapper.ainvoke(
                    {"budget_minor": 1},
                    tenant_id=tenant_a,
                    thread_id="shared-conv-1",
                    config={"configurable": {"thread_id": "attacker-thread"}},
                )

            snapshot = await wrapper.aget_state(
                tenant_id=tenant_a, thread_id="shared-conv-1"
            )
            assert dict(snapshot.values) == {"budget_minor": 500000, "steps": 1}

            own_b = await wrapper.ainvoke(
                {"budget_minor": 300000},
                tenant_id=tenant_b,
                thread_id="tenant-b-own-conv",
                actor_user_id=bob,
                request_id="req-b-3",
            )
            assert own_b == {"budget_minor": 300000, "steps": 1}

            async with runtime.pool.connection() as connection:
                cursor = await connection.execute(
                    "SELECT count(*) AS c FROM public.checkpoints "
                    "WHERE thread_id = %s",
                    ("shared-conv-1",),
                )
                raw_count = (await cursor.fetchone())["c"]
                cursor = await connection.execute(
                    "SELECT thread_id, tenant_id::text AS tenant_id "
                    "FROM public.cm_thread_owners ORDER BY thread_id"
                )
                registry = {
                    row["thread_id"]: row["tenant_id"]
                    for row in await cursor.fetchall()
                }
            return raw_count, registry
        finally:
            await runtime.aclose()
            await business_engine.dispose()

    raw_count, registry = _run(scenario())
    assert raw_count == 0
    assert registry == {
        "shared-conv-1": tenant_a,
        "tenant-b-own-conv": tenant_b,
    }

    async def fetch_events():
        connection = await _admin_connect(env, business_db["db_name"])
        try:
            return await connection.fetch(
                "SELECT event_type, reason, request_id, tenant_id::text AS tenant_id, "
                "actor_user_id::text AS actor_user_id "
                "FROM iam.security_events ORDER BY id"
            )
        finally:
            await connection.close()

    events = _run(fetch_events())
    cross_events = [
        event for event in events if event["event_type"] == "checkpoint_cross_tenant_denied"
    ]
    missing_events = [
        event
        for event in events
        if event["event_type"] == "checkpoint_tenant_context_missing"
    ]
    assert len(cross_events) == 2
    for event in cross_events:
        assert event["reason"] == "thread_owner_mismatch"
        assert event["tenant_id"] == tenant_b
        assert event["actor_user_id"] == bob
        assert event["request_id"] in {"req-b-1", "req-b-2"}
    assert len(missing_events) == 2
    for event in missing_events:
        assert event["reason"] == "tenant_context_missing"
        assert event["tenant_id"] is None
        assert event["actor_user_id"] == bob
        assert event["request_id"] in {"req-missing-1", "req-missing-2"}


def test_fault_f13_checkpoint_write_failure_and_single_write_recovery(checkpoint_db):
    env = checkpoint_db["env"]
    settings = checkpoint_db["settings"]
    _run(migrate_checkpoint(settings))
    app_ident = _ident(env["CHECKPOINT_APP_USER"])
    scoped = build_thread_key(TENANT_A, "conv-f13-1").scoped_thread_id

    async def scenario():
        admin = await _admin_connect(env, checkpoint_db["db_name"])
        runtime = await open_checkpoint_runtime(settings)
        grants_revoked = False
        try:
            wrapper = runtime.wrap(_build_fixed_graph(runtime.saver))
            baseline = await wrapper.ainvoke(
                {"budget_minor": 100, "steps": 0},
                tenant_id=TENANT_A,
                thread_id="conv-f13-1",
            )
            assert baseline == {"budget_minor": 100, "steps": 1}
            state_before = await wrapper.aget_state(
                tenant_id=TENANT_A, thread_id="conv-f13-1"
            )
            assert dict(state_before.values) == {"budget_minor": 100, "steps": 1}
            checkpoint_before = state_before.config["configurable"]["checkpoint_id"]
            counts_before = await _checkpoint_scoped_count(runtime.pool, scoped)

            await admin.execute(
                f"REVOKE INSERT, UPDATE, DELETE ON TABLE public.checkpoints, "
                f"public.checkpoint_blobs, public.checkpoint_writes FROM {app_ident}"
            )
            grants_revoked = True

            failure = None
            try:
                await wrapper.ainvoke(
                    {"budget_minor": 999},
                    tenant_id=TENANT_A,
                    thread_id="conv-f13-1",
                )
            except Exception as exc:  # noqa: BLE001 - fault surface is verified below
                failure = exc
            assert failure is not None, "checkpoint write failure must surface"
            assert getattr(failure, "sqlstate", None) == "42501", type(failure).__name__

            state_after_failure = await wrapper.aget_state(
                tenant_id=TENANT_A, thread_id="conv-f13-1"
            )
            assert dict(state_after_failure.values) == {"budget_minor": 100, "steps": 1}
            assert (
                state_after_failure.config["configurable"]["checkpoint_id"]
                == checkpoint_before
            )
            assert (
                await _checkpoint_scoped_count(runtime.pool, scoped)
                == counts_before
            )

            with pytest.raises(Exception) as exc_info:
                await wrapper.ainvoke(
                    {"budget_minor": 777},
                    tenant_id=TENANT_A,
                    thread_id="conv-f13-1",
                )
            assert getattr(exc_info.value, "sqlstate", None) == "42501"
            assert dict(
                (await wrapper.aget_state(tenant_id=TENANT_A, thread_id="conv-f13-1")).values
            ) == {"budget_minor": 100, "steps": 1}

            awaited_close = runtime.aclose()
            await awaited_close
            runtime = None

            await admin.execute(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.checkpoints, "
                f"public.checkpoint_blobs, public.checkpoint_writes TO {app_ident}"
            )
            grants_revoked = False

            restarted = await open_checkpoint_runtime(settings, verify=True)
            try:
                wrapper = restarted.wrap(_build_fixed_graph(restarted.saver))
                recovered = await wrapper.ainvoke(
                    {"budget_minor": 250},
                    tenant_id=TENANT_A,
                    thread_id="conv-f13-1",
                )
                assert recovered == {"budget_minor": 250, "steps": 2}
                state_recovered = await wrapper.aget_state(
                    tenant_id=TENANT_A, thread_id="conv-f13-1"
                )
                assert dict(state_recovered.values) == {
                    "budget_minor": 250,
                    "steps": 2,
                }
                counts_recovered = await _checkpoint_scoped_count(
                    restarted.pool, scoped
                )
                return counts_before, counts_recovered
            finally:
                await restarted.aclose()
        finally:
            if grants_revoked:
                try:
                    await admin.execute(
                        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE "
                        f"public.checkpoints, public.checkpoint_blobs, "
                        f"public.checkpoint_writes TO {app_ident}"
                    )
                except Exception:
                    pass
            if runtime is not None:
                await runtime.aclose()
            await admin.close()

    counts_before, counts_recovered = _run(scenario())
    assert counts_recovered["checkpoints"] > counts_before["checkpoints"]


def test_cli_migration_is_independent_idempotent_and_redacts_secrets(checkpoint_db):
    env = checkpoint_db["env"]
    db_name = checkpoint_db["db_name"]
    script = ROOT / "scripts" / "migrate_checkpoint.py"

    base_env = os.environ.copy()
    for key in list(base_env):
        if key.startswith("CHECKPOINT_"):
            base_env.pop(key)
    base_env.update(
        {
            "CHECKPOINT_DB_HOST": HOST,
            "CHECKPOINT_DB_PORT": str(PORT),
            "CHECKPOINT_DB": db_name,
            "CHECKPOINT_DB_USER": env["CHECKPOINT_APP_USER"],
            "CHECKPOINT_APP_PASSWORD": env["CHECKPOINT_APP_PASSWORD"],
            "CHECKPOINT_MIGRATOR_USER": env["CHECKPOINT_MIGRATOR_USER"],
            "CHECKPOINT_MIGRATOR_PASSWORD": env["CHECKPOINT_MIGRATOR_PASSWORD"],
        }
    )

    first = subprocess.run(
        [sys.executable, str(script)],
        cwd=ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert first.returncode == 0, (first.stdout + first.stderr)[-1200:]
    summary = json.loads(first.stdout)
    assert set(REQUIRED_TABLES) <= set(summary["tables"])
    assert summary["schema_version"] >= 0
    assert summary["app_role_can_connect"] is True
    assert summary["app_role_has_dml"] is True
    assert summary["app_role_has_ddl"] is False
    assert summary["database"] == db_name

    second = subprocess.run(
        [sys.executable, str(script)],
        cwd=ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert second.returncode == 0, (second.stdout + second.stderr)[-1200:]
    second_summary = json.loads(second.stdout)
    assert second_summary["schema_version"] == summary["schema_version"]
    assert second_summary["tables"] == summary["tables"]

    conflict_env = base_env.copy()
    conflict_env["CHECKPOINT_DB_NAME"] = "cm_conflicting_legacy_name"
    conflict = subprocess.run(
        [sys.executable, str(script)],
        cwd=ROOT,
        env=conflict_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert conflict.returncode != 0
    assert "CHECKPOINT_DB conflicts with legacy CHECKPOINT_DB_NAME" in (
        conflict.stdout + conflict.stderr
    )

    combined = first.stdout + first.stderr + second.stdout + second.stderr + conflict.stdout + conflict.stderr
    assert env["CHECKPOINT_APP_PASSWORD"] not in combined
    assert env["CHECKPOINT_MIGRATOR_PASSWORD"] not in combined
