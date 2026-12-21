from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.engine import URL

from app.core.config import Settings
from app.main import create_app
from app.observability import SpanStore, create_span_writer_app, create_span_writer_pool
from app.commerce.seed import DEFAULT_SMOKE_PASSWORD, seed_smoke

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
ADMIN = "cm_admin"
BIZ_APP = "cm_app"
BIZ_MIGRATOR = "cm_migrator"
ORIGIN = "https://testserver"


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


async def _prepare_database(env: dict[str, str], db_name: str) -> dict[str, Any]:
    span_user = env.get("SPAN_WRITER_DB_USER", "cm_span_writer")
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f"CREATE DATABASE {_ident(db_name)} OWNER {_ident(BIZ_MIGRATOR)}")
        await admin.execute(
            f"GRANT CONNECT, TEMPORARY ON DATABASE {_ident(db_name)} "
            f"TO {_ident(BIZ_APP)}, {_ident(span_user)}"
        )
    finally:
        await admin.close()
    migrator = await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=BIZ_MIGRATOR,
        password=env["PG_MIGRATOR_PASSWORD"],
        database=db_name,
        timeout=5,
    )
    try:
        await migrator.execute(f"CREATE SCHEMA commerce AUTHORIZATION {BIZ_MIGRATOR}")
        await migrator.execute(f"GRANT USAGE ON SCHEMA commerce TO {BIZ_APP}")
    finally:
        await migrator.close()
    _run_alembic(env, db_name)
    admin_url = URL.create(
        "postgresql+asyncpg",
        username=ADMIN,
        password=env["PG_ADMIN_PASSWORD"],
        host=HOST,
        port=PORT,
        database=db_name,
    )
    await seed_smoke(admin_url, password=DEFAULT_SMOKE_PASSWORD)
    admin = await _admin_connect(env, db_name)
    try:
        tenant_a = str(
            await admin.fetchval("SELECT id FROM iam.tenants WHERE slug = 'shop-a'")
        )
    finally:
        await admin.close()
    return {"tenant_a": tenant_a}


@pytest.fixture
def span_env(isolated_test_env: dict[str, str]) -> dict[str, Any]:
    env = isolated_test_env
    biz_db = f"cmh_m003_{secrets.token_hex(4)}"
    ids = _run(_prepare_database(env, biz_db))
    try:
        yield {"env": env, "biz_db": biz_db, **ids}
    finally:
        _run(_drop_database(env, biz_db))


def _span_settings(data: dict[str, Any], **overrides) -> Settings:
    env = data["env"]
    values: dict[str, Any] = {
        "span_writer_db_host": HOST,
        "span_writer_db_port": PORT,
        "span_writer_db": data["biz_db"],
        "span_writer_db_user": env.get("SPAN_WRITER_DB_USER", "cm_span_writer"),
        "span_writer_db_password": SecretStr(env["SPAN_WRITER_DB_PASSWORD"]),
        "span_writer_pool_min_size": 1,
        "span_writer_pool_max_size": 2,
        "span_writer_pool_timeout_sec": 1.0,
        "span_writer_connect_timeout_sec": 5,
        "span_writer_queue_size": 32,
        "span_writer_batch_size": 8,
        "span_writer_flush_interval_sec": 0.05,
        "span_writer_max_body_bytes": 4096,
    }
    values.update(overrides)
    return Settings(**values)


