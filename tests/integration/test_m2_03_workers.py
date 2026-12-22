from __future__ import annotations

import asyncio
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_m2_02_outbox_kafka import (
    _run, _drop_database, _prepare_outbox_database, _ctx, _product_row, ROOT,
)
from app.commerce import CatalogService
from app.core.config import Settings
from app.iam.tenant import TenantContext, apply_tenant_context
from app.workers.consumer import EventInboxService
from app.workers.jobs import scan_jobs, run_job_id, replay_dead_job
from app.workers.celery_app import create_celery


def _env(env: dict[str, str], db_name: str, **extra: str) -> dict[str, str]:
    result = os.environ.copy()
    result.update({
        "PYTHONPATH": str(ROOT / "backend"),
        "PG_HOST": "127.0.0.1", "PG_PORT": "15432", "POSTGRES_DB": db_name,
        "PG_USER": "cm_app", "PG_APP_PASSWORD": env["PG_APP_PASSWORD"],
        "JOB_RUNNER_DB_USER": "cm_job_runner",
        "JOB_RUNNER_DB_PASSWORD": env["JOB_RUNNER_DB_PASSWORD"],
        "CELERY_BROKER_URL": f"redis://:{env['CACHE_PASSWORD']}@127.0.0.1:16379/2",
        "CELERY_TASK_ALWAYS_EAGER": "false",
        "JOB_LEASE_SECONDS": "1", "JOB_RETRY_BACKOFF_SEC": "0.2",
        "MODEL_MODE": "fixture", "ALLOW_PAID_LLM": "0",
    })
    result.update(extra)
    return result


def _settings(env: dict[str, str], db_name: str) -> Settings:
    return Settings(
        pg_host="127.0.0.1", pg_port=15432, postgres_db=db_name,
        pg_app_password=env["PG_APP_PASSWORD"],
        job_runner_db_password=env["JOB_RUNNER_DB_PASSWORD"],
        celery_broker_url=f"redis://:{env['CACHE_PASSWORD']}@127.0.0.1:16379/2",
        job_lease_seconds=1.0, job_retry_backoff_sec=0.2,
    )


@pytest.fixture
def worker_env(isolated_test_env: dict[str, str]):
    db_name = f"cmh_m203_{secrets.token_hex(4)}"
    data = _run(_prepare_outbox_database(isolated_test_env, db_name))
    data["env"] = isolated_test_env
    data["db_name"] = db_name
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


def _launch_worker(env: dict[str, str], db_name: str, **extra: str) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-m", "celery", "-A", "app.workers.celery_app:celery_app",
         "worker", "--pool=solo", "-c", "1", "-Q", "commercemind.jobs",
         "--loglevel=INFO", "--without-gossip", "--without-mingle", "--without-heartbeat"],
        cwd=str(ROOT / "backend"), env=_env(env, db_name, **extra),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    return proc


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill(); proc.wait(timeout=5)


async def _seed(env, db_name):
    engine = create_async_engine(Settings(
        pg_host="127.0.0.1", pg_port=15432, postgres_db=db_name,
        pg_app_password=env["PG_APP_PASSWORD"],
    ).sqlalchemy_url(), pool_size=2, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    ctx = _ctx({"tenant_a": None}, "tenant_a", "operator_a")  # replaced below
    return engine, factory


async def _query(env, db_name, sql, params=None):
    from sqlalchemy.engine import URL
    engine = create_async_engine(URL.create(
        "postgresql+asyncpg", username="cm_admin", password=env["PG_ADMIN_PASSWORD"],
        host="127.0.0.1", port=15432, database=db_name,
    ), pool_size=1, max_overflow=0)
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text(sql), params or {})
            await conn.commit()
            return result.all()
    finally:
        await engine.dispose()


def _event(tenant, sku, version, event_type="product.updated"):
    return {
        "schema_version": 1, "event_id": str(uuid4()), "event_type": event_type,
        "tenant_id": str(tenant), "entity_type": "product", "entity_id": sku,
        "source_version": version, "occurred_at": "2026-12-22T00:00:00+00:00",
        "payload": {"sku_id": sku, "version": version},
    }


