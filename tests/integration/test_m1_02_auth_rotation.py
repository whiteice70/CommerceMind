from __future__ import annotations

import asyncio
import os
import secrets
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.iam import (
    AccessTokenRevokedError,
    AuthService,
    InvalidRefreshTokenError,
    JwtTokenService,
    MembershipUnavailableError,
    RefreshTokenExpiredError,
    RefreshTokenReplayError,
    Role,
    hash_password,
    hash_refresh_token,
)

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
ADMIN = "cm_admin"
MIGRATOR = "cm_migrator"
APP_USER = "cm_app"

ALICE_PASSWORD = "alice-unit-password-01"
BOB_PASSWORD = "bob-unit-password-02"
ERIN_PASSWORD = "erin-unit-password-03"
CAROL_PASSWORD = "carol-unit-password-04"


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


async def _prepare_database(env: dict[str, str], db_name: str) -> dict:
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
                    "INSERT INTO iam.users (email, display_name, password_hash) "
                    "VALUES ('alice@example.test', 'Alice', $1) RETURNING id",
                    hash_password(ALICE_PASSWORD, rounds=4),
                )
            )
            bob = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name, password_hash) "
                    "VALUES ('bob@example.test', 'Bob', $1) RETURNING id",
                    hash_password(BOB_PASSWORD, rounds=4),
                )
            )
            erin = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name, password_hash) "
                    "VALUES ('erin@example.test', 'Erin', $1) RETURNING id",
                    hash_password(ERIN_PASSWORD, rounds=4),
                )
            )
            carol = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name, password_hash) "
                    "VALUES ('carol@example.test', 'Carol', $1) RETURNING id",
                    hash_password(CAROL_PASSWORD, rounds=4),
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
        "env": env,
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "alice": alice,
        "bob": bob,
        "carol": carol,
        "erin": erin,
    }


async def _drop_database(env: dict[str, str], db_name: str) -> None:
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
    finally:
        await admin.close()


@pytest.fixture
def auth_db(isolated_test_env: dict[str, str]) -> dict:
    db_name = f"cmh_m102_{secrets.token_hex(4)}"
    data = asyncio.run(_prepare_database(isolated_test_env, db_name))
    try:
        yield data
    finally:
        asyncio.run(_drop_database(isolated_test_env, db_name))


def _build_auth(
    data: dict,
    *,
    access_ttl: int = 900,
    refresh_ttl: int = 3600,
    clock=None,
):
    url = URL.create(
        "postgresql+asyncpg",
        username=APP_USER,
        password=data["env"]["PG_APP_PASSWORD"],
        host=HOST,
        port=PORT,
        database=data["db_name"],
    )
    engine = create_async_engine(url, pool_size=2, max_overflow=0)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    token_service = JwtTokenService(
        secrets.token_urlsafe(48),
        issuer="commercemind-api",
        audience="commercemind-web",
        access_ttl_seconds=access_ttl,
    )
    service = AuthService(
        session_factory=session_factory,
        token_service=token_service,
        refresh_ttl_seconds=refresh_ttl,
        password_rounds=4,
        clock=clock,
    )
    return engine, session_factory, token_service, service


