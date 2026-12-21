from __future__ import annotations

import asyncio
import os
import secrets
import subprocess
import sys
from pathlib import Path

import asyncpg
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.iam import (
    TenantContextError,
    TenantGuard,
    add_member,
    apply_tenant_context,
    build_tenant_context,
    list_current_members,
    list_current_tenant,
)

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
ADMIN = "cm_admin"
MIGRATOR = "cm_migrator"
APP_USER = "cm_app"


def _head_revision() -> str:
    script = ScriptDirectory.from_config(Config(str(ROOT / "backend" / "alembic.ini")))
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single alembic head, got {heads}"
    return heads[0]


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
        [sys.executable, "-m", "alembic", "-c", str(ROOT / "backend" / "alembic.ini"), "upgrade", "head"],
        cwd=ROOT,
        env=process_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, (completed.stdout + completed.stderr)[-1200:]


async def _admin_connect(env: dict[str, str], database: str) -> asyncpg.Connection:
    return await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=ADMIN,
        password=env["PG_ADMIN_PASSWORD"],
        database=database,
        timeout=5,
    )


async def _app_connect(env: dict[str, str], database: str) -> asyncpg.Connection:
    return await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=APP_USER,
        password=env["PG_APP_PASSWORD"],
        database=database,
        timeout=5,
    )


def _app_engine(env: dict[str, str], db_name: str):
    url = URL.create(
        "postgresql+asyncpg",
        username=APP_USER,
        password=env["PG_APP_PASSWORD"],
        host=HOST,
        port=PORT,
        database=db_name,
    )
    return create_async_engine(url, pool_size=2, max_overflow=0)


async def _prepare_database(env: dict[str, str], db_name: str) -> dict[str, str]:
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f'CREATE DATABASE "{db_name}" OWNER {MIGRATOR}')
        await admin.execute(
            f'GRANT CONNECT, TEMPORARY ON DATABASE "{db_name}" TO {APP_USER}'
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
                    "INSERT INTO iam.users (email, display_name) VALUES ('alice@example.test', 'Alice') RETURNING id"
                )
            )
            bob = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name) VALUES ('bob@example.test', 'Bob') RETURNING id"
                )
            )
            carol = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name) VALUES ('carol@example.test', 'Carol') RETURNING id"
                )
            )
            erin = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name) VALUES ('erin@example.test', 'Erin') RETURNING id"
                )
            )
            await admin.execute(
                "INSERT INTO iam.memberships (tenant_id, user_id, role) VALUES ($1, $2, 'consumer')",
                tenant_a,
                alice,
            )
            await admin.execute(
                "INSERT INTO iam.memberships (tenant_id, user_id, role) VALUES ($1, $2, 'operator')",
                tenant_a,
                erin,
            )
            await admin.execute(
                "INSERT INTO iam.memberships (tenant_id, user_id, role) VALUES ($1, $2, 'consumer')",
                tenant_b,
                bob,
            )
    finally:
        await admin.close()
    return {
        "db_name": db_name,
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "alice": alice,
        "bob": bob,
        "carol": carol,
        "erin": erin,
        "env": env,
    }


async def _drop_database(env: dict[str, str], db_name: str) -> None:
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
    finally:
        await admin.close()


@pytest.fixture
def m1_db(isolated_test_env: dict[str, str]) -> dict:
    db_name = f"cmh_m101_{secrets.token_hex(4)}"
    data = asyncio.run(_prepare_database(isolated_test_env, db_name))
    try:
        yield data
    finally:
        asyncio.run(_drop_database(isolated_test_env, db_name))


def test_migration_head_and_rls_flags(m1_db):
    async def scenario():
        conn = await _admin_connect(m1_db["env"], m1_db["db_name"])
        try:
            version = await conn.fetchval(
                "SELECT version_num FROM commerce.alembic_version"
            )
            rows = await conn.fetch(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'iam' AND c.relkind = 'r' ORDER BY c.relname"
            )
            return version, {row["relname"]: (row["relrowsecurity"], row["relforcerowsecurity"]) for row in rows}
        finally:
            await conn.close()

    version, flags = asyncio.run(scenario())

    assert version == _head_revision()
    assert set(flags) == {
        "auth_sessions",
        "memberships",
        "refresh_tokens",
        "security_events",
        "tenants",
        "users",
    }
    assert flags["tenants"] == (True, True)
    assert flags["memberships"] == (True, True)
    assert flags["users"] == (True, True)
    assert flags["security_events"] == (False, False)
    # Auth session tables are global authentication infrastructure (no raw tokens).
    assert flags["auth_sessions"] == (False, False)
    assert flags["refresh_tokens"] == (False, False)