def _business_settings(data: dict[str, Any], **overrides) -> Settings:
    env = data["env"]
    values: dict[str, Any] = {
        "app_env": "test",
        "pg_host": HOST,
        "pg_port": PORT,
        "postgres_db": data["biz_db"],
        "pg_user": BIZ_APP,
        "pg_app_password": SecretStr(env["PG_APP_PASSWORD"]),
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


def _span_writer_env(data: dict[str, Any], **overrides: str) -> dict[str, str]:
    env = data["env"]
    process_env = os.environ.copy()
    for key in list(process_env):
        if key.startswith("SPAN_WRITER_"):
            process_env.pop(key)
    process_env.update(
        {
            "SPAN_WRITER_DB_HOST": HOST,
            "SPAN_WRITER_DB_PORT": str(PORT),
            "SPAN_WRITER_DB": data["biz_db"],
            "SPAN_WRITER_DB_USER": env.get("SPAN_WRITER_DB_USER", "cm_span_writer"),
            "SPAN_WRITER_DB_PASSWORD": env["SPAN_WRITER_DB_PASSWORD"],
            "SPAN_WRITER_POOL_MIN_SIZE": "1",
            "SPAN_WRITER_POOL_MAX_SIZE": "2",
            "SPAN_WRITER_POOL_TIMEOUT_SEC": "1.0",
            "SPAN_WRITER_QUEUE_SIZE": "32",
            "SPAN_WRITER_BATCH_SIZE": "8",
            "SPAN_WRITER_FLUSH_INTERVAL_SEC": "0.05",
            "SPAN_WRITER_MAX_BODY_BYTES": "4096",
            "PYTHONUNBUFFERED": "1",
        }
    )
    process_env.update(overrides)
    return process_env


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return int(sock.getsockname()[1])


def _wait_http(url: str, proc: subprocess.Popen, log_path: Path, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"process exited rc={proc.returncode}; log: "
                + log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
            )
        try:
            with urllib.request.urlopen(url, timeout=1.0) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.15)
    raise RuntimeError(f"timeout waiting for {url}: {last}")


@contextmanager
def _running_span_writer(
    data: dict[str, Any], tmp_path: Path, *, bind_host: str = HOST, **env_overrides: str
):
    port = int(env_overrides.pop("PORT", _free_port()))
    log_path = tmp_path / f"span-writer-{port}.log"
    log_file = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            sys.executable,
            str(ROOT / "scripts" / "span_writer.py"),
            "--host",
            bind_host,
            "--port",
            str(port),
        ],
        cwd=ROOT,
        env=_span_writer_env(data, **env_overrides),
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    try:
        _wait_http(f"http://{HOST}:{port}/health/ready", proc, log_path)
        yield port
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_file.close()


def _json_payload(trace_id: str, *, start_index: int = 0, count: int = 1) -> dict[str, Any]:
    spans = []
    for index in range(count):
        span_id = f"{(start_index + index + 1):016x}"
        spans.append(
            {
                "traceId": trace_id,
                "spanId": span_id,
                "name": f"json-span-{start_index + index}",
                "kind": 1,
                "startTimeUnixNano": str(1_766_000_000_000_000_000 + index * 1_000_000),
                "endTimeUnixNano": str(1_766_000_000_005_000_000 + index * 1_000_000),
                "attributes": [
                    {"key": "cm.run_id", "value": {"stringValue": "run-json"}},
                    {"key": "password", "value": {"stringValue": "json-secret-value"}},
                    {"key": "keep", "value": {"intValue": "7"}},
                ],
            }
        )
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "json-svc"}}
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "manual", "version": "1.0"},
                        "spans": spans,
                    }
                ],
            }
        ]
    }


async def _db_span_count(env: dict[str, str], biz_db: str) -> int:
    conn = await _admin_connect(env, biz_db)
    try:
        return int(await conn.fetchval("SELECT count(*) FROM observe.spans"))
    finally:
        await conn.close()


async def _poll(predicate, timeout: float = 8.0, interval: float = 0.05) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("condition was not met before timeout")


