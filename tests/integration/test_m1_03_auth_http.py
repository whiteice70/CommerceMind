from __future__ import annotations

import asyncio
import os
import secrets
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.engine import URL

from app.core.config import Settings
from app.iam import hash_password
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
ADMIN = "cm_admin"
MIGRATOR = "cm_migrator"
APP_USER = "cm_app"
ORIGIN = "https://testserver"

ALICE_PASSWORD = "alice-http-password-01"
BOB_PASSWORD = "bob-http-password-02"
ERIN_PASSWORD = "erin-http-password-03"
CAROL_PASSWORD = "carol-http-password-04"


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
                tenant_b,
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
def http_db(isolated_test_env: dict[str, str]) -> dict:
    db_name = f"cmh_m103_{secrets.token_hex(4)}"
    data = asyncio.run(_prepare_database(isolated_test_env, db_name))
    try:
        yield data
    finally:
        asyncio.run(_drop_database(isolated_test_env, db_name))


def _settings(data: dict, **overrides) -> Settings:
    dsn = URL.create(
        "postgresql+asyncpg",
        username=APP_USER,
        password=data["env"]["PG_APP_PASSWORD"],
        host=HOST,
        port=PORT,
        database=data["db_name"],
    ).render_as_string(hide_password=False)
    values = {
        "app_env": "test",
        "database_url": SecretStr(dsn),
        "jwt_signing_key": SecretStr(secrets.token_urlsafe(56)),
        "jwt_issuer": "commercemind-api",
        "jwt_audience": "commercemind-web",
        "access_token_ttl_sec": 900,
        "refresh_token_ttl_sec": 3600,
        "bcrypt_rounds": 4,
        "auth_allowed_origins": ORIGIN,
        "auth_cookie_secure": True,
        "auth_cookie_samesite": "lax",
    }
    values.update(overrides)
    return Settings(**values)


def _client(data: dict, **overrides):
    app = create_app(_settings(data, **overrides))
    return TestClient(app, base_url="https://testserver")