def test_authenticate_issues_jwt_and_stores_only_refresh_digest(auth_db):
    async def scenario():
        engine, _session_factory, token_service, service = _build_auth(auth_db)
        admin = await _admin_connect(auth_db["env"], auth_db["db_name"])
        try:
            credential = await service.authenticate(
                email="ALICE@example.test", password=ALICE_PASSWORD
            )
            wrong = await service.authenticate(
                email="alice@example.test", password="wrong-password"
            )
            unknown = await service.authenticate(
                email="nobody@example.test", password=ALICE_PASSWORD
            )
            memberships = await service.list_memberships(UUID(auth_db["alice"]))
            tokens = await service.create_session(
                user_id=UUID(auth_db["alice"]),
                tenant_id=UUID(auth_db["tenant_a"]),
            )
            claims = token_service.decode_access_token(tokens.access_token)
            validated = await service.validate_access_token(tokens.access_token)

            carol_error = None
            try:
                await service.create_session(
                    user_id=UUID(auth_db["carol"]),
                    tenant_id=UUID(auth_db["tenant_a"]),
                )
            except MembershipUnavailableError:
                carol_error = "membership_unavailable"

            cross_tenant_error = None
            try:
                await service.create_session(
                    user_id=UUID(auth_db["alice"]),
                    tenant_id=UUID(auth_db["tenant_b"]),
                )
            except MembershipUnavailableError:
                cross_tenant_error = "membership_unavailable"

            stored_hash = await admin.fetchval(
                "SELECT password_hash FROM iam.users WHERE id = $1",
                auth_db["alice"],
            )
            token_rows = [
                dict(row)
                for row in await admin.fetch(
                    "SELECT token_hash, session_id, expires_at, rotated_at, revoked_at "
                    "FROM iam.refresh_tokens"
                )
            ]
            raw_in_db = await admin.fetchval(
                "SELECT count(*) FROM iam.refresh_tokens WHERE token_hash = $1",
                tokens.refresh_token,
            )
            session_row = dict(
                await admin.fetchrow(
                    "SELECT status, session_version, revoked_at FROM iam.auth_sessions "
                    "WHERE id = $1",
                    tokens.session_id,
                )
            )
            return {
                "credential": credential,
                "wrong": wrong,
                "unknown": unknown,
                "memberships": memberships,
                "tokens": tokens,
                "claims": claims,
                "validated": validated,
                "carol_error": carol_error,
                "cross_tenant_error": cross_tenant_error,
                "stored_hash": stored_hash,
                "token_rows": token_rows,
                "raw_in_db": raw_in_db,
                "session_row": session_row,
            }
        finally:
            await engine.dispose()
            await admin.close()

    result = asyncio.run(scenario())

    assert result["credential"] is not None
    assert str(result["credential"].user_id) == auth_db["alice"]
    assert result["wrong"] is None
    assert result["unknown"] is None
    assert len(result["memberships"]) == 1
    assert result["memberships"][0].tenant_id == UUID(auth_db["tenant_a"])
    assert result["memberships"][0].role is Role.CONSUMER

    tokens = result["tokens"]
    claims = result["claims"]
    assert tokens.token_type == "bearer"
    assert tokens.expires_in == 900
    assert tokens.session_version == 1
    assert tokens.role is Role.CONSUMER
    assert claims.user_id == UUID(auth_db["alice"])
    assert claims.tenant_id == UUID(auth_db["tenant_a"])
    assert claims.session_id == tokens.session_id
    assert claims.session_version == 1
    assert claims.role is Role.CONSUMER
    assert (claims.expires_at - claims.issued_at).total_seconds() == 900
    assert result["validated"].role is Role.CONSUMER
    assert result["validated"].session_id == tokens.session_id
    assert result["carol_error"] == "membership_unavailable"
    assert result["cross_tenant_error"] == "membership_unavailable"

    assert result["stored_hash"].startswith("$2b$04$")
    assert ALICE_PASSWORD not in result["stored_hash"]
    assert len(result["token_rows"]) == 1
    row = result["token_rows"][0]
    assert row["token_hash"] == hash_refresh_token(tokens.refresh_token)
    assert len(row["token_hash"]) == 64
    assert row["session_id"] == tokens.session_id
    assert row["rotated_at"] is None and row["revoked_at"] is None
    assert result["raw_in_db"] == 0
    assert result["session_row"]["status"] == "active"
    assert result["session_row"]["session_version"] == 1
    assert result["session_row"]["revoked_at"] is None