def test_missing_context_hides_rows_and_blocks_writes(m1_db):
    async def scenario():
        app = await _app_connect(m1_db["env"], m1_db["db_name"])
        admin = await _admin_connect(m1_db["env"], m1_db["db_name"])
        try:
            counts = [
                await app.fetchval("SELECT count(*) FROM iam.tenants"),
                await app.fetchval("SELECT count(*) FROM iam.memberships"),
                await app.fetchval("SELECT count(*) FROM iam.users"),
            ]
            write_sqlstate = None
            try:
                await app.execute(
                    "INSERT INTO iam.memberships (tenant_id, user_id, role) "
                    "VALUES ($1, $2, 'consumer')",
                    m1_db["tenant_a"],
                    m1_db["carol"],
                )
            except asyncpg.PostgresError as exc:
                write_sqlstate = exc.sqlstate
            carol_rows = await admin.fetchval(
                "SELECT count(*) FROM iam.memberships WHERE user_id = $1",
                m1_db["carol"],
            )
            audit_sqlstate = None
            try:
                await app.fetchval("SELECT count(*) FROM iam.security_events")
            except asyncpg.PostgresError as exc:
                audit_sqlstate = exc.sqlstate
            return counts, write_sqlstate, carol_rows, audit_sqlstate
        finally:
            await app.close()
            await admin.close()

    counts, write_sqlstate, carol_rows, audit_sqlstate = asyncio.run(scenario())

    assert counts == [0, 0, 0]
    assert write_sqlstate == "42501"
    assert carol_rows == 0
    assert audit_sqlstate == "42501"


def test_tenant_guard_rejects_missing_or_invalid_context_and_records_events(m1_db):
    async def scenario():
        engine = _app_engine(m1_db["env"], m1_db["db_name"])
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        guard = TenantGuard(session_factory)
        raised: list[tuple[str, str | None]] = []
        try:
            for tenant_id, user_id, request_id in (
                (None, None, "req-missing-ctx"),
                ("not-a-uuid", m1_db["alice"], "req-invalid-ctx"),
            ):
                try:
                    await guard.require_context(
                        tenant_id, user_id=user_id, request_id=request_id
                    )
                except TenantContextError as exc:
                    raised.append((exc.code, exc.request_id))
            admin = await _admin_connect(m1_db["env"], m1_db["db_name"])
            try:
                events = [
                    dict(row)
                    for row in await admin.fetch(
                        "SELECT event_type, reason, request_id, tenant_id, actor_user_id "
                        "FROM iam.security_events ORDER BY id"
                    )
                ]
            finally:
                await admin.close()
            return raised, events
        finally:
            await engine.dispose()

    raised, events = asyncio.run(scenario())

    assert raised == [
        ("TENANT_CONTEXT_MISSING", "req-missing-ctx"),
        ("TENANT_CONTEXT_INVALID", "req-invalid-ctx"),
    ]
    assert len(events) == 2
    assert events[0]["event_type"] == "tenant_context_rejected"
    assert events[0]["reason"] == "TENANT_CONTEXT_MISSING"
    assert events[0]["request_id"] == "req-missing-ctx"
    assert events[0]["tenant_id"] is None
    assert events[0]["actor_user_id"] is None
    assert events[1]["event_type"] == "tenant_context_rejected"
    assert events[1]["reason"] == "TENANT_CONTEXT_INVALID"
    assert events[1]["request_id"] == "req-invalid-ctx"
    assert str(events[1]["actor_user_id"]) == m1_db["alice"]