def test_span_schema_partitions_and_least_privilege_grants(span_env):
    async def scenario():
        env = span_env["env"]
        admin = await _admin_connect(env, span_env["biz_db"])
        try:
            relkind = await admin.fetchval(
                "SELECT c.relkind::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'observe' AND c.relname = 'spans'"
            )
            assert relkind == "p"
            partitions = [
                row["relname"]
                for row in await admin.fetch(
                    "SELECT child.relname FROM pg_inherits i "
                    "JOIN pg_class parent ON parent.oid = i.inhparent "
                    "JOIN pg_namespace pn ON pn.oid = parent.relnamespace "
                    "JOIN pg_class child ON child.oid = i.inhrelid "
                    "WHERE pn.nspname = 'observe' AND parent.relname = 'spans'"
                )
            ]
            assert "spans_default" in partitions
            assert any(re.fullmatch(r"spans_\d{6}", name) for name in partitions)

            role = await admin.fetchrow(
                "SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolcanlogin "
                "FROM pg_roles WHERE rolname = 'cm_span_writer'"
            )
            assert role is not None
            assert role["rolcanlogin"] is True
            assert not role["rolsuper"] and not role["rolcreaterole"]
            assert not role["rolcreatedb"] and not role["rolbypassrls"]

            privileges = await admin.fetchrow(
                "SELECT "
                "has_table_privilege('cm_span_writer','observe.spans','SELECT') AS w_sel, "
                "has_table_privilege('cm_span_writer','observe.spans','INSERT') AS w_ins, "
                "has_table_privilege('cm_span_writer','observe.spans','UPDATE') AS w_upd, "
                "has_table_privilege('cm_span_writer','observe.spans','DELETE') AS w_del, "
                "has_table_privilege('cm_span_writer','observe.spans','TRUNCATE') AS w_trunc, "
                "has_schema_privilege('cm_span_writer','observe','USAGE') AS w_usage, "
                "has_schema_privilege('cm_span_writer','observe','CREATE') AS w_create, "
                "has_table_privilege('cm_app','observe.spans','SELECT') AS app_sel, "
                "has_table_privilege('cm_app','observe.spans','INSERT') AS app_ins, "
                "has_schema_privilege('cm_app','observe','USAGE') AS app_usage"
            )
            assert privileges["w_sel"] and privileges["w_ins"]
            assert not privileges["w_upd"] and not privileges["w_del"] and not privileges["w_trunc"]
            assert privileges["w_usage"] and not privileges["w_create"]
            assert not privileges["app_sel"] and not privileges["app_ins"] and not privileges["app_usage"]
        finally:
            await admin.close()

        span_user = env.get("SPAN_WRITER_DB_USER", "cm_span_writer")
        writer = await asyncpg.connect(
            host=HOST,
            port=PORT,
            user=span_user,
            password=env["SPAN_WRITER_DB_PASSWORD"],
            database=span_env["biz_db"],
            timeout=5,
        )
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await writer.execute("CREATE TABLE observe.evil (id integer)")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await writer.execute("UPDATE observe.spans SET name = 'tampered'")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await writer.execute("DELETE FROM observe.spans")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await writer.execute("SELECT count(*) FROM agent.conversations")
            assert await writer.fetchval("SELECT count(*) FROM observe.spans") == 0
        finally:
            await writer.close()

    _run(scenario())