def _auth_headers(token: str, **extra: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    headers.update(extra)
    return headers


def _set_cookie_headers(response) -> dict[str, str]:
    result: dict[str, str] = {}
    for header in response.headers.get_list("set-cookie"):
        name = header.split("=", 1)[0]
        result[name] = header
    return result


def _login(client, email: str, password: str, tenant_id: str | None = None):
    body: dict[str, str] = {"email": email, "password": password}
    if tenant_id is not None:
        body["tenant_id"] = tenant_id
    return client.post("/api/v1/auth/login", json=body, headers={"Origin": ORIGIN})


def test_login_select_store_cookies_and_session(http_db):
    with _client(http_db) as client:
        selection = _login(client, "alice@example.test", ALICE_PASSWORD)
        assert selection.status_code == 200
        selection_body = selection.json()
        assert selection_body["requires_store_selection"] is True
        assert selection_body["user"]["email"] == "alice@example.test"
        assert [store["slug"] for store in selection_body["stores"]] == [
            "shop-a",
            "shop-b",
        ]
        assert "access_token" not in selection_body
        assert "cm_refresh" not in client.cookies

        wrong = _login(client, "alice@example.test", "wrong-password")
        assert wrong.status_code == 401
        wrong_body = wrong.json()
        assert wrong_body["error"]["code"] == "INVALID_CREDENTIALS"
        assert wrong_body["error"]["retryable"] is False
        assert wrong_body["error"]["request_id"]
        assert wrong_body["error"]["request_id"] == wrong.headers["x-request-id"]
        assert wrong.headers["cache-control"] == "no-store"
        assert "bearer" in wrong.headers["www-authenticate"].lower()
        assert "wrong-password" not in str(wrong_body)

        unknown_store = _login(
            client, "alice@example.test", ALICE_PASSWORD, tenant_id=str(uuid4())
        )
        assert unknown_store.status_code == 403
        assert unknown_store.json()["error"]["code"] == "MEMBERSHIP_UNAVAILABLE"

        logged_in = _login(
            client, "alice@example.test", ALICE_PASSWORD, tenant_id=http_db["tenant_a"]
        )
        assert logged_in.status_code == 200
        body = logged_in.json()
        assert body["token_type"] == "bearer"
        assert body["expires_in"] == 900
        assert body["session_version"] == 1
        assert body["user"]["email"] == "alice@example.test"
        assert body["active_tenant"]["tenant_id"] == http_db["tenant_a"]
        assert body["active_tenant"]["slug"] == "shop-a"
        assert body["active_tenant"]["role"] == "consumer"
        assert body["csrf_token"]
        assert len(body["access_token"].split(".")) == 3

        cookie_headers = _set_cookie_headers(logged_in)
        refresh_header = cookie_headers["cm_refresh"]
        csrf_header = cookie_headers["cm_csrf"]
        assert "httponly" in refresh_header.lower()
        assert "secure" in refresh_header.lower()
        assert "samesite=lax" in refresh_header.lower()
        assert "path=/api/v1/auth" in refresh_header.lower()
        assert "httponly" not in csrf_header.lower()
        assert "secure" in csrf_header.lower()
        assert "samesite=lax" in csrf_header.lower()
        assert "path=/" in csrf_header.lower()
        assert client.cookies.get("cm_refresh")
        assert client.cookies.get("cm_csrf") == body["csrf_token"]

        session = client.get(
            "/api/v1/auth/session",
            headers=_auth_headers(body["access_token"]),
        )
        assert session.status_code == 200
        session_body = session.json()
        assert session_body["user_id"] == http_db["alice"]
        assert session_body["active_tenant"]["slug"] == "shop-a"
        assert session_body["role"] == "consumer"
        assert session_body["session_version"] == 1
        assert "order:read_own" in session_body["permissions"]
        assert "admin:knowledge:publish" not in session_body["permissions"]
        assert session.headers["cache-control"] == "no-store"

        anonymous = client.get("/api/v1/auth/session")
        assert anonymous.status_code == 401
        assert anonymous.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"

        # Single-store user is auto-selected without requiring tenant_id.
        bob_login = _login(client, "bob@example.test", BOB_PASSWORD)
        assert bob_login.status_code == 200
        bob_body = bob_login.json()
        assert bob_body["active_tenant"]["slug"] == "shop-b"
        assert bob_body["active_tenant"]["role"] == "consumer"
        assert "access_token" in bob_body


def test_refresh_rotates_cookies_and_replay_revokes_session(http_db):
    with _client(http_db) as client:
        logged_in = _login(
            client, "alice@example.test", ALICE_PASSWORD, tenant_id=http_db["tenant_a"]
        )
        assert logged_in.status_code == 200
        body = logged_in.json()
        old_access = body["access_token"]
        old_csrf = body["csrf_token"]
        old_refresh = client.cookies.get("cm_refresh")
        assert old_refresh

        refreshed = client.post(
            "/api/v1/auth/refresh",
            headers={"Origin": ORIGIN, "X-CSRF-Token": old_csrf},
        )
        assert refreshed.status_code == 200
        refreshed_body = refreshed.json()
        assert refreshed_body["session_version"] == 1
        assert refreshed_body["access_token"] != old_access
        assert refreshed_body["csrf_token"] != old_csrf
        new_refresh = client.cookies.get("cm_refresh")
        assert new_refresh and new_refresh != old_refresh

        session = client.get(
            "/api/v1/auth/session",
            headers=_auth_headers(refreshed_body["access_token"]),
        )
        assert session.status_code == 200

        client.cookies.clear()
        replay = client.post(
            "/api/v1/auth/refresh",
            headers={
                "Origin": ORIGIN,
                "X-CSRF-Token": old_csrf,
                "Cookie": f"cm_refresh={old_refresh}; cm_csrf={old_csrf}",
            },
        )
        assert replay.status_code == 401
        assert replay.json()["error"]["code"] == "REFRESH_TOKEN_REPLAY"

        revoked_session = client.get(
            "/api/v1/auth/session",
            headers=_auth_headers(refreshed_body["access_token"]),
        )
        assert revoked_session.status_code == 401
        assert revoked_session.json()["error"]["code"] == "ACCESS_TOKEN_REVOKED"


def test_csrf_and_origin_checks_on_cookie_endpoints(http_db):
    with _client(http_db) as client:
        logged_in = _login(
            client, "alice@example.test", ALICE_PASSWORD, tenant_id=http_db["tenant_a"]
        )
        assert logged_in.status_code == 200
        body = logged_in.json()
        csrf = body["csrf_token"]

        missing_csrf = client.post(
            "/api/v1/auth/refresh", headers={"Origin": ORIGIN}
        )
        assert missing_csrf.status_code == 403
        assert missing_csrf.json()["error"]["code"] == "CSRF_INVALID"

        wrong_csrf = client.post(
            "/api/v1/auth/refresh",
            headers={"Origin": ORIGIN, "X-CSRF-Token": "not-the-token"},
        )
        assert wrong_csrf.status_code == 403
        assert wrong_csrf.json()["error"]["code"] == "CSRF_INVALID"

        bad_origin = client.post(
            "/api/v1/auth/refresh",
            headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf},
        )
        assert bad_origin.status_code == 403
        assert bad_origin.json()["error"]["code"] == "ORIGIN_NOT_ALLOWED"

        no_origin = client.post(
            "/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf}
        )
        assert no_origin.status_code == 403
        assert no_origin.json()["error"]["code"] == "ORIGIN_NOT_ALLOWED"

        still_valid = client.get(
            "/api/v1/auth/session", headers=_auth_headers(body["access_token"])
        )
        assert still_valid.status_code == 200

        logout_no_csrf = client.post(
            "/api/v1/auth/logout", headers={"Origin": ORIGIN}
        )
        assert logout_no_csrf.status_code == 403
        assert logout_no_csrf.json()["error"]["code"] == "CSRF_INVALID"

        logged_out = client.post(
            "/api/v1/auth/logout",
            headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
        )
        assert logged_out.status_code == 200
        assert logged_out.json()["logged_out"] is True
        clear_headers = _set_cookie_headers(logged_out)
        assert "max-age=0" in clear_headers["cm_refresh"].lower()

        revoked = client.get(
            "/api/v1/auth/session", headers=_auth_headers(body["access_token"])
        )
        assert revoked.status_code == 401
        assert revoked.json()["error"]["code"] == "ACCESS_TOKEN_REVOKED"

        refresh_after_logout = client.post(
            "/api/v1/auth/refresh",
            headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
        )
        assert refresh_after_logout.status_code == 401
        assert (
            refresh_after_logout.json()["error"]["code"]
            == "INVALID_REFRESH_TOKEN"
        )

        invalid_body = client.post(
            "/api/v1/auth/login", json={}, headers={"Origin": ORIGIN}
        )
        assert invalid_body.status_code == 422
        assert invalid_body.json()["error"]["code"] == "VALIDATION_ERROR"
        assert invalid_body.json()["error"]["request_id"]