def test_same_connection_alternates_between_two_tenants(m1_db):
    async def snapshot(conn):
        tenants = [
            str(value)
            for value in (
                await conn.execute(text("SELECT id FROM iam.tenants ORDER BY id"))
            ).scalars().all()
        ]
        members = [
            str(value)
            for value in (
                await conn.execute(
                    text("SELECT user_id FROM iam.memberships ORDER BY user_id")
                )
            ).scalars().all()
        ]
        emails = list(
            (
                await conn.execute(text("SELECT email FROM iam.users ORDER BY email"))
            ).scalars().all()
        )
        return tenants, members, emails

    async def scenario():
        engine = _app_engine(m1_db["env"], m1_db["db_name"])
        try:
            async with engine.connect() as conn:
                async with conn.begin():
                    await apply_tenant_context(
                        conn,
                        build_tenant_context(
                            m1_db["tenant_a"],
                            user_id=m1_db["alice"],
                            request_id="req-a",
                        ),
                    )
                    pid_a = await conn.scalar(text("SELECT pg_backend_pid()"))
                    snapshot_a = await snapshot(conn)

                async with conn.begin():
                    leaked_count = await conn.scalar(
                        text("SELECT count(*) FROM iam.tenants")
                    )
                    await apply_tenant_context(
                        conn,
                        build_tenant_context(
                            m1_db["tenant_b"],
                            user_id=m1_db["bob"],
                            request_id="req-b",
                        ),
                    )
                    pid_b = await conn.scalar(text("SELECT pg_backend_pid()"))
                    snapshot_b = await snapshot(conn)

                async with conn.begin():
                    await apply_tenant_context(
                        conn,
                        build_tenant_context(
                            m1_db["tenant_a"],
                            user_id=m1_db["alice"],
                            request_id="req-a2",
                        ),
                    )
                    pid_c = await conn.scalar(text("SELECT pg_backend_pid()"))
                    snapshot_c = await snapshot(conn)
            return pid_a, pid_b, pid_c, leaked_count, snapshot_a, snapshot_b, snapshot_c
        finally:
            await engine.dispose()

    pid_a, pid_b, pid_c, leaked_count, snapshot_a, snapshot_b, snapshot_c = asyncio.run(
        scenario()
    )

    assert pid_a == pid_b == pid_c
    assert leaked_count == 0
    assert snapshot_a[0] == [m1_db["tenant_a"]]
    assert set(snapshot_a[1]) == {m1_db["alice"], m1_db["erin"]}
    assert snapshot_a[2] == ["alice@example.test", "erin@example.test"]
    assert snapshot_b[0] == [m1_db["tenant_b"]]
    assert snapshot_b[1] == [m1_db["bob"]]
    assert snapshot_b[2] == ["bob@example.test"]
    assert snapshot_c == snapshot_a


def test_cross_tenant_writes_are_rejected_and_logged(m1_db):
    async def scenario():
        app = await _app_connect(m1_db["env"], m1_db["db_name"])
        admin = await _admin_connect(m1_db["env"], m1_db["db_name"])
        try:
            async with app.transaction():
                await app.execute(
                    "SELECT set_config('app.tenant_id', $1, true)", m1_db["tenant_a"]
                )
                update_status = await app.execute(
                    "UPDATE iam.tenants SET name = '被篡改' WHERE id = $1",
                    m1_db["tenant_b"],
                )
                delete_status = await app.execute(
                    "DELETE FROM iam.memberships WHERE tenant_id = $1",
                    m1_db["tenant_b"],
                )
            name_b = await admin.fetchval(
                "SELECT name FROM iam.tenants WHERE id = $1", m1_db["tenant_b"]
            )
            bob_rows = await admin.fetchval(
                "SELECT count(*) FROM iam.memberships WHERE tenant_id = $1 AND user_id = $2",
                m1_db["tenant_b"],
                m1_db["bob"],
            )

            insert_sqlstate = None
            try:
                async with app.transaction():
                    await app.execute(
                        "SELECT set_config('app.tenant_id', $1, true)", m1_db["tenant_a"]
                    )
                    await app.execute(
                        "INSERT INTO iam.memberships (tenant_id, user_id, role) "
                        "VALUES ($1, $2, 'consumer')",
                        m1_db["tenant_b"],
                        m1_db["carol"],
                    )
            except asyncpg.PostgresError as exc:
                insert_sqlstate = exc.sqlstate
            carol_rows_after_reject = await admin.fetchval(
                "SELECT count(*) FROM iam.memberships WHERE user_id = $1",
                m1_db["carol"],
            )
        finally:
            await app.close()
            await admin.close()

        engine = _app_engine(m1_db["env"], m1_db["db_name"])
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        guard = TenantGuard(session_factory)
        try:
            async with engine.begin() as conn:
                await apply_tenant_context(
                    conn,
                    build_tenant_context(
                        m1_db["tenant_a"],
                        user_id=m1_db["alice"],
                        request_id="req-add-carol",
                    ),
                )
                await add_member(conn, user_id=m1_db["carol"], role="support")
            await guard.record_write_rejected(
                tenant_id=m1_db["tenant_b"],
                user_id=m1_db["alice"],
                request_id="req-cross-write",
            )
            async with engine.connect() as conn:
                async with conn.begin():
                    await apply_tenant_context(
                        conn, build_tenant_context(m1_db["tenant_a"])
                    )
                    visible_emails = list(
                        (
                            await conn.execute(
                                text("SELECT email FROM iam.users ORDER BY email")
                            )
                        ).scalars().all()
                    )
        finally:
            await engine.dispose()

        admin = await _admin_connect(m1_db["env"], m1_db["db_name"])
        try:
            carol_role_a = await admin.fetchval(
                "SELECT role FROM iam.memberships WHERE tenant_id = $1 AND user_id = $2",
                m1_db["tenant_a"],
                m1_db["carol"],
            )
            events = [
                dict(row)
                for row in await admin.fetch(
                    "SELECT event_type, reason, request_id, tenant_id, actor_user_id "
                    "FROM iam.security_events ORDER BY id"
                )
            ]
        finally:
            await admin.close()

        return {
            "update_status": update_status,
            "delete_status": delete_status,
            "name_b": name_b,
            "bob_rows": bob_rows,
            "insert_sqlstate": insert_sqlstate,
            "carol_rows_after_reject": carol_rows_after_reject,
            "carol_role_a": carol_role_a,
            "visible_emails": visible_emails,
            "events": events,
        }

    result = asyncio.run(scenario())

    assert result["update_status"] == "UPDATE 0"
    assert result["delete_status"] == "DELETE 0"
    assert result["name_b"] == "店铺 B"
    assert result["bob_rows"] == 1
    assert result["insert_sqlstate"] == "42501"
    assert result["carol_rows_after_reject"] == 0
    assert result["carol_role_a"] == "support"
    assert "carol@example.test" in result["visible_emails"]
    assert len(result["events"]) == 1
    event = result["events"][0]
    assert event["event_type"] == "tenant_write_rejected"
    assert event["reason"] == "cross_tenant_write_denied"
    assert event["request_id"] == "req-cross-write"
    assert str(event["tenant_id"]) == m1_db["tenant_b"]
    assert str(event["actor_user_id"]) == m1_db["alice"]