def test_otel_sdk_and_json_spans_persist_and_can_be_queried(span_env, tmp_path):
    async def scenario():
        data = span_env
        with _running_span_writer(data, tmp_path) as port:
            base = f"http://{HOST}:{port}"
            # Real OTel SDK -> OTLP/HTTP protobuf -> Span Writer -> PostgreSQL.
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import SERVICE_NAME, Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
            from opentelemetry.trace import SpanKind, Status, StatusCode
            import requests

            direct_session = requests.Session()
            direct_session.trust_env = False
            provider = TracerProvider(
                resource=Resource.create({SERVICE_NAME: "commercemind-api"})
            )
            provider.add_span_processor(
                SimpleSpanProcessor(
                    OTLPSpanExporter(
                        endpoint=f"{base}/v1/traces",
                        timeout=3,
                        session=direct_session,
                    )
                )
            )
            tracer = provider.get_tracer("m0-03-e2e")
            secret_values = (
                "raw-secret-password-m003",
                "raw-tool-output-m003",
                "raw-event-secret-m003",
            )
            with tracer.start_as_current_span(
                "chat.turn",
                kind=SpanKind.SERVER,
                attributes={
                    "cm.tenant_id": data["tenant_a"],
                    "cm.run_id": "run-otlp-e2e",
                    "password": secret_values[0],
                    "tool_output": secret_values[1],
                    "attempt_count": 1,
                },
            ) as parent:
                trace_id = f"{parent.get_span_context().trace_id:032x}"
                parent_span_id = f"{parent.get_span_context().span_id:016x}"
                parent.set_status(Status(StatusCode.OK))
                with tracer.start_as_current_span(
                    "catalog.search",
                    kind=SpanKind.CLIENT,
                    attributes={"limit": 5},
                ) as child:
                    child_span_id = f"{child.get_span_context().span_id:016x}"
                    child.add_event(
                        "cache.miss",
                        {"api_key": secret_values[2], "cache": "products"},
                    )
                    child.set_attribute("error.type", "timeout")
                    child.set_status(Status(StatusCode.ERROR, "catalog timeout"))
            provider.force_flush(timeout_millis=5000)
            provider.shutdown()

            async def persisted() -> bool:
                return await _db_span_count(data["env"], data["biz_db"]) == 2

            await _poll(persisted)

            settings = _span_settings(data)
            pool = create_span_writer_pool(settings)
            await pool.open(wait=True, timeout=2.0)
            try:
                store = SpanStore(pool)
                spans = await store.get_trace(trace_id)
                assert len(spans) == 2
                by_name = {span["name"]: span for span in spans}
                parent = by_name["chat.turn"]
                child = by_name["catalog.search"]
                assert parent["parent_span_id"] is None
                assert parent["span_id"] == parent_span_id
                assert child["parent_span_id"] == parent_span_id
                assert child["span_id"] == child_span_id
                assert parent["kind"] == "SERVER"
                assert child["kind"] == "CLIENT"
                assert parent["status_code"] == "OK"
                assert child["status_code"] == "ERROR"
                assert child["status_message"] == "catalog timeout"
                assert parent["service_name"] == "commercemind-api"
                assert parent["scope_name"] == "m0-03-e2e"
                assert str(parent["tenant_id"]) == data["tenant_a"]
                assert parent["run_id"] == "run-otlp-e2e"
                assert parent["duration_ms"] >= 0
                assert parent["attributes"]["password"] == "[REDACTED]"
                assert parent["attributes"]["tool_output"] == "[REDACTED]"
                assert parent["attributes"]["attempt_count"] == 1
                assert child["attributes"]["limit"] == 5
                assert child["events"][0]["name"] == "cache.miss"
                assert child["events"][0]["attributes"]["api_key"] == "[REDACTED]"
                dumped = json.dumps(spans, ensure_ascii=False)
                for secret in secret_values:
                    assert secret not in dumped
                recent = await store.list_recent(10)
                assert len(recent) == 2
                assert await store.count() == 2
            finally:
                await pool.close()

            # JSON OTLP path + duplicate idempotency + bounded input validation.
            json_trace = "f" * 32
            payload = _json_payload(json_trace)
            async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
                first = await client.post(
                    f"{base}/v1/traces",
                    json=payload,
                    headers={"Content-Type": "application/json"},
                )
                assert first.status_code == 200
                assert first.headers["x-request-id"]
                assert first.json() == {}
                duplicate = await client.post(
                    f"{base}/v1/traces",
                    json=payload,
                    headers={"Content-Type": "application/json"},
                )
                assert duplicate.status_code == 200
                invalid = await client.post(
                    f"{base}/v1/traces",
                    content=b"not-json",
                    headers={"Content-Type": "application/json"},
                )
                assert invalid.status_code == 400
                assert invalid.json()["error"]["code"] == "INVALID_OTLP_PAYLOAD"
                oversized = await client.post(
                    f"{base}/v1/traces",
                    content=b"x" * 5000,
                    headers={"Content-Type": "application/json"},
                )
                assert oversized.status_code == 413
                assert oversized.json()["error"]["code"] == "SPAN_PAYLOAD_TOO_LARGE"

            async def json_persisted() -> bool:
                return await _db_span_count(data["env"], data["biz_db"]) == 3

            await _poll(json_persisted)
            async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
                stats = (await client.get(f"{base}/internal/stats")).json()
            assert stats["persisted_spans"] == 3
            assert stats["duplicate_spans"] == 1
            assert stats["queue_rejected_spans"] == 0
            assert stats["write_failures"] == 0

            pool = create_span_writer_pool(settings)
            await pool.open(wait=True, timeout=2.0)
            try:
                json_spans = await SpanStore(pool).get_trace(json_trace)
            finally:
                await pool.close()
            assert len(json_spans) == 1
            assert json_spans[0]["attributes"]["password"] == "[REDACTED]"
            assert json_spans[0]["attributes"]["keep"] == 7

            # Query CLI uses the same read-only role and never prints secrets.
            query_env = _span_writer_env(data)
            query = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "query_spans.py"),
                    "--trace-id",
                    trace_id,
                ],
                cwd=ROOT,
                env=query_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert query.returncode == 0, query.stderr
            parsed = json.loads(query.stdout)
            assert parsed["trace_id"] == trace_id
            assert parsed["count"] == 2
            assert {span["name"] for span in parsed["spans"]} == {
                "chat.turn",
                "catalog.search",
            }
            for secret in secret_values:
                assert secret not in query.stdout
            assert data["env"]["SPAN_WRITER_DB_PASSWORD"] not in query.stdout
            bad_query = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "query_spans.py"), "--trace-id", "xyz"],
                cwd=ROOT,
                env=query_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert bad_query.returncode == 2

    _run(scenario())