def test_switch_store_bumps_version_and_old_requests_cannot_overwrite(http_db):
    with _client(http_db) as client:
        logged_in = _login(
            client, "alice@example.test", ALICE_PASSWORD, tenant_id=http_db["tenant_a"]
        )
        assert logged_in.status_code == 200
        body_v1 = logged_in.json()
        token_v1 = body_v1["access_token"]
        csrf_v1 = body_v1["csrf_token"]
        refresh_v1 = client.cookies.get("cm_refresh")
        assert refresh_v1

        switched = client.post(
            "/api/v1/auth/switch",
            json={"tenant_id": http_db["tenant_b"]},
            headers=_auth_headers(token_v1, Origin=ORIGIN, **{"X-CSRF-Token": csrf_v1}),
        )
        assert switched.status_code == 200
        body_v2 = switched.json()
        assert body_v2["session_version"] == 2
        assert body_v2["active_tenant"]["tenant_id"] == http_db["tenant_b"]
        assert body_v2["active_tenant"]["slug"] == "shop-b"
        assert body_v2["active_tenant"]["role"] == "operator"
        assert body_v2["access_token"] != token_v1
        assert body_v2["csrf_token"] != csrf_v1
        csrf_v2 = body_v2["csrf_token"]
        token_v2 = body_v2["access_token"]
        refresh_v2 = client.cookies.get("cm_refresh")
        assert refresh_v2 and refresh_v2 != refresh_v1

        session_v2 = client.get(
            "/api/v1/auth/session", headers=_auth_headers(token_v2)
        )
        assert session_v2.status_code == 200
        session_body = session_v2.json()
        assert session_body["active_tenant"]["slug"] == "shop-b"
        assert session_body["role"] == "operator"
        assert session_body["session_version"] == 2
        assert "admin:catalog:import" in session_body["permissions"]
        assert "order:read_own" not in session_body["permissions"]

        old_session = client.get(
            "/api/v1/auth/session", headers=_auth_headers(token_v1)
        )
        assert old_session.status_code == 401
        assert old_session.json()["error"]["code"] == "ACCESS_TOKEN_REVOKED"

        # Old token with current CSRF/cookies still cannot switch back/overwrite store B.
        stale_switch = client.post(
            "/api/v1/auth/switch",
            json={"tenant_id": http_db["tenant_a"]},
            headers=_auth_headers(
                token_v1, Origin=ORIGIN, **{"X-CSRF-Token": csrf_v2}
            ),
        )
        assert stale_switch.status_code == 401
        assert stale_switch.json()["error"]["code"] == "ACCESS_TOKEN_REVOKED"
        still_b = client.get(
            "/api/v1/auth/session", headers=_auth_headers(token_v2)
        )
        assert still_b.status_code == 200
        assert still_b.json()["active_tenant"]["slug"] == "shop-b"
        assert still_b.json()["session_version"] == 2

        # Old refresh cookie from store A is rejected and cannot restore store A.
        client.cookies.clear()
        old_refresh = client.post(
            "/api/v1/auth/refresh",
            headers={
                "Origin": ORIGIN,
                "X-CSRF-Token": csrf_v1,
                "Cookie": f"cm_refresh={refresh_v1}; cm_csrf={csrf_v1}",
            },
        )
        assert old_refresh.status_code == 401
        assert old_refresh.json()["error"]["code"] == "INVALID_REFRESH_TOKEN"
        still_b_after = client.get(
            "/api/v1/auth/session", headers=_auth_headers(token_v2)
        )
        assert still_b_after.status_code == 200
        assert still_b_after.json()["active_tenant"]["slug"] == "shop-b"