def test_repository_reads_follow_current_tenant_context(m1_db):
    async def scenario():
        engine = _app_engine(m1_db["env"], m1_db["db_name"])
        try:
            async with engine.connect() as conn:
                async with conn.begin():
                    await apply_tenant_context(
                        conn,
                        build_tenant_context(m1_db["tenant_a"], request_id="req-read-a"),
                    )
                    tenant_a = await list_current_tenant(conn)
                    members_a = await list_current_members(conn)
                async with conn.begin():
                    await apply_tenant_context(
                        conn,
                        build_tenant_context(m1_db["tenant_b"], request_id="req-read-b"),
                    )
                    tenant_b = await list_current_tenant(conn)
                    members_b = await list_current_members(conn)
                async with conn.begin():
                    missing_code = None
                    try:
                        await list_current_tenant(conn)
                    except TenantContextError as exc:
                        missing_code = exc.code
            return tenant_a, members_a, tenant_b, members_b, missing_code
        finally:
            await engine.dispose()

    tenant_a, members_a, tenant_b, members_b, missing_code = asyncio.run(scenario())

    assert tenant_a is not None
    assert str(tenant_a["id"]) == m1_db["tenant_a"]
    assert tenant_a["slug"] == "shop-a"
    assert [member["email"] for member in members_a] == [
        "alice@example.test",
        "erin@example.test",
    ]
    assert {member["role"] for member in members_a} == {"consumer", "operator"}
    assert tenant_b is not None
    assert str(tenant_b["id"]) == m1_db["tenant_b"]
    assert tenant_b["slug"] == "shop-b"
    assert [member["email"] for member in members_b] == ["bob@example.test"]
    assert missing_code == "TENANT_CONTEXT_MISSING"