def test_writer_bounded_queue_and_failure_is_isolated_from_business_pool(span_env):
    async def scenario():
        data = span_env
        writer_settings = _span_settings(
            data,
            span_writer_queue_size=4,
            span_writer_batch_size=2,
            span_writer_flush_interval_sec=0.05,
        )
        writer_app = create_span_writer_app(writer_settings)
        business_app = create_app(_business_settings(data))

        async with writer_app.router.lifespan_context(writer_app):
            writer_transport = httpx.ASGITransport(app=writer_app)
            async with httpx.AsyncClient(
                transport=writer_transport, base_url="http://span-writer"
            ) as writer_client, business_app.router.lifespan_context(business_app):
                biz_transport = httpx.ASGITransport(app=business_app)
                async with httpx.AsyncClient(
                    transport=biz_transport, base_url=ORIGIN
                ) as biz_client:
                    admin = await _admin_connect(data["env"], data["biz_db"])
                    lock_tx = admin.transaction()
                    await lock_tx.start()
                    try:
                        await admin.execute(
                            "LOCK TABLE observe.spans IN ACCESS EXCLUSIVE MODE"
                        )
                        # Worker consumes one batch and blocks on the table lock;
                        # the bounded queue must reject excess without waiting.
                        first_trace = secrets.token_hex(16)
                        first = await writer_client.post(
                            "/v1/traces",
                            json=_json_payload(first_trace, count=4),
                            headers={"Content-Type": "application/json"},
                        )
                        assert first.status_code == 200
                        await asyncio.sleep(0.1)
                        started = time.monotonic()
                        second_trace = secrets.token_hex(16)
                        second = await writer_client.post(
                            "/v1/traces",
                            json=_json_payload(second_trace, start_index=10, count=4),
                            headers={"Content-Type": "application/json"},
                        )
                        elapsed = time.monotonic() - started
                        assert second.status_code == 200
                        assert elapsed < 1.5
                        assert second.json()["partialSuccess"]["rejectedSpans"] >= 1
                        stats = (await writer_client.get("/internal/stats")).json()
                        assert stats["queue_depth"] <= 4
                        assert stats["queue_rejected_spans"] >= 1
                        assert stats["dropped_spans"] >= 1
                        assert stats["persisted_spans"] == 0
                        assert stats["worker_running"] is True
                        assert stats["queue_capacity"] == 4

                        # Business API uses its own cm_app pool and stays healthy.
                        ready = await biz_client.get("/health/ready")
                        assert ready.status_code == 200
                        login = await biz_client.post(
                            "/api/v1/auth/login",
                            json={
                                "email": "buyer-a@example.test",
                                "password": DEFAULT_SMOKE_PASSWORD,
                                "tenant_id": data["tenant_a"],
                            },
                            headers={"Origin": ORIGIN},
                        )
                        assert login.status_code == 200
                        assert login.json()["active_tenant"]["slug"] == "shop-a"
                        conns = {
                            row["usename"]: int(row["count"])
                            for row in await admin.fetch(
                                "SELECT usename, count(*) FROM pg_stat_activity "
                                "WHERE datname = $1 AND usename IN ('cm_app', 'cm_span_writer') "
                                "GROUP BY usename",
                                data["biz_db"],
                            )
                        }
                        assert 1 <= conns.get("cm_span_writer", 0) <= 2
                        assert conns.get("cm_app", 0) >= 1
                    finally:
                        await lock_tx.rollback()
                        await admin.close()

                    # After releasing the lock the queued spans persist and
                    # accepted + dropped reconciles with received spans.
                    async def drained() -> bool:
                        stats = (await writer_client.get("/internal/stats")).json()
                        return (
                            stats["queue_depth"] == 0
                            and stats["persisted_spans"] >= 4
                            and stats["persisted_spans"] + stats["dropped_spans"]
                            == stats["received_spans"]
                        )

                    await _poll(drained)
                    stats_after = (await writer_client.get("/internal/stats")).json()
                    db_count = await _db_span_count(data["env"], data["biz_db"])
                    assert db_count == stats_after["persisted_spans"]

                    # Inject writer DB permission failure: batches are dropped,
                    # while business auth/readiness continues unaffected.
                    admin = await _admin_connect(data["env"], data["biz_db"])
                    try:
                        await admin.execute(
                            "REVOKE INSERT ON ALL TABLES IN SCHEMA observe FROM cm_span_writer"
                        )
                        before_fail = (await writer_client.get("/internal/stats")).json()
                        fail_trace = secrets.token_hex(16)
                        attempt = await writer_client.post(
                            "/v1/traces",
                            json=_json_payload(fail_trace, count=1),
                            headers={"Content-Type": "application/json"},
                        )
                        assert attempt.status_code == 200

                        async def failed() -> bool:
                            current = (await writer_client.get("/internal/stats")).json()
                            return (
                                current["write_failures"] >= 1
                                and current["failed_spans"] >= 1
                                and current["dropped_spans"] > before_fail["dropped_spans"]
                            )

                        await _poll(failed)
                        assert (await biz_client.get("/health/ready")).status_code == 200
                        relogin = await biz_client.post(
                            "/api/v1/auth/login",
                            json={
                                "email": "buyer-a@example.test",
                                "password": DEFAULT_SMOKE_PASSWORD,
                                "tenant_id": data["tenant_a"],
                            },
                            headers={"Origin": ORIGIN},
                        )
                        assert relogin.status_code == 200
                        assert await _db_span_count(data["env"], data["biz_db"]) == db_count
                    finally:
                        await admin.execute(
                            "GRANT INSERT ON ALL TABLES IN SCHEMA observe TO cm_span_writer"
                        )
                        await admin.close()

                    recovery_trace = secrets.token_hex(16)
                    recovered = await writer_client.post(
                        "/v1/traces",
                        json=_json_payload(recovery_trace, count=1),
                        headers={"Content-Type": "application/json"},
                    )
                    assert recovered.status_code == 200

                    async def recovered_done() -> bool:
                        return (
                            await _db_span_count(data["env"], data["biz_db"])
                            > db_count
                        )

                    await _poll(recovered_done)
                    assert (
                        await writer_client.get("/health/ready")
                    ).status_code == 200

    _run(scenario())