def test_refresh_rotation_and_old_token_replay_revokes_session(auth_db):
    base_now = datetime.now(timezone.utc)

    async def scenario():
        engine, _session_factory, token_service, service = _build_auth(
            auth_db, clock=lambda: base_now
        )
        admin = await _admin_connect(auth_db["env"], auth_db["db_name"])
        try:
            first = await service.create_session(
                user_id=UUID(auth_db["alice"]),
                tenant_id=UUID(auth_db["tenant_a"]),
            )
            second = await service.refresh(first.refresh_token)
            validated_after_rotation = await service.validate_access_token(
                second.access_token
            )

            replay_error = None
            try:
                await service.refresh(first.refresh_token)
            except RefreshTokenReplayError:
                replay_error = "replay_rejected"

            session_row = dict(
                await admin.fetchrow(
                    "SELECT status, session_version, revoked_reason, revoked_at "
                    "FROM iam.auth_sessions WHERE id = $1",
                    first.session_id,
                )
            )
            token_rows = {
                row["token_hash"]: dict(row)
                for row in await admin.fetch(
                    "SELECT token_hash, rotated_at, revoked_at, replaced_by_hash "
                    "FROM iam.refresh_tokens WHERE session_id = $1",
                    first.session_id,
                )
            }
            events = [
                dict(row)
                for row in await admin.fetch(
                    "SELECT event_type, reason, tenant_id, actor_user_id "
                    "FROM iam.security_events ORDER BY id"
                )
            ]

            old_access_revoked = False
            try:
                await service.validate_access_token(first.access_token)
            except AccessTokenRevokedError:
                old_access_revoked = True
            second_access_revoked = False
            try:
                await service.validate_access_token(second.access_token)
            except AccessTokenRevokedError:
                second_access_revoked = True
            revoked_refresh = False
            try:
                await service.refresh(second.refresh_token)
            except InvalidRefreshTokenError:
                revoked_refresh = True
            return {
                "first": first,
                "second": second,
                "validated_after_rotation": validated_after_rotation,
                "replay_error": replay_error,
                "session_row": session_row,
                "token_rows": token_rows,
                "events": events,
                "old_access_revoked": old_access_revoked,
                "second_access_revoked": second_access_revoked,
                "revoked_refresh": revoked_refresh,
                "decode_claims": token_service.decode_access_token(second.access_token),
            }
        finally:
            await engine.dispose()
            await admin.close()

    result = asyncio.run(scenario())

    first, second = result["first"], result["second"]
    assert first.session_id == second.session_id
    assert first.refresh_token != second.refresh_token
    assert first.access_token != second.access_token
    assert second.session_version == 1
    assert second.role is Role.CONSUMER
    assert result["validated_after_rotation"].session_id == first.session_id
    assert result["replay_error"] == "replay_rejected"

    session_row = result["session_row"]
    assert session_row["status"] == "revoked"
    assert session_row["revoked_reason"] == "refresh_token_replay"
    assert session_row["session_version"] == 2
    assert session_row["revoked_at"] is not None

    old_hash = hash_refresh_token(first.refresh_token)
    new_hash = hash_refresh_token(second.refresh_token)
    assert set(result["token_rows"]) == {old_hash, new_hash}
    assert result["token_rows"][old_hash]["rotated_at"] is not None
    assert result["token_rows"][old_hash]["replaced_by_hash"] == new_hash
    assert result["token_rows"][old_hash]["revoked_at"] is not None
    assert result["token_rows"][new_hash]["rotated_at"] is None
    assert result["token_rows"][new_hash]["revoked_at"] is not None

    assert len(result["events"]) == 1
    event = result["events"][0]
    assert event["event_type"] == "refresh_token_replay"
    assert event["reason"] == "rotated_token_reused"
    assert str(event["tenant_id"]) == auth_db["tenant_a"]
    assert str(event["actor_user_id"]) == auth_db["alice"]
    assert result["old_access_revoked"] is True
    assert result["second_access_revoked"] is True
    assert result["revoked_refresh"] is True


def test_expired_refresh_token_is_rejected_without_rotation(auth_db):
    now_state = {"now": datetime.now(timezone.utc)}

    async def scenario():
        engine, _session_factory, _token_service, service = _build_auth(
            auth_db, refresh_ttl=60, clock=lambda: now_state["now"]
        )
        admin = await _admin_connect(auth_db["env"], auth_db["db_name"])
        try:
            tokens = await service.create_session(
                user_id=UUID(auth_db["alice"]),
                tenant_id=UUID(auth_db["tenant_a"]),
            )
            now_state["now"] = now_state["now"] + timedelta(seconds=61)
            expired = False
            try:
                await service.refresh(tokens.refresh_token)
            except RefreshTokenExpiredError:
                expired = True
            token_row = dict(
                await admin.fetchrow(
                    "SELECT rotated_at, revoked_at FROM iam.refresh_tokens "
                    "WHERE token_hash = $1",
                    hash_refresh_token(tokens.refresh_token),
                )
            )
            session_row = dict(
                await admin.fetchrow(
                    "SELECT status, session_version FROM iam.auth_sessions WHERE id = $1",
                    tokens.session_id,
                )
            )
            token_count = await admin.fetchval(
                "SELECT count(*) FROM iam.refresh_tokens WHERE session_id = $1",
                tokens.session_id,
            )
            return expired, token_row, session_row, token_count
        finally:
            await engine.dispose()
            await admin.close()

    expired, token_row, session_row, token_count = asyncio.run(scenario())

    assert expired is True
    assert token_row["rotated_at"] is None
    assert token_row["revoked_at"] is None
    assert session_row["status"] == "active"
    assert session_row["session_version"] == 1
    assert token_count == 1