def test_fault_f17_normal_injection_recovery(m1_db):
    """F17: missing tenant context or cross-tenant write stops and is audited."""

    async def scenario():
        engine = _app_engine(m1_db["env"], m1_db["db_name"])
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        guard = TenantGuard(session_factory)
        admin = await _admin_connect(m1_db["env"], m1_db["db_name"])
        try:
            # Phase 1: normal baseline within tenant A.
            async with engine.begin() as conn:
                await apply_tenant_context(
                    conn,
                    build_tenant_context(
                        m1_db["tenant_a"],
                        user_id=m1_db["alice"],
                        request_id="f17-normal",
                    ),
                )
                normal_tenant = await list_current_tenant(conn)
                normal_members = await list_current_members(conn)
            baseline_events = await admin.fetchval(
                "SELECT count(*) FROM iam.security_events"
            )

            # Phase 2: inject missing context and a cross-tenant membership write.
            missing_code = None
            try:
                await guard.require_context(None, request_id="f17-inject-missing")
            except TenantContextError as exc:
                missing_code = exc.code

            cross_sqlstate = None
            try:
                async with engine.begin() as conn:
                    await apply_tenant_context(
                        conn,
                        build_tenant_context(
                            m1_db["tenant_a"],
                            user_id=m1_db["alice"],
                            request_id="f17-inject-write",
                        ),
                    )
                    await conn.execute(
                        text(
                            "INSERT INTO iam.memberships (tenant_id, user_id, role) "
                            "VALUES (:tenant_id, :user_id, 'consumer')"
                        ),
                        {
                            "tenant_id": m1_db["tenant_b"],
                            "user_id": m1_db["carol"],
                        },
                    )
            except DBAPIError as exc:
                cross_sqlstate = getattr(exc.orig, "sqlstate", None)

            await guard.record_write_rejected(
                tenant_id=m1_db["tenant_b"],
                user_id=m1_db["alice"],
                request_id="f17-inject-write",
            )
            tenant_b_name = await admin.fetchval(
                "SELECT name FROM iam.tenants WHERE id = $1", m1_db["tenant_b"]
            )
            carol_memberships = await admin.fetchval(
                "SELECT count(*) FROM iam.memberships WHERE user_id = $1",
                m1_db["carol"],
            )
            injected_events = [
                dict(row)
                for row in await admin.fetch(
                    "SELECT event_type, reason, request_id, tenant_id, actor_user_id "
                    "FROM iam.security_events ORDER BY id"
                )
            ]

            # Phase 3: recovery — normal scoped reads still work for both tenants,
            # data is unchanged and both security events remain recorded.
            async with engine.begin() as conn:
                await apply_tenant_context(
                    conn,
                    build_tenant_context(
                        m1_db["tenant_a"],
                        user_id=m1_db["alice"],
                        request_id="f17-recover-a",
                    ),
                )
                recovered_a = await list_current_tenant(conn)
                recovered_members_a = await list_current_members(conn)
            async with engine.begin() as conn:
                await apply_tenant_context(
                    conn,
                    build_tenant_context(
                        m1_db["tenant_b"],
                        user_id=m1_db["bob"],
                        request_id="f17-recover-b",
                    ),
                )
                recovered_b = await list_current_tenant(conn)
                recovered_members_b = await list_current_members(conn)
            final_event_count = await admin.fetchval(
                "SELECT count(*) FROM iam.security_events"
            )
            return {
                "normal_tenant": normal_tenant,
                "normal_members": normal_members,
                "baseline_events": baseline_events,
                "missing_code": missing_code,
                "cross_sqlstate": cross_sqlstate,
                "tenant_b_name": tenant_b_name,
                "carol_memberships": carol_memberships,
                "injected_events": injected_events,
                "recovered_a": recovered_a,
                "recovered_members_a": recovered_members_a,
                "recovered_b": recovered_b,
                "recovered_members_b": recovered_members_b,
                "final_event_count": final_event_count,
            }
        finally:
            await engine.dispose()
            await admin.close()

    result = asyncio.run(scenario())

    assert result["normal_tenant"] is not None
    assert result["normal_tenant"]["slug"] == "shop-a"
    assert [m["email"] for m in result["normal_members"]] == [
        "alice@example.test",
        "erin@example.test",
    ]
    assert result["baseline_events"] == 0
    assert result["missing_code"] == "TENANT_CONTEXT_MISSING"
    assert result["cross_sqlstate"] == "42501"
    assert result["tenant_b_name"] == "店铺 B"
    assert result["carol_memberships"] == 0

    assert len(result["injected_events"]) == 2
    first, second = result["injected_events"]
    assert first["event_type"] == "tenant_context_rejected"
    assert first["reason"] == "TENANT_CONTEXT_MISSING"
    assert first["request_id"] == "f17-inject-missing"
    assert second["event_type"] == "tenant_write_rejected"
    assert second["reason"] == "cross_tenant_write_denied"
    assert second["request_id"] == "f17-inject-write"
    assert str(second["tenant_id"]) == m1_db["tenant_b"]
    assert str(second["actor_user_id"]) == m1_db["alice"]

    assert result["recovered_a"] is not None
    assert result["recovered_a"]["slug"] == "shop-a"
    assert [m["email"] for m in result["recovered_members_a"]] == [
        "alice@example.test",
        "erin@example.test",
    ]
    assert result["recovered_b"] is not None
    assert result["recovered_b"]["slug"] == "shop-b"
    assert [m["email"] for m in result["recovered_members_b"]] == [
        "bob@example.test"
    ]
    assert result["final_event_count"] == 2
