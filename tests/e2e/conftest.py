from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy.engine import URL

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "backend"
FRONTEND_DIR = ROOT / "frontend"
CONSUMER_DIR = FRONTEND_DIR / "apps" / "consumer"
TEST_ENV_FILE = ROOT / "infra" / ".env.test"

HOST = "127.0.0.1"
PG_PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
BACKEND_PORT = 8000
FRONTEND_PORT = 8080
BASE_URL = f"http://{HOST}:{FRONTEND_PORT}"
ADMIN = "cm_admin"
BIZ_APP = "cm_app"
BIZ_MIGRATOR = "cm_migrator"
ORIGIN = BASE_URL
SMOKE_PASSWORD = "Smoke-Local-Demo-2026"
MULTI_PASSWORD = "Multi-Store-2026"


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if match:
            values[match.group(1)] = match.group(2)
    return values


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
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name or ""):
        raise ValueError("unsafe SQL identifier")
    return f'"{name}"'


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((HOST, port)) != 0


def _wait_http(url: str, *, timeout: float = 30.0, expected: int = 200) -> None:
    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as response:
                if response.status == expected:
                    return
                last_error = f"status={response.status}"
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(0.15)
    raise RuntimeError(f"timed out waiting for {url}: {last_error}")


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


async def _prepare_checkpoint_database(env: dict[str, str], db_name: str) -> None:
    migrator = env["CHECKPOINT_MIGRATOR_USER"]
    app = env["CHECKPOINT_APP_USER"]
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f"CREATE DATABASE {_ident(db_name)} OWNER {_ident(migrator)}")
        await admin.execute(f"REVOKE ALL ON DATABASE {_ident(db_name)} FROM PUBLIC")
        await admin.execute(
            f"GRANT CONNECT, TEMPORARY ON DATABASE {_ident(db_name)} "
            f"TO {_ident(migrator)}, {_ident(app)}"
        )
    finally:
        await admin.close()
    admin = await _admin_connect(env, db_name)
    try:
        await admin.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
        await admin.execute(f"GRANT CREATE ON SCHEMA public TO {_ident(migrator)}")
        await admin.execute(f"GRANT USAGE ON SCHEMA public TO {_ident(app)}")
        await admin.execute(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {_ident(migrator)} IN SCHEMA public "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {_ident(app)}"
        )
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
            "PG_MIGRATOR_USER": BIZ_MIGRATOR,
            "PG_MIGRATOR_PASSWORD": env["PG_MIGRATOR_PASSWORD"],
        }
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(BACKEND_DIR / "alembic.ini"),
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