def test_membership_revocation_invalidates_http_session_and_response(http_db):
    with _client(http_db) as client:
        logged_in = _login(
            client, "alice@example.test", ALICE_PASSWORD, tenant_id=http_db["tenant_a"]
        )
        assert logged_in.status_code == 200
        body = logged_in.json()
        token = body["access_token"]
        csrf = body["csrf_token"]

        async def remove_membership():
            admin = await _admin_connect(http_db["env"], http_db["db_name"])
            try:
                await admin.execute(
                    "DELETE FROM iam.memberships WHERE tenant_id = $1 AND user_id = $2",
                    http_db["tenant_a"],
                    http_db["alice"],
                )
            finally:
                await admin.close()

        asyncio.run(remove_membership())

        session = client.get("/api/v1/auth/session", headers=_auth_headers(token))
        assert session.status_code == 401
        assert session.json()["error"]["code"] == "ACCESS_TOKEN_REVOKED"

        refreshed = client.post(
            "/api/v1/auth/refresh",
            headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
        )
        assert refreshed.status_code == 403
        assert refreshed.json()["error"]["code"] == "MEMBERSHIP_UNAVAILABLE"
        assert "max-age=0" in _set_cookie_headers(refreshed)["cm_refresh"].lower()


def test_auth_endpoints_return_503_when_signing_key_missing(tmp_path):
    settings = Settings(
        app_env="test",
        jwt_signing_key=SecretStr(""),
        auth_allowed_origins=ORIGIN,
    )
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        assert client.get("/health/live").status_code == 200
        response = client.post(
            "/api/v1/auth/login",
            json={"email": "alice@example.test", "password": ALICE_PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "AUTH_NOT_CONFIGURED"