def test_api_otel_middleware_reaches_writer_and_collector_outage_is_isolated(span_env, tmp_path):
    async def scenario():
        data = span_env
        with _running_span_writer(data, tmp_path) as port:
            settings = _business_settings(
                data,
                telemetry_enabled=True,
                otel_exporter_otlp_endpoint=f"http://{HOST}:{port}",
                otel_service_name="commercemind-api-e2e",
                otel_exporter_timeout_sec=2.0,
            )
            app = create_app(settings)
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url=ORIGIN
                ) as client:
                    live = await client.get(
                        "/health/live", headers={"X-Request-ID": "req-otel-live"}
                    )
                    assert live.status_code == 200
                    missing = await client.get("/api/v1/not-found-for-trace")
                    assert missing.status_code == 404
            # lifespan shutdown flushes BatchSpanProcessor -> OTLP HTTP -> Writer
            async def spans_ready() -> bool:
                count = await _db_span_count(data["env"], data["biz_db"])
                return count >= 2

            await _poll(spans_ready)
            pool = create_span_writer_pool(_span_settings(data))
            await pool.open(wait=True, timeout=2.0)
            try:
                spans = await SpanStore(pool).list_recent(20)
            finally:
                await pool.close()
            ours = [span for span in spans if span["service_name"] == "commercemind-api-e2e"]
            assert len(ours) >= 2
            by_name = {span["name"]: span for span in ours}
            assert "GET /health/live" in by_name
            live_span = by_name["GET /health/live"]
            assert live_span["attributes"]["http.request.method"] == "GET"
            assert live_span["attributes"]["http.route"] == "/health/live"
            assert live_span["attributes"]["http.response.status_code"] == 200
            assert live_span["attributes"]["cm.request_id"] == "req-otel-live"
            assert live_span["kind"] == "SERVER"
            assert live_span["trace_id"] and len(live_span["trace_id"]) == 32
            assert "GET /api/v1/not-found-for-trace" in by_name
            not_found = by_name["GET /api/v1/not-found-for-trace"]
            assert not_found["attributes"]["http.response.status_code"] == 404

            # Writer/Collector outage: API request is not blocked or failed and
            # shutdown is bounded by exporter timeout.
            outage_settings = _business_settings(
                data,
                telemetry_enabled=True,
                otel_exporter_otlp_endpoint=f"http://{HOST}:{_free_port()}",
                otel_service_name="commercemind-api-outage",
                otel_exporter_timeout_sec=0.2,
            )
            outage_app = create_app(outage_settings)
            started = time.monotonic()
            async with outage_app.router.lifespan_context(outage_app):
                transport = httpx.ASGITransport(app=outage_app)
                async with httpx.AsyncClient(
                    transport=transport, base_url=ORIGIN
                ) as client:
                    response = await client.get("/health/live")
                    assert response.status_code == 200
                    assert time.monotonic() - started < 2.0
            assert time.monotonic() - started < 2.5

    _run(scenario())