async def _prepare_databases(env: dict[str, str], biz_db: str, cp_db: str) -> dict:
    from app.commerce.seed import seed_smoke
    from app.iam import hash_password

    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f"CREATE DATABASE {_ident(biz_db)} OWNER {_ident(BIZ_MIGRATOR)}")
        await admin.execute(
            f"GRANT CONNECT, TEMPORARY ON DATABASE {_ident(biz_db)} "
            f"TO {_ident(BIZ_APP)}"
        )
    finally:
        await admin.close()
    migrator = await asyncpg.connect(
        host=HOST,
        port=PG_PORT,
        user=BIZ_MIGRATOR,
        password=env["PG_MIGRATOR_PASSWORD"],
        database=biz_db,
        timeout=5,
    )
    try:
        await migrator.execute(f"CREATE SCHEMA commerce AUTHORIZATION {BIZ_MIGRATOR}")
        await migrator.execute(f"GRANT USAGE ON SCHEMA commerce TO {BIZ_APP}")
    finally:
        await migrator.close()
    _run_alembic(env, biz_db)
    admin_url = URL.create(
        "postgresql+asyncpg",
        username=ADMIN,
        password=env["PG_ADMIN_PASSWORD"],
        host=HOST,
        port=PG_PORT,
        database=biz_db,
    )
    await seed_smoke(admin_url, password=SMOKE_PASSWORD)
    admin = await _admin_connect(env, biz_db)
    try:
        tenants = {
            row["slug"]: str(row["id"])
            for row in await admin.fetch("SELECT id, slug FROM iam.tenants")
        }
        async with admin.transaction():
            multi_id = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name, password_hash) "
                    "VALUES ('multi@example.test', '跨店买家', $1) RETURNING id",
                    hash_password(MULTI_PASSWORD, rounds=4),
                )
            )
            for slug in ("shop-a", "shop-b"):
                await admin.execute(
                    "INSERT INTO iam.memberships (tenant_id, user_id, role) "
                    "VALUES ($1, $2, 'consumer')",
                    tenants[slug],
                    multi_id,
                )
    finally:
        await admin.close()
    await _prepare_checkpoint_database(env, cp_db)
    from app.agent import migrate_checkpoint
    from app.core.config import Settings
    from pydantic import SecretStr

    cp_settings = Settings(
        checkpoint_db_host=HOST,
        checkpoint_db_port=PG_PORT,
        checkpoint_db=cp_db,
        checkpoint_db_user=env["CHECKPOINT_APP_USER"],
        checkpoint_app_password=SecretStr(env["CHECKPOINT_APP_PASSWORD"]),
        checkpoint_migrator_user=env["CHECKPOINT_MIGRATOR_USER"],
        checkpoint_migrator_password=SecretStr(env["CHECKPOINT_MIGRATOR_PASSWORD"]),
        checkpoint_pool_min_size=1,
        checkpoint_pool_max_size=4,
        checkpoint_pool_timeout_sec=2.0,
        checkpoint_connect_timeout_sec=5,
    )
    await migrate_checkpoint(cp_settings)
    return tenants