def test_logout_revokes_session_and_blocks_access_and_refresh(auth_db):
    async def scenario():
        engine, _session_factory, _token_service, service = _build_auth(auth_db)
        admin = await _admin_connect(auth_db["env"], auth_db["db_name"])
        try:
            tokens = await service.create_session(
                user_id=UUID(auth_db["alice"]),
                tenant_id=UUID(auth_db["tenant_a"]),
            )
            first_logout = await service.logout(tokens.refresh_token)
            second_logout = await service.logout(tokens.refresh_token)

            access_revoked = False
            try:
                await service.validate_access_token(tokens.access_token)
            except AccessTokenRevokedError:
                access_revoked = True
            refresh_rejected = False
            try:
                await service.refresh(tokens.refresh_token)
            except InvalidRefreshTokenError:
                refresh_rejected = True

            session_row = dict(
                await admin.fetchrow(
                    "SELECT status, session_version, revoked_reason FROM iam.auth_sessions "
                    "WHERE id = $1",
                    tokens.session_id,
                )
            )
            token_row = dict(
                await admin.fetchrow(
                    "SELECT rotated_at, revoked_at FROM iam.refresh_tokens "
                    "WHERE token_hash = $1",
                    hash_refresh_token(tokens.refresh_token),
                )
            )
            return (
                first_logout,
                second_logout,
                access_revoked,
                refresh_rejected,
                session_row,
                token_row,
            )
        finally:
            await engine.dispose()
            await admin.close()

    (
        first_logout,
        second_logout,
        access_revoked,
        refresh_rejected,
        session_row,
        token_row,
    ) = asyncio.run(scenario())

    assert first_logout is True
    assert second_logout is False
    assert access_revoked is True
    assert refresh_rejected is True
    assert session_row["status"] == "revoked"
    assert session_row["revoked_reason"] == "logout"
    assert session_row["session_version"] == 2
    assert token_row["revoked_at"] is not None
    assert token_row["rotated_at"] is None


def test_membership_change_or_removal_invalidates_tokens(auth_db):
    async def scenario():
        engine, _session_factory, _token_service, service = _build_auth(auth_db)
        admin = await _admin_connect(auth_db["env"], auth_db["db_name"])
        try:
            first = await service.create_session(
                user_id=UUID(auth_db["alice"]),
                tenant_id=UUID(auth_db["tenant_a"]),
            )
            await admin.execute(
                "UPDATE iam.memberships SET role = 'support' "
                "WHERE tenant_id = $1 AND user_id = $2",
                auth_db["tenant_a"],
                auth_db["alice"],
            )
            old_access_revoked = False
            try:
                await service.validate_access_token(first.access_token)
            except AccessTokenRevokedError:
                old_access_revoked = True

            second = await service.refresh(first.refresh_token)

            await admin.execute(
                "DELETE FROM iam.memberships WHERE tenant_id = $1 AND user_id = $2",
                auth_db["tenant_a"],
                auth_db["alice"],
            )
            second_access_revoked = False
            try:
                await service.validate_access_token(second.access_token)
            except AccessTokenRevokedError:
                second_access_revoked = True
            membership_failure = False
            try:
                await service.refresh(second.refresh_token)
            except MembershipUnavailableError:
                membership_failure = True

            session_row = dict(
                await admin.fetchrow(
                    "SELECT status, session_version, revoked_reason FROM iam.auth_sessions "
                    "WHERE id = $1",
                    first.session_id,
                )
            )
            events = [
                dict(row)
                for row in await admin.fetch(
                    "SELECT event_type, reason FROM iam.security_events ORDER BY id"
                )
            ]
            return {
                "first": first,
                "second": second,
                "old_access_revoked": old_access_revoked,
                "second_access_revoked": second_access_revoked,
                "membership_failure": membership_failure,
                "session_row": session_row,
                "events": events,
            }
        finally:
            await engine.dispose()
            await admin.close()

    result = asyncio.run(scenario())

    assert result["first"].role is Role.CONSUMER
    assert result["second"].role is Role.SUPPORT
    assert result["old_access_revoked"] is True
    assert result["second_access_revoked"] is True
    assert result["membership_failure"] is True
    assert result["session_row"]["status"] == "revoked"
    assert result["session_row"]["revoked_reason"] == "membership_unavailable"
    assert result["session_row"]["session_version"] == 2
    assert len(result["events"]) == 1
    assert result["events"][0] == {
        "event_type": "auth_session_revoked",
        "reason": "membership_unavailable",
    }