@contextmanager
def _running_collector(writer_port: int, tmp_path: Path):
    http_port = _free_port()
    grpc_port = _free_port()
    while grpc_port == http_port:
        grpc_port = _free_port()
    name = f"cmh_local_m003_collector_{secrets.token_hex(3)}"
    config_path = (ROOT / "infra" / "config" / "otel" / "config.yaml").as_posix()
    command = [
        "docker",
        "run",
        "-d",
        "--rm",
        "--pull=never",
        "--name",
        name,
        "--add-host=host.docker.internal:host-gateway",
        "-p",
        f"127.0.0.1:{http_port}:4318",
        "-p",
        f"127.0.0.1:{grpc_port}:4317",
        "-e",
        f"SPAN_WRITER_OTLP_ENDPOINT=http://host.docker.internal:{writer_port}",
        "-v",
        f"{config_path}:/etc/otelcol/config.yaml:ro",
        "otel/opentelemetry-collector-contrib:0.167.0",
        "--config=/etc/otelcol/config.yaml",
    ]
    started = subprocess.run(
        command, capture_output=True, text=True, timeout=45, check=False
    )
    if started.returncode != 0:
        raise RuntimeError(f"collector start failed: {started.stderr[-1000:]}")
    try:
        deadline = time.time() + 20
        ready = False
        while time.time() < deadline:
            probe = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Running}}", name],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if probe.returncode == 0 and probe.stdout.strip() == "true":
                try:
                    with socket.create_connection((HOST, http_port), timeout=0.5):
                        ready = True
                        break
                except OSError:
                    pass
            elif probe.returncode == 0:
                break
            time.sleep(0.15)
        if not ready:
            logs = subprocess.run(
                ["docker", "logs", "--tail", "60", name],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            raise RuntimeError(
                "collector did not become reachable: "
                + (logs.stdout + logs.stderr)[-1400:]
            )
        yield http_port
    finally:
        subprocess.run(
            ["docker", "rm", "-f", name],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )


def test_otel_sdk_through_real_collector_container_to_writer(span_env, tmp_path):
    async def scenario():
        data = span_env
        # Collector containers reach host services through host.docker.internal;
        # bind the temporary Writer on all interfaces for this isolated test.
        with _running_span_writer(data, tmp_path, bind_host="0.0.0.0") as writer_port:
            with _running_collector(writer_port, tmp_path) as collector_http_port:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )
                from opentelemetry.sdk.resources import SERVICE_NAME, Resource
                from opentelemetry.sdk.trace import TracerProvider
                from opentelemetry.sdk.trace.export import SimpleSpanProcessor
                from opentelemetry.trace import SpanKind, Status, StatusCode
                import requests

                session = requests.Session()
                session.trust_env = False
                provider = TracerProvider(
                    resource=Resource.create({SERVICE_NAME: "commercemind-collector-e2e"})
                )
                provider.add_span_processor(
                    SimpleSpanProcessor(
                        OTLPSpanExporter(
                            endpoint=f"http://{HOST}:{collector_http_port}/v1/traces",
                            timeout=3,
                            session=session,
                        )
                    )
                )
                tracer = provider.get_tracer("collector-e2e")
                with tracer.start_as_current_span(
                    "chat.turn",
                    kind=SpanKind.SERVER,
                    attributes={
                        "cm.run_id": "run-collector-e2e",
                        "password": "collector-secret-value",
                    },
                ) as span:
                    trace_id = f"{span.get_span_context().trace_id:032x}"
                    span.set_status(Status(StatusCode.ERROR, "collector test error"))
                provider.force_flush(timeout_millis=8000)
                provider.shutdown()

                async def persisted() -> bool:
                    conn = await _admin_connect(data["env"], data["biz_db"])
                    try:
                        count = await conn.fetchval(
                            "SELECT count(*) FROM observe.spans WHERE trace_id = $1",
                            trace_id,
                        )
                        return int(count) == 1
                    finally:
                        await conn.close()

                await _poll(persisted, timeout=12.0)

        pool = create_span_writer_pool(_span_settings(data))
        await pool.open(wait=True, timeout=2.0)
        try:
            spans = await SpanStore(pool).get_trace(trace_id)
        finally:
            await pool.close()
        assert len(spans) == 1
        stored = spans[0]
        assert stored["name"] == "chat.turn"
        assert stored["kind"] == "SERVER"
        assert stored["service_name"] == "commercemind-collector-e2e"
        assert stored["status_code"] == "ERROR"
        assert stored["status_message"] == "collector test error"
        assert stored["run_id"] == "run-collector-e2e"
        assert stored["attributes"]["password"] == "[REDACTED]"
        assert "collector-secret-value" not in json.dumps(spans, ensure_ascii=False)

    _run(scenario())