class LiveStack:
    def __init__(self, env: dict[str, str], tmp_path: Path) -> None:
        self.env = env
        self.tmp_path = tmp_path
        self.biz_db = f"cmh_e2e_b_{secrets.token_hex(4)}"
        self.cp_db = f"cmh_e2e_c_{secrets.token_hex(4)}"
        self.tenants: dict[str, str] = {}
        self.jwt_key = secrets.token_urlsafe(56)
        self.backend_proc: subprocess.Popen | None = None
        self.frontend_proc: subprocess.Popen | None = None
        self.backend_log_path = tmp_path / "backend.log"
        self.frontend_log_path = tmp_path / "frontend.log"
        self._backend_log_handle = None
        self._frontend_log_handle = None

    def setup(self) -> None:
        if not _port_free(BACKEND_PORT):
            raise RuntimeError(f"port {BACKEND_PORT} is already in use; cannot start E2E backend")
        if not _port_free(FRONTEND_PORT):
            raise RuntimeError(f"port {FRONTEND_PORT} is already in use; cannot start E2E frontend")
        env = self.env
        self.tenants = _run(_prepare_databases(env, self.biz_db, self.cp_db))
        self.start_backend()
        self.start_frontend()

    def backend_env(self) -> dict[str, str]:
        env = self.env
        process_env = os.environ.copy()
        for key in list(process_env):
            if key.startswith(("PG_", "CHECKPOINT_", "JWT_", "AUTH_")) or key in (
                "POSTGRES_DB",
                "DATABASE_URL",
                "ALEMBIC_DATABASE_URL",
                "APP_ENV",
                "MODEL_MODE",
                "ALLOW_PAID_LLM",
                "BCRYPT_ROUNDS",
            ):
                process_env.pop(key, None)
        process_env.update(
            {
                "APP_ENV": "test",
                "MODEL_MODE": "fixture",
                "ALLOW_PAID_LLM": "0",
                "JWT_SIGNING_KEY": self.jwt_key,
                "JWT_ISSUER": "commercemind-api",
                "JWT_AUDIENCE": "commercemind-web",
                "ACCESS_TOKEN_TTL_SEC": "900",
                "REFRESH_TOKEN_TTL_SEC": "3600",
                "BCRYPT_ROUNDS": "4",
                "AUTH_ALLOWED_ORIGINS": ORIGIN,
                "AUTH_COOKIE_SECURE": "false",
                "AUTH_COOKIE_SAMESITE": "lax",
                "PG_HOST": HOST,
                "PG_PORT": str(PG_PORT),
                "POSTGRES_DB": self.biz_db,
                "PG_USER": BIZ_APP,
                "PG_APP_PASSWORD": env["PG_APP_PASSWORD"],
                "PG_MIGRATOR_USER": BIZ_MIGRATOR,
                "PG_MIGRATOR_PASSWORD": env["PG_MIGRATOR_PASSWORD"],
                "PG_ADMIN_USER": ADMIN,
                "PG_ADMIN_PASSWORD": env["PG_ADMIN_PASSWORD"],
                "CHECKPOINT_DB_HOST": HOST,
                "CHECKPOINT_DB_PORT": str(PG_PORT),
                "CHECKPOINT_DB": self.cp_db,
                "CHECKPOINT_DB_USER": env["CHECKPOINT_APP_USER"],
                "CHECKPOINT_APP_PASSWORD": env["CHECKPOINT_APP_PASSWORD"],
                "CHECKPOINT_MIGRATOR_USER": env["CHECKPOINT_MIGRATOR_USER"],
                "CHECKPOINT_MIGRATOR_PASSWORD": env["CHECKPOINT_MIGRATOR_PASSWORD"],
                "CHECKPOINT_POOL_MIN_SIZE": "1",
                "CHECKPOINT_POOL_MAX_SIZE": "4",
                "CHECKPOINT_POOL_TIMEOUT_SEC": "2",
                "CHECKPOINT_CONNECT_TIMEOUT_SEC": "5",
                "PYTHONUNBUFFERED": "1",
            }
        )
        return process_env

    def _tail(self, path: Path, limit: int = 2500) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")[-limit:]
        except OSError:
            return ""

    def start_backend(self) -> None:
        self._backend_log_handle = self.backend_log_path.open("a", encoding="utf-8")
        launch = "\n".join(
            [
                "import asyncio, selectors",
                "import uvicorn",
                "from app.main import create_app",
                "async def serve():",
                f"    config = uvicorn.Config(create_app(), host={HOST!r}, port={BACKEND_PORT}, log_level='warning', access_log=False)",
                "    config.load()",
                "    server = uvicorn.Server(config)",
                "    await server.serve()",
                "loop = asyncio.SelectorEventLoop(selectors.SelectSelector())",
                "try:",
                "    loop.run_until_complete(serve())",
                "finally:",
                "    loop.close()",
            ]
        )
        self.backend_proc = subprocess.Popen(
            [sys.executable, "-c", launch],
            cwd=BACKEND_DIR,
            env=self.backend_env(),
            stdout=self._backend_log_handle,
            stderr=subprocess.STDOUT,
        )
        try:
            _wait_http(f"http://{HOST}:{BACKEND_PORT}/health/ready", timeout=20)
        except Exception:
            self.stop_backend()
            raise RuntimeError(
                "backend did not become ready; log tail: "
                + self._tail(self.backend_log_path)
            )
        log_text = self._tail(self.backend_log_path, 5000)
        if "chat graph unavailable" in log_text:
            self.stop_backend()
            raise RuntimeError(
                "chat graph failed to start; log tail: "
                + self._tail(self.backend_log_path)
            )

    def stop_backend(self) -> None:
        proc = self.backend_proc
        self.backend_proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if self._backend_log_handle is not None:
            self._backend_log_handle.close()
            self._backend_log_handle = None

    def restart_backend(self) -> None:
        self.stop_backend()
        deadline = time.time() + 10
        while time.time() < deadline and not _port_free(BACKEND_PORT):
            time.sleep(0.1)
        self.start_backend()

    def start_frontend(self) -> None:
        node = shutil.which("node")
        if not node:
            raise RuntimeError("node executable is required for browser E2E")
        vite = CONSUMER_DIR / "node_modules" / "vite" / "bin" / "vite.js"
        if not vite.exists():
            raise RuntimeError(f"vite CLI not found at {vite}")
        self._frontend_log_handle = self.frontend_log_path.open("a", encoding="utf-8")
        self.frontend_proc = subprocess.Popen(
            [
                node,
                str(vite),
                "--host",
                HOST,
                "--port",
                str(FRONTEND_PORT),
                "--strictPort",
            ],
            cwd=CONSUMER_DIR,
            stdout=self._frontend_log_handle,
            stderr=subprocess.STDOUT,
        )
        try:
            _wait_http(f"{BASE_URL}/", timeout=30)
        except Exception:
            self.stop_frontend()
            raise RuntimeError(
                "frontend dev server did not start; log tail: "
                + self._tail(self.frontend_log_path)
            )

    def stop_frontend(self) -> None:
        proc = self.frontend_proc
        self.frontend_proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if self._frontend_log_handle is not None:
            self._frontend_log_handle.close()
            self._frontend_log_handle = None

    def teardown(self) -> None:
        self.stop_frontend()
        self.stop_backend()
        try:
            _run(_drop_database(self.env, self.cp_db))
        finally:
            _run(_drop_database(self.env, self.biz_db))

    async def _execute(self, sql: str, *args) -> str | None:
        conn = await _admin_connect(self.env, self.biz_db)
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    def set_product_price(self, tenant_slug: str, sku_id: str, price_minor: int) -> None:
        import psycopg

        with psycopg.connect(
            host=HOST,
            port=PG_PORT,
            user=ADMIN,
            password=self.env["PG_ADMIN_PASSWORD"],
            dbname=self.biz_db,
            autocommit=True,
        ) as conn:
            conn.execute(
                "UPDATE catalog.products SET price_minor = %s, version = version + 1 "
                "WHERE tenant_id = %s AND sku_id = %s",
                (price_minor, self.tenants[tenant_slug], sku_id),
            )

    def counts(self) -> dict[str, int]:
        import psycopg

        with psycopg.connect(
            host=HOST,
            port=PG_PORT,
            user=ADMIN,
            password=self.env["PG_ADMIN_PASSWORD"],
            dbname=self.biz_db,
            autocommit=True,
        ) as conn:
            row = conn.execute(
                "SELECT "
                "(SELECT count(*) FROM agent.runs), "
                "(SELECT count(*) FROM agent.messages), "
                "(SELECT count(*) FROM agent.product_batches), "
                "(SELECT count(*) FROM agent.conversations)"
            ).fetchone()
        assert row is not None
        return {
            "runs": int(row[0]),
            "messages": int(row[1]),
            "batches": int(row[2]),
            "conversations": int(row[3]),
        }


@pytest.fixture(scope="session")
def e2e_test_env() -> dict[str, str]:
    if os.environ.get("CMH_TEST_STACK") != "1":
        pytest.skip("requires isolated cmh_local test stack (set CMH_TEST_STACK=1)")
    assert TEST_ENV_FILE.exists()
    env = read_env_file(TEST_ENV_FILE)
    assert env.get("COMPOSE_PROJECT_NAME") == "cmh_local"
    assert env.get("APP_ENV") == "test"
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "teststack.py"), "up"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    assert completed.returncode == 0, (completed.stdout + completed.stderr)[-1200:]
    yield env
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "teststack.py"), "stop"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    assert completed.returncode == 0, (completed.stdout + completed.stderr)[-1200:]


@pytest.fixture
def live_stack(e2e_test_env: dict[str, str], tmp_path: Path):
    stack = LiveStack(e2e_test_env, tmp_path)
    stack.setup()
    try:
        yield stack
    finally:
        stack.teardown()
