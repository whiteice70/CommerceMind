"""Inbox/jobs persistence, lease worker execution and versioned targets.

All timestamps are UTC. Jobs are deduplicated by tenant/entity/version/target/
operation; a worker claim increments ``execution_version`` and completion only
updates the row when that version still matches. Target writes are conditional
on version and refuse writes after a tombstone, so an old retry or a paused
worker can never resurrect or overwrite a newer result.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.iam.tenant import TenantContext, apply_tenant_context

TARGETS = ("search_docs", "milvus_vectors")
_VECTOR_RELEVANT_FIELDS = frozenset({"created", "title", "category", "attributes"})
TARGET_TABLES = {
    "search_docs": "workers.target_search_docs",
    "milvus_vectors": "workers.target_milvus_vectors",
}


class JobError(RuntimeError):
    pass


@dataclass(frozen=True)
class JobClaim:
    id: int
    tenant_id: UUID
    entity_type: str
    entity_id: str
    source_version: int
    target: str
    operation: str
    execution_version: int
    attempts: int
    max_attempts: int


@dataclass(frozen=True)
class ExecutionOutcome:
    job_id: int
    status: str
    execution_version: int
    wrote: bool
    already_verified: bool
    reason: str | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def target_for_event(
    event_type: str, payload: Mapping[str, Any] | None = None
) -> tuple[str, ...]:
    if event_type == "product.updated":
        fields = payload.get("changed_fields") if isinstance(payload, Mapping) else None
        if isinstance(fields, (list, tuple)) and fields:
            if not (set(str(field) for field in fields) & _VECTOR_RELEVANT_FIELDS):
                # Price/stock/memory/status changes still affect ES filters but
                # do not change the vector content or its filter fields.
                return ("search_docs",)
        return TARGETS
    if event_type == "inventory.changed":
        return ("search_docs",)
    if event_type.startswith("product.") or event_type.startswith("knowledge."):
        return TARGETS
    return ()


def operation_for_event(event_type: str) -> str:
    if event_type in {"product.deleted", "product.unpublished", "knowledge.withdrawn", "knowledge.deleted"}:
        return "delete"
    return "upsert"


async def accept_event_to_inbox_and_jobs(
    session: AsyncSession,
    *,
    consumer_group: str,
    event: Mapping[str, Any],
) -> dict[str, Any]:
    """Persist inbox dedup and jobs in the caller's transaction.

    Consumer offset is committed by ``KafkaEventConsumer`` only after this
    transaction commits. A duplicate event in the same group creates no jobs.
    """
    tenant_id = UUID(str(event["tenant_id"]))
    event_id = UUID(str(event["event_id"]))
    event_type = str(event["event_type"])
    entity_type = str(event["entity_type"])
    entity_id = str(event["entity_id"])
    version = int(event["source_version"])
    payload = event["payload"]
    if not isinstance(payload, dict):
        raise JobError("event payload must be an object")
    inserted = await session.execute(
        text(
            "INSERT INTO workers.inbox "
            "(consumer_group, event_id, tenant_id, event_type, entity_type, "
            "entity_id, source_version, payload) "
            "VALUES (:g, :e, :t, :et, :tpe, :eid, :v, CAST(:p AS jsonb)) "
            "ON CONFLICT (consumer_group, event_id) DO NOTHING RETURNING id"
        ),
        {
            "g": consumer_group,
            "e": event_id,
            "t": tenant_id,
            "et": event_type,
            "tpe": entity_type,
            "eid": entity_id,
            "v": version,
            "p": json.dumps(payload, ensure_ascii=False),
        },
    )
    if inserted.first() is None:
        return {"duplicate": True, "jobs_created": 0, "job_ids": []}
    op = operation_for_event(event_type)
    job_ids: list[int] = []
    for target in target_for_event(event_type, payload):
        row = await session.execute(
            text(
                "INSERT INTO workers.jobs "
                "(tenant_id, entity_type, entity_id, source_version, target, "
                "operation, max_attempts) "
                "VALUES (:t, :tpe, :eid, :v, :target, :op, :max_attempts) "
                "ON CONFLICT (tenant_id, entity_type, entity_id, source_version, "
                "target, operation) DO NOTHING RETURNING id"
            ),
            {
                "t": tenant_id,
                "tpe": entity_type,
                "eid": entity_id,
                "v": version,
                "target": target,
                "op": op,
                "max_attempts": 3,
            },
        )
        job = row.first()
        if job is not None:
            job_ids.append(int(job[0]))
    return {"duplicate": False, "jobs_created": len(job_ids), "job_ids": job_ids}


async def claim_next_job(
    session: AsyncSession,
    *,
    worker_id: str,
    lease_seconds: float,
    now: datetime | None = None,
) -> JobClaim | None:
    """Claim one due job; failed/expired jobs become claimable again."""
    current = now or _now()
    lease_until = current + timedelta(seconds=lease_seconds)
    async with session.begin():
        # Running jobs whose lease expired are eligible only while attempts
        # remain; exhausted rows are marked dead.
        await session.execute(
            text(
                "UPDATE workers.jobs SET status = 'dead', claimed_by = NULL, "
                "lease_until = NULL, last_error = 'LeaseExpired', updated_at = now() "
                "WHERE status = 'running' AND lease_until < :now "
                "AND attempts >= max_attempts"
            ),
            {"now": current},
        )
        row = await session.execute(
            text(
                "WITH candidate AS ("
                " SELECT id FROM workers.jobs "
                " WHERE (status IN ('pending', 'failed') AND next_run_at <= :now "
                "        AND attempts < max_attempts)"
                "    OR (status = 'running' AND lease_until < :now "
                "        AND attempts < max_attempts)"
                " ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1"
                ") "
                "UPDATE workers.jobs j SET status = 'running', "
                "claimed_by = :worker, lease_until = :lease, "
                "execution_version = j.execution_version + 1, "
                "attempts = j.attempts + 1, updated_at = now() "
                "FROM candidate WHERE j.id = candidate.id "
                "RETURNING j.id, j.tenant_id, j.entity_type, j.entity_id, "
                "j.source_version, j.target, j.operation, j.execution_version, "
                "j.attempts, j.max_attempts"
            ),
            {"worker": worker_id, "lease": lease_until, "now": current},
        )
        record = row.first()
    if record is None:
        return None
    return JobClaim(
        id=int(record[0]),
        tenant_id=record[1],
        entity_type=record[2],
        entity_id=record[3],
        source_version=int(record[4]),
        target=record[5],
        operation=record[6],
        execution_version=int(record[7]),
        attempts=int(record[8]),
        max_attempts=int(record[9]),
    )


async def claim_job_by_id(
    session: AsyncSession, *, job_id: int, worker_id: str, lease_seconds: float,
    now: datetime | None = None,
) -> JobClaim | None:
    current = now or _now()
    lease_until = current + timedelta(seconds=lease_seconds)
    async with session.begin():
        await session.execute(
            text(
                "UPDATE workers.jobs SET status = 'dead', claimed_by = NULL, "
                "lease_until = NULL, last_error = 'LeaseExpired', updated_at = now() "
                "WHERE id = :id AND status = 'running' AND lease_until < :now "
                "AND attempts >= max_attempts"
            ),
            {"id": job_id, "now": current},
        )
        row = await session.execute(
            text(
                "UPDATE workers.jobs j SET status = 'running', claimed_by = :worker, "
                "lease_until = :lease, execution_version = execution_version + 1, "
                "attempts = attempts + 1, updated_at = now() "
                "WHERE j.id = :id AND j.attempts < j.max_attempts AND ("
                "(j.status IN ('pending', 'failed') AND j.next_run_at <= :now) OR "
                "(j.status = 'running' AND j.lease_until < :now)) "
                "RETURNING j.id, j.tenant_id, j.entity_type, j.entity_id, "
                "j.source_version, j.target, j.operation, j.execution_version, "
                "j.attempts, j.max_attempts"
            ),
            {"id": job_id, "worker": worker_id, "lease": lease_until, "now": current},
        )
        record = row.first()
    if record is None:
        return None
    return JobClaim(
        id=int(record[0]), tenant_id=record[1], entity_type=record[2],
        entity_id=record[3], source_version=int(record[4]), target=record[5],
        operation=record[6], execution_version=int(record[7]),
        attempts=int(record[8]), max_attempts=int(record[9]),
    )


async def run_job_id(settings: Settings, job_id: int, *, worker_id: str | None = None) -> dict[str, Any]:
    """Worker entry: claim one specific job, execute, retry or dead-letter."""
    from sqlalchemy.ext.asyncio import create_async_engine
    engine = create_async_engine(
        settings.job_runner_sqlalchemy_url(), pool_size=settings.job_runner_pool_size,
        max_overflow=0, pool_timeout=settings.job_connect_timeout_sec,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            claim = await claim_job_by_id(
                session, job_id=job_id, worker_id=worker_id or f"worker-{os.getpid()}",
                lease_seconds=settings.job_lease_seconds,
            )
        if claim is None:
            return {"job_id": job_id, "status": "not_claimed"}
        crash = os.environ.get("CMH_TEST_CRASH_AFTER_WRITE") == "1"
        if crash:
            os.environ.pop("CMH_TEST_CRASH_AFTER_WRITE", None)
        try:
            outcome = await execute_claim(
                factory, claim, crash_after_write=crash, settings=settings
            )
        except Exception as exc:  # noqa: BLE001 - bounded retry/dead-letter
            status = await mark_claim_failed(
                factory, claim, type(exc).__name__,
                backoff_seconds=settings.job_retry_backoff_sec,
            )
            return {"job_id": claim.id, "status": status, "error": type(exc).__name__}
        return {"job_id": claim.id, "status": outcome.status, "wrote": outcome.wrote,
                "already_verified": outcome.already_verified, "reason": outcome.reason}
    finally:
        await engine.dispose()


async def _apply_target(
    session: AsyncSession,
    claim: JobClaim,
    snapshot: Mapping[str, Any],
) -> tuple[bool, bool]:
    """Apply conditional versioned write; returns (wrote, already_verified)."""
    table = TARGET_TABLES[claim.target]
    existing = (
        await session.execute(
            text(
                f"SELECT version, deleted FROM {table} "
                "WHERE tenant_id = :t AND entity_id = :e"
            ),
            {"t": claim.tenant_id, "e": claim.entity_id},
        )
    ).first()
    payload_column = "document" if claim.target == "search_docs" else "vector"
    if claim.target == "search_docs":
        payload = snapshot
    elif "document_id" in snapshot:
        payload = {
            "text": snapshot.get("title", ""),
            "document_id": snapshot.get("document_id"),
            "version": snapshot.get("version"),
            "chunk_count": snapshot.get("chunk_count", 0),
        }
    else:
        payload = {"text": snapshot.get("title", ""), "price_minor": snapshot.get("price_minor")}
    if claim.operation == "delete":
        if existing is not None and (existing[1] or int(existing[0]) > claim.source_version):
            return False, bool(existing[1])
        await session.execute(
            text(
                f"INSERT INTO {table} (tenant_id, entity_id, version, "
                f"{payload_column}, deleted) VALUES (:t, :e, :v, "
                "CAST(:p AS jsonb), true) "
                "ON CONFLICT (tenant_id, entity_id) DO UPDATE SET "
                "version = EXCLUDED.version, deleted = true, "
                f"{payload_column} = EXCLUDED.{payload_column}, updated_at = now() "
                "WHERE " + table + ".version <= EXCLUDED.version"
            ),
            {"t": claim.tenant_id, "e": claim.entity_id, "v": claim.source_version, "p": json.dumps(payload, ensure_ascii=False)},
        )
        return True, False
    if existing is not None:
        if existing[1]:
            return False, False
        if int(existing[0]) >= claim.source_version:
            return False, int(existing[0]) == claim.source_version
    await session.execute(
        text(
            f"INSERT INTO {table} (tenant_id, entity_id, version, "
            f"{payload_column}, deleted) VALUES (:t, :e, :v, CAST(:p AS jsonb), false) "
            "ON CONFLICT (tenant_id, entity_id) DO UPDATE SET "
            "version = EXCLUDED.version, "
            f"{payload_column} = EXCLUDED.{payload_column}, deleted = false, "
            "updated_at = now() "
            "WHERE " + table + ".version < EXCLUDED.version "
            "AND " + table + ".deleted = false"
        ),
        {"t": claim.tenant_id, "e": claim.entity_id, "v": claim.source_version, "p": json.dumps(payload, ensure_ascii=False)},
    )
    return True, False


async def _advance_progress(session: AsyncSession, claim: JobClaim) -> int:
    row = (
        await session.execute(
            text(
                "SELECT contiguous_version FROM workers.progress "
                "WHERE tenant_id = :t AND entity_type = :tpe AND entity_id = :e "
                "AND target = :target FOR UPDATE"
            ),
            {"t": claim.tenant_id, "tpe": claim.entity_type, "e": claim.entity_id, "target": claim.target},
        )
    ).first()
    current = int(row[0]) if row else 0
    while True:
        nxt = (
            await session.execute(
                text(
                    "SELECT 1 FROM workers.jobs WHERE tenant_id = :t "
                    "AND entity_type = :tpe AND entity_id = :e AND target = :target "
                    "AND source_version = :v AND status = 'succeeded' LIMIT 1"
                ),
                {"t": claim.tenant_id, "tpe": claim.entity_type, "e": claim.entity_id, "target": claim.target, "v": current + 1},
            )
        ).first()
        if nxt is None:
            break
        current += 1
    if row is None:
        await session.execute(
            text(
                "INSERT INTO workers.progress (tenant_id, entity_type, entity_id, "
                "target, contiguous_version) VALUES (:t, :tpe, :e, :target, :v)"
            ),
            {"t": claim.tenant_id, "tpe": claim.entity_type, "e": claim.entity_id, "target": claim.target, "v": current},
        )
    elif current > int(row[0]):
        await session.execute(
            text(
                "UPDATE workers.progress SET contiguous_version = :v, updated_at = now() "
                "WHERE tenant_id = :t AND entity_type = :tpe AND entity_id = :e AND target = :target"
            ),
            {"t": claim.tenant_id, "tpe": claim.entity_type, "e": claim.entity_id, "target": claim.target, "v": current},
        )
    return current


async def execute_claim(
    session_factory: async_sessionmaker[AsyncSession],
    claim: JobClaim,
    *,
    crash_after_write: bool = False,
    settings: Settings | None = None,
) -> ExecutionOutcome:
    """Execute one claimed job using a system role and explicit tenant context."""
    context = TenantContext(tenant_id=claim.tenant_id, user_id=None, request_id="worker")
    rejection: str | None = None
    wrote = False
    already = False
    snapshot: dict[str, Any] = {}
    real_mode = bool(
        settings is not None
        and getattr(settings, "index_real_targets", False)
        and claim.entity_type == "product"
    )
    real_product: Any | None = None
    async with session_factory() as session:
        async with session.begin():
            await apply_tenant_context(session, context)
            tenant = (await session.execute(text("SELECT status FROM iam.tenants WHERE id = :t"), {"t": claim.tenant_id})).first()
            if tenant is None or tenant[0] != "active":
                rejection = "TenantNotActive"
            if rejection is None and claim.entity_type == "product":
                tomb = (
                    await session.execute(
                        text("SELECT deleted_version FROM workers.product_tombstones WHERE tenant_id = :t AND sku_id = :e"),
                        {"t": claim.tenant_id, "e": claim.entity_id},
                    )
                ).first()
                if tomb is not None:
                    deleted_version = int(tomb[0])
                    if claim.operation == "upsert":
                        rejection = "Tombstoned"
                    elif claim.source_version < deleted_version:
                        rejection = "Tombstoned"
            if rejection is None and claim.entity_type == "knowledge":
                document = (
                    await session.execute(
                        text(
                            "SELECT d.status, d.current_version, v.title "
                            "FROM knowledge.documents d JOIN knowledge.document_versions v "
                            "ON v.tenant_id = d.tenant_id AND v.document_id = d.document_id "
                            "AND v.version = d.current_version "
                            "WHERE d.tenant_id = :t AND d.document_id = :e"
                        ),
                        {"t": claim.tenant_id, "e": claim.entity_id},
                    )
                ).first()
                if claim.operation == "upsert":
                    if document is None:
                        rejection = "DocumentMissing"
                    elif document[0] != "published":
                        rejection = "DocumentNotActive"
                    elif int(document[1]) != claim.source_version:
                        rejection = "StaleVersion"
                    else:
                        chunk_count = (
                            await session.execute(
                                text(
                                    "SELECT count(*) FROM knowledge.chunks "
                                    "WHERE tenant_id = :t AND document_id = :e AND version = :v"
                                ),
                                {
                                    "t": claim.tenant_id,
                                    "e": claim.entity_id,
                                    "v": claim.source_version,
                                },
                            )
                        ).scalar_one()
                        snapshot = {
                            "document_id": claim.entity_id,
                            "title": document[2],
                            "version": claim.source_version,
                            "chunk_count": int(chunk_count),
                            "status": document[0],
                        }
            if rejection is None and claim.entity_type == "product":
                product = (
                    await session.execute(
                        text(
                            "SELECT p.title, p.price_minor, p.currency, p.category, "
                            "p.memory_gb, p.status, p.version, p.attributes, "
                            "p.created_at, p.updated_at, COALESCE(i.stock_qty, 0) AS stock_qty "
                            "FROM catalog.products p "
                            "LEFT JOIN catalog.inventory i "
                            "ON i.tenant_id = p.tenant_id AND i.sku_id = p.sku_id "
                            "WHERE p.tenant_id = :t AND p.sku_id = :e"
                        ),
                        {"t": claim.tenant_id, "e": claim.entity_id},
                    )
                ).mappings().first()
                if claim.operation == "upsert":
                    if product is None:
                        rejection = "ProductMissing"
                    elif real_mode and int(product["version"]) != claim.source_version:
                        rejection = "StaleVersion"
                    elif int(product["version"]) < claim.source_version:
                        rejection = "StaleVersion"
                    else:
                        snapshot = {
                            "sku_id": claim.entity_id,
                            "title": product["title"],
                            "price_minor": int(product["price_minor"]),
                            "currency": product["currency"],
                            "category": product["category"],
                            "memory_gb": int(product["memory_gb"]),
                            "status": product["status"],
                            "version": claim.source_version,
                        }
                        if real_mode:
                            from app.commerce.catalog import ProductRecord

                            attributes = product["attributes"]
                            if isinstance(attributes, str):
                                attributes = json.loads(attributes)
                            real_product = ProductRecord(
                                tenant_id=claim.tenant_id,
                                sku_id=claim.entity_id,
                                title=product["title"],
                                category=product["category"],
                                price_minor=int(product["price_minor"]),
                                currency=product["currency"],
                                memory_gb=product["memory_gb"],
                                attributes=attributes if isinstance(attributes, dict) else {},
                                status=product["status"],
                                version=claim.source_version,
                                stock_qty=int(product["stock_qty"]),
                                in_stock=product["status"] == "active"
                                and int(product["stock_qty"]) > 0,
                                created_at=product["created_at"],
                                updated_at=product["updated_at"],
                            )
                elif real_mode and claim.operation == "delete":
                    if product is None:
                        rejection = "ProductMissing"
                    elif int(product["version"]) != claim.source_version:
                        rejection = "StaleVersion"
            if rejection is None and not real_mode:
                wrote, already = await _apply_target(session, claim, snapshot)
                if not wrote and not already:
                    rejection = "ConditionalWriteRejected"
    if crash_after_write and not real_mode:
        os._exit(91)
    if rejection is None and real_mode and settings is not None:
        from app.workers.real_targets import apply_real_product_target

        result = await apply_real_product_target(
            settings,
            tenant_id=claim.tenant_id,
            sku_id=claim.entity_id,
            source_version=claim.source_version,
            target=claim.target,
            operation=claim.operation,
            product=real_product,
        )
        wrote = result.wrote
        already = result.already_verified
        rejection = result.rejection
        if crash_after_write:
            os._exit(91)
    async with session_factory() as session:
        async with session.begin():
            await apply_tenant_context(session, context)
            if rejection is not None:
                result = await session.execute(
                    text(
                        "UPDATE workers.jobs SET status = 'dead', claimed_by = NULL, "
                        "lease_until = NULL, last_error = :err, updated_at = now() "
                        "WHERE id = :id AND execution_version = :ev"
                    ),
                    {"err": rejection[:128], "id": claim.id, "ev": claim.execution_version},
                )
                if result.rowcount != 1:
                    return ExecutionOutcome(claim.id, "lost_lease", claim.execution_version, False, False, "LeaseLost")
                return ExecutionOutcome(claim.id, "dead", claim.execution_version, False, False, rejection)
            result = await session.execute(
                text(
                    "UPDATE workers.jobs SET status = 'succeeded', claimed_by = NULL, "
                    "lease_until = NULL, last_error = NULL, updated_at = now() "
                    "WHERE id = :id AND execution_version = :ev AND status = 'running'"
                ),
                {"id": claim.id, "ev": claim.execution_version},
            )
            if result.rowcount != 1:
                return ExecutionOutcome(claim.id, "lost_lease", claim.execution_version, wrote, already, "LeaseLost")
            progress = await _advance_progress(session, claim)
    return ExecutionOutcome(claim.id, "succeeded", claim.execution_version, wrote, already, f"progress={progress}")


async def mark_claim_failed(
    session_factory: async_sessionmaker[AsyncSession],
    claim: JobClaim,
    error_type: str,
    *,
    backoff_seconds: float,
) -> str:
    next_run = _now() + timedelta(seconds=backoff_seconds)
    async with session_factory() as session:
        async with session.begin():
            status = "dead" if claim.attempts >= claim.max_attempts else "failed"
            await session.execute(
                text(
                    "UPDATE workers.jobs SET status = :status, claimed_by = NULL, "
                    "lease_until = NULL, last_error = :err, next_run_at = :next, updated_at = now() "
                    "WHERE id = :id AND execution_version = :ev"
                ),
                {"status": status, "err": error_type[:128], "next": next_run, "id": claim.id, "ev": claim.execution_version},
            )
    return status


async def scan_jobs(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
) -> list[int]:
    """Recover expired leases and return due job ids for re-dispatch (Beat)."""
    current = now or _now()
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                text(
                    "UPDATE workers.jobs SET status = 'dead', claimed_by = NULL, "
                    "lease_until = NULL, last_error = 'LeaseExpired', updated_at = now() "
                    "WHERE status = 'running' AND lease_until < :now AND attempts >= max_attempts"
                ),
                {"now": current},
            )
            rows = await session.execute(
                text(
                    "SELECT id FROM workers.jobs WHERE "
                    "(status IN ('pending', 'failed') AND next_run_at <= :now AND attempts < max_attempts) "
                    "OR (status = 'running' AND lease_until < :now AND attempts < max_attempts) "
                    "ORDER BY id"
                ),
                {"now": current},
            )
            return [int(r[0]) for r in rows.all()]


async def replay_dead_job(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
    tenant_id: UUID,
) -> bool:
    """Manual replays reset a dead job for a new execution version."""
    async with session_factory() as session:
        async with session.begin():
            await apply_tenant_context(session, TenantContext(tenant_id=tenant_id, user_id=None, request_id="replay"))
            result = await session.execute(
                text(
                    "UPDATE workers.jobs SET status = 'pending', attempts = 0, "
                    "execution_version = execution_version + 1, claimed_by = NULL, "
                    "lease_until = NULL, last_error = NULL, next_run_at = now(), updated_at = now() "
                    "WHERE id = :id AND tenant_id = :t AND status = 'dead'"
                ),
                {"id": job_id, "t": tenant_id},
            )
            return result.rowcount == 1