async def _enqueue_and_import(data, row, event):
    env, db = data["env"], data["db_name"]
    engine = create_async_engine(Settings(
        pg_host="127.0.0.1", pg_port=15432, postgres_db=db,
        pg_app_password=env["PG_APP_PASSWORD"],
    ).sqlalchemy_url(), pool_size=1, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    ctx = _ctx(data, "tenant_a", "operator_a")
    try:
        async with factory() as session:
            async with session.begin():
                await CatalogService(factory).import_products(ctx, [row])
        service = EventInboxService(factory, dispatch=lambda jid: None)
        return await service.handle(event)
    finally:
        await engine.dispose()


def test_real_celery_dual_targets_inbox_dedup_and_lease_crash_recovery(worker_env, isolated_test_env):
    data = worker_env
    env, db = data["env"], data["db_name"]
    row = _product_row("SKU-A23", price_minor=500000)
    event = _event(data["tenant_a"], "SKU-A23", 1)
    async def scenario():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from app.core.config import Settings
        from app.workers.consumer import EventInboxService
        engine = create_async_engine(Settings(pg_host="127.0.0.1", pg_port=15432, postgres_db=db,
            pg_app_password=env["PG_APP_PASSWORD"]).sqlalchemy_url(), pool_size=1, max_overflow=0)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        ctx = _ctx(data, "tenant_a", "operator_a")
        app = create_celery(_settings(env, db))
        try:
            async with factory() as session:
                async with session.begin():
                    await CatalogService(factory).import_products(ctx, [row])
            svc = EventInboxService(factory, dispatch=lambda jid: app.send_task("commercemind.run_job", args=[jid]))
            first = await svc.handle(event)
            dup = await svc.handle(event)
            dup_group = await EventInboxService(factory).handle({**event, "consumer_group": "other-group"})
            assert first["duplicate"] is False and first["jobs_created"] == 2
            assert dup["duplicate"] is True and dup["jobs_created"] == 0
            # Same event in another group is recorded but jobs unique prevents duplicates.
            assert dup_group["duplicate"] is False and dup_group["jobs_created"] == 0
        finally:
            await engine.dispose()
    _run(scenario())
    # First real worker crashes immediately after target write (before completion).
    crashing = _launch_worker(env, db, CMH_TEST_CRASH_AFTER_WRITE="1")
    try:
        deadline = time.time() + 25
        crashed = False
        while time.time() < deadline:
            if crashing.poll() == 91:
                crashed = True; break
            time.sleep(0.25)
    finally:
        _stop(crashing)
    crash_out = crashing.stdout.read() if crashing.stdout else ""
    assert crashed, f"worker did not crash after write: {crash_out[-3000:]}"
    rows = _run(_query(env, db, "SELECT entity_id, version, deleted FROM workers.target_search_docs"))
    assert rows == [("SKU-A23", 1, False)]
    jobs = _run(_query(env, db, "SELECT target, status, execution_version, attempts FROM workers.jobs ORDER BY target"))
    assert len(jobs) == 2
    assert any(r[1] == "running" and r[2] == 1 and r[3] == 1 for r in jobs)
    # New version while worker is dead; restart and Beat scan recovers both.
    v2 = _event(data["tenant_a"], "SKU-A23", 2)
    async def update_and_enqueue():
        engine = create_async_engine(Settings(pg_host="127.0.0.1", pg_port=15432, postgres_db=db,
            pg_app_password=env["PG_APP_PASSWORD"]).sqlalchemy_url(), pool_size=1, max_overflow=0)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        ctx = _ctx(data, "tenant_a", "operator_a")
        try:
            async with factory() as s:
                async with s.begin():
                    await CatalogService(factory).import_products(ctx, [_product_row("SKU-A23", price_minor=600000)])
            await EventInboxService(factory).handle(v2)
        finally:
            await engine.dispose()
    _run(update_and_enqueue())
    time.sleep(1.2)
    worker = _launch_worker(env, db)
    try:
        async def dispatch_scan():
            settings = _settings(env, db)
            from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
            eng = create_async_engine(settings.job_runner_sqlalchemy_url(), pool_size=1, max_overflow=0)
            try:
                ids = await scan_jobs(async_sessionmaker(eng, expire_on_commit=False))
                return ids
            finally:
                await eng.dispose()
        app = create_celery(_settings(env, db))
        ids = _run(dispatch_scan())
        assert len(ids) >= 3
        for jid in ids:
            app.send_task("commercemind.run_job", args=[jid])
        deadline = time.time() + 30
        while time.time() < deadline:
            result = _run(_query(env, db,
                "SELECT status, count(*) FROM workers.jobs GROUP BY status ORDER BY status"))
            statuses = {r[0]: r[1] for r in result}
            if statuses.get("running", 0) == 0 and statuses.get("pending", 0) == 0 and statuses.get("failed", 0) == 0:
                break
            time.sleep(0.3)
        assert statuses.get("running", 0) == 0
    finally:
        _stop(worker)
    search = _run(_query(env, db, "SELECT entity_id, version, deleted FROM workers.target_search_docs"))
    milvus = _run(_query(env, db, "SELECT entity_id, version, deleted FROM workers.target_milvus_vectors"))
    assert search == [("SKU-A23", 2, False)]
    assert milvus == [("SKU-A23", 2, False)]
    progress = _run(_query(env, db, "SELECT target, contiguous_version FROM workers.progress ORDER BY target"))
    assert progress == [("milvus_vectors", 2), ("search_docs", 2)]
    statuses = _run(_query(env, db, "SELECT source_version, target, status, last_error FROM workers.jobs ORDER BY id"))
    old_v1 = [r for r in statuses if r[0] == 1]
    assert old_v1 and all(r[2] == "succeeded" or (r[2] == "dead" and r[3] == "StaleVersion") for r in old_v1)
    assert all(r[2] == "succeeded" for r in statuses if r[0] == 2)


def test_f12_delete_tombstone_old_replay_and_f11_broker_restart(worker_env):
    data = worker_env
    env, db = data["env"], data["db_name"]
    from sqlalchemy.ext.asyncio import create_async_engine
    async def seed_delete():
        engine = create_async_engine(Settings(pg_host="127.0.0.1", pg_port=15432, postgres_db=db,
            pg_app_password=env["PG_APP_PASSWORD"]).sqlalchemy_url(), pool_size=1, max_overflow=0)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        ctx = _ctx(data, "tenant_a", "operator_a")
        try:
            async with factory() as s:
                async with s.begin():
                    await CatalogService(factory).import_products(ctx, [_product_row("SKU-F12")])
            await EventInboxService(factory).handle(_event(data["tenant_a"], "SKU-F12", 1))
            # Emit deletion v2 + tombstone + event in one business transaction.
            async with factory() as s:
                async with s.begin():
                    await apply_tenant_context(s, ctx)
                    await s.execute(text(
                        "INSERT INTO workers.product_tombstones (tenant_id, sku_id, deleted_version) "
                        "VALUES (:t, 'SKU-F12', 2) ON CONFLICT (tenant_id, sku_id) DO UPDATE SET deleted_version=2"
                    ), {"t": data["tenant_a"]})
            await EventInboxService(factory).handle(_event(data["tenant_a"], "SKU-F12", 2, "product.deleted"))
            await EventInboxService(factory).handle(_event(data["tenant_a"], "SKU-F12", 2, "product.deleted"))
        finally:
            await engine.dispose()
    _run(seed_delete())
    # Stop real Redis broker, attempt dispatch -> jobs stay pending durably.
    stopped = subprocess.run([sys.executable, str(ROOT / "scripts" / "teststack.py"), "stop-redis"], capture_output=True, text=True, timeout=90)
    assert stopped.returncode == 0, stopped.stderr
    try:
        async def broker_down_commit():
            engine = create_async_engine(Settings(pg_host="127.0.0.1", pg_port=15432, postgres_db=db,
                pg_app_password=env["PG_APP_PASSWORD"]).sqlalchemy_url(), pool_size=1, max_overflow=0)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            try:
                await EventInboxService(factory, dispatch=lambda jid: (_ for _ in ()).throw(ConnectionError("broker down"))).handle(
                    _event(data["tenant_a"], "SKU-F12", 1, "product.updated"))
                # Fresh v1 job identity already exists for same target/op; use new version 3 as pending while broker down.
                await EventInboxService(factory, dispatch=lambda jid: (_ for _ in ()).throw(ConnectionError("broker down"))).handle(
                    _event(data["tenant_a"], "SKU-F12", 3, "product.updated"))
            finally:
                await engine.dispose()
        _run(broker_down_commit())
        jobs = _run(_query(env, db, "SELECT status, count(*) FROM workers.jobs WHERE source_version IN (1,2,3) GROUP BY status"))
        assert dict(jobs).get("pending", 0) >= 2
    finally:
        started = subprocess.run([sys.executable, str(ROOT / "scripts" / "teststack.py"), "start-redis"], capture_output=True, text=True, timeout=90)
        assert started.returncode == 0, started.stderr
    time.sleep(1.2)
    worker = _launch_worker(env, db)
    try:
        async def dispatch():
            settings = _settings(env, db)
            eng = create_async_engine(settings.job_runner_sqlalchemy_url(), pool_size=1, max_overflow=0)
            try:
                return await scan_jobs(async_sessionmaker(eng, expire_on_commit=False))
            finally:
                await eng.dispose()
        app = create_celery(_settings(env, db))
        for jid in _run(dispatch()):
            app.send_task("commercemind.run_job", args=[jid])
        deadline = time.time() + 30
        while time.time() < deadline:
            statuses = _run(_query(env, db, "SELECT status, count(*) FROM workers.jobs GROUP BY status"))
            m = dict(statuses)
            if m.get("pending", 0) == 0 and m.get("running", 0) == 0:
                break
            time.sleep(0.3)
        assert m.get("pending", 0) == 0 and m.get("running", 0) == 0
        # Replay a dead stale old version: tombstone blocks it.
        dead = _run(_query(env, db, "SELECT id FROM workers.jobs WHERE source_version = 1 AND status = 'dead' AND target = 'search_docs' LIMIT 1"))
        if dead:
            async def replay():
                eng = create_async_engine(_settings(env, db).job_runner_sqlalchemy_url(), pool_size=1, max_overflow=0)
                try:
                    from uuid import UUID
                    return await replay_dead_job(async_sessionmaker(eng, expire_on_commit=False), job_id=int(dead[0][0]), tenant_id=UUID(data["tenant_a"]))
                finally:
                    await eng.dispose()
            assert _run(replay()) is True
            app.send_task("commercemind.run_job", args=[int(dead[0][0])])
            time.sleep(2)
    finally:
        _stop(worker)
    for table in ("workers.target_search_docs", "workers.target_milvus_vectors"):
        rows = _run(_query(env, db, f"SELECT version, deleted FROM {table}"))
        assert rows == [(2, True)], (table, rows)
    stale = _run(_query(env, db, "SELECT status, last_error FROM workers.jobs WHERE source_version IN (1,3)"))
    assert all(r[0] == "dead" and r[1] in {"StaleVersion", "Tombstoned"} for r in stale), stale
