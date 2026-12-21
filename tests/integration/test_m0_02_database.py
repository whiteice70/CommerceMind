from __future__ import annotations

import asyncio
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
TEST_ENV_FILE = ROOT / "infra" / ".env.test"
HOST = "127.0.0.1"
PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
MIGRATOR = "cm_migrator"
APP_USER = "cm_app"
ADMIN = "cm_admin"
BASELINE_REVISION = "0001_baseline"


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if match:
            values[match.group(1)] = match.group(2)
    return values


def _run_teststack(action: str) -> None:
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "teststack.py"), action],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"teststack {action} failed rc={completed.returncode}: "
            f"{(completed.stdout + completed.stderr)[-800:]}"
        )


@pytest.fixture(scope="session")
def isolated_test_env() -> dict[str, str]:
    if os.environ.get("CMH_TEST_STACK") != "1":
        pytest.skip("requires isolated cmh_local test stack (set CMH_TEST_STACK=1)")
    assert TEST_ENV_FILE.exists(), "infra/.env.test is required for the isolated test stack"
    env = _read_env(TEST_ENV_FILE)
    assert env.get("COMPOSE_PROJECT_NAME") == "cmh_local"
    assert env.get("APP_ENV") == "test"
    assert env.get("PG_HOST") == "postgres"
    for key in ("PG_ADMIN_PASSWORD", "PG_MIGRATOR_PASSWORD", "PG_APP_PASSWORD"):
        assert env.get(key), f"{key} missing in infra/.env.test"
    _run_teststack("up")
    try:
        yield env
    finally:
        _run_teststack("stop")


async def _admin_conn(env: dict[str, str]) -> asyncpg.Connection:
    return await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=ADMIN,
        password=env["PG_ADMIN_PASSWORD"],
        database="postgres",
        timeout=5,
    )


async def _create_empty_checkpoint_database(env: dict[str, str], db_name: str) -> int:
    admin = await _admin_conn(env)
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{db_name}" OWNER {MIGRATOR}')
        await admin.execute(f'GRANT CONNECT, TEMPORARY ON DATABASE "{db_name}" TO {APP_USER}')
    finally:
        await admin.close()

    conn = await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=MIGRATOR,
        password=env["PG_MIGRATOR_PASSWORD"],
        database=db_name,
        timeout=5,
    )
    try:
        await conn.execute(f"CREATE SCHEMA commerce AUTHORIZATION {MIGRATOR}")
        return int(
            await conn.fetchval(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'commerce'"
            )
        )
    finally:
        await conn.close()


async def _drop_database(env: dict[str, str], db_name: str) -> None:
    admin = await _admin_conn(env)
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
    finally:
        await admin.close()


async def _read_migration_state(env: dict[str, str], db_name: str) -> tuple[str, int]:
    conn = await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=MIGRATOR,
        password=env["PG_MIGRATOR_PASSWORD"],
        database=db_name,
        timeout=5,
    )
    try:
        version = await conn.fetchval("SELECT version_num FROM commerce.alembic_version")
        tables = int(
            await conn.fetchval(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'commerce'"
            )
        )
        return str(version), tables
    finally:
        await conn.close()


def _run_alembic(env: dict[str, str], db_name: str, *args: str) -> subprocess.CompletedProcess[str]:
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
        [sys.executable, "-m", "alembic", "-c", str(ROOT / "backend" / "alembic.ini"), *args],
        cwd=ROOT,
        env=process_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, (completed.stdout + completed.stderr)[-1000:]
    return completed


def test_empty_database_upgrades_to_head_and_ready_200(isolated_test_env, monkeypatch):
    db_name = f"cmh_m002_{secrets.token_hex(4)}"
    created = False
    try:
        initial_tables = asyncio.run(_create_empty_checkpoint_database(isolated_test_env, db_name))
        created = True
        assert initial_tables == 0, "fresh test database should have no tables in commerce schema"

        _run_alembic(isolated_test_env, db_name, "upgrade", "head")
        version, tables = asyncio.run(_read_migration_state(isolated_test_env, db_name))
        assert version == BASELINE_REVISION
        assert tables == 1, "only commerce.alembic_version should exist after baseline migration"

        # Re-running upgrade head must be a no-op and keep the same revision.
        _run_alembic(isolated_test_env, db_name, "upgrade", "head")
        version_again, tables_again = asyncio.run(
            _read_migration_state(isolated_test_env, db_name)
        )
        assert version_again == BASELINE_REVISION
        assert tables_again == 1

        for key in (
            "PG_HOST",
            "PG_PORT",
            "POSTGRES_DB",
            "PG_USER",
            "PG_APP_PASSWORD",
            "DATABASE_URL",
            "ALEMBIC_DATABASE_URL",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv(
            "DATABASE_URL",
            f"postgresql+asyncpg://{APP_USER}:{isolated_test_env['PG_APP_PASSWORD']}"
            f"@{HOST}:{PORT}/{db_name}",
        )
        get_settings.cache_clear()
        with TestClient(create_app()) as client:
            live = client.get("/health/live")
            ready = client.get("/health/ready")

        assert live.status_code == 200
        assert live.json() == {"status": "ok"}
        assert ready.status_code == 200
        assert ready.json() == {"status": "ready"}
    finally:
        get_settings.cache_clear()
        if created:
            asyncio.run(_drop_database(isolated_test_env, db_name))
