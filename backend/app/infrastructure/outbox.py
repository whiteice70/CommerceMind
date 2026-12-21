"""Transactional outbox events and the bounded Kafka publisher.

Business services insert outbox rows through :class:`OutboxWriter` using their
existing tenant-scoped transaction; PostgreSQL commits or rolls back both the
business change and its event rows together. The :class:`OutboxPublisher`
claims committed rows with a lease, publishes to Kafka, and only marks rows
published after the broker acknowledges them. Failures retain the rows for a
later retry (at-least-once; consumers deduplicate by ``event_id``).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol
from uuid import UUID, uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

EVENT_SCHEMA_VERSION = 1
MAX_EVENT_PAYLOAD_BYTES = 16_384
MAX_ENTITY_ID_LENGTH = 128
MAX_LAST_ERROR_LENGTH = 128

_EVENT_TYPE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$")
_ENTITY_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

# Reserved business event types (design section 5.3) and their fixed topics.
TOPIC_BY_EVENT_TYPE: dict[str, str] = {
    "product.updated": "product.events",
    "product.unpublished": "product.events",
    "product.deleted": "product.events",
    "inventory.changed": "inventory.events",
    "knowledge.published": "knowledge.events",
    "knowledge.withdrawn": "knowledge.events",
    "knowledge.deleted": "knowledge.events",
    "order.created": "order.events",
    "order.cancelled": "order.events",
    "agent.completed": "agent.completed",
}
ENTITY_TYPE_BY_EVENT_TYPE: dict[str, str] = {
    "product.updated": "product",
    "product.unpublished": "product",
    "product.deleted": "product",
    "inventory.changed": "inventory",
    "knowledge.published": "knowledge",
    "knowledge.withdrawn": "knowledge",
    "knowledge.deleted": "knowledge",
    "order.created": "order",
    "order.cancelled": "order",
    "agent.completed": "agent",
}
ALLOWED_TOPICS = frozenset(TOPIC_BY_EVENT_TYPE.values())
_ENVELOPE_FIELDS = frozenset(
    {
        "schema_version",
        "event_id",
        "event_type",
        "tenant_id",
        "entity_type",
        "entity_id",
        "source_version",
        "occurred_at",
        "payload",
    }
)


class EventValidationError(ValueError):
    """Event envelope or payload violates the outbox contract."""


@dataclass(frozen=True)
class OutboxEvent:
    event_type: str
    tenant_id: UUID
    entity_id: str
    source_version: int
    payload: dict[str, Any]
    event_id: UUID = None  # type: ignore[assignment]
    occurred_at: datetime = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        normalized = normalize_outbox_event(self)
        object.__setattr__(self, "event_type", normalized.event_type)
        object.__setattr__(self, "tenant_id", normalized.tenant_id)
        object.__setattr__(self, "entity_id", normalized.entity_id)
        object.__setattr__(self, "source_version", normalized.source_version)
        object.__setattr__(self, "payload", normalized.payload)
        object.__setattr__(self, "event_id", normalized.event_id)
        object.__setattr__(self, "occurred_at", normalized.occurred_at)


def topic_for_event_type(event_type: str) -> str:
    if not isinstance(event_type, str) or event_type not in TOPIC_BY_EVENT_TYPE:
        raise EventValidationError("event_type is not supported")
    return TOPIC_BY_EVENT_TYPE[event_type]


def entity_type_for_event_type(event_type: str) -> str:
    topic_for_event_type(event_type)
    return ENTITY_TYPE_BY_EVENT_TYPE[event_type]


def _coerce_uuid(value: Any, name: str) -> UUID:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            raise EventValidationError(f"{name} must be a UUID") from None
    raise EventValidationError(f"{name} must be a UUID")


def _coerce_entity_id(value: Any) -> str:
    if not isinstance(value, str) or not _ENTITY_ID_PATTERN.fullmatch(value):
        raise EventValidationError("entity_id is invalid")
    return value


def _coerce_source_version(value: Any) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= 2_147_483_647
    ):
        raise EventValidationError("source_version must be a positive integer")
    return value


def _coerce_payload(value: Any) -> tuple[dict[str, Any], str]:
    if not isinstance(value, Mapping):
        raise EventValidationError("payload must be an object")
    try:
        payload = dict(value)
        serialized = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        raise EventValidationError("payload must be JSON serializable") from None
    if len(serialized.encode("utf-8")) > MAX_EVENT_PAYLOAD_BYTES:
        raise EventValidationError("payload exceeds the size limit")
    decoded = json.loads(serialized)
    if not isinstance(decoded, dict):
        raise EventValidationError("payload must be an object")
    return decoded, serialized


def _coerce_occurred_at(value: Any) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise EventValidationError("occurred_at must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def normalize_outbox_event(event: OutboxEvent) -> OutboxEvent:
    if not isinstance(event, OutboxEvent):
        raise EventValidationError("event must be an OutboxEvent")
    event_type = event.event_type
    topic_for_event_type(event_type)
    tenant_id = _coerce_uuid(event.tenant_id, "tenant_id")
    entity_id = _coerce_entity_id(event.entity_id)
    source_version = _coerce_source_version(event.source_version)
    payload, _ = _coerce_payload(event.payload)
    event_id = (
        _coerce_uuid(event.event_id, "event_id")
        if event.event_id is not None
        else uuid4()
    )
    occurred_at = _coerce_occurred_at(event.occurred_at)
    # Construct without re-entering __post_init__ validation.
    normalized = object.__new__(OutboxEvent)
    for field_name, field_value in (
        ("event_type", event_type),
        ("tenant_id", tenant_id),
        ("entity_id", entity_id),
        ("source_version", source_version),
        ("payload", payload),
        ("event_id", event_id),
        ("occurred_at", occurred_at),
    ):
        object.__setattr__(normalized, field_name, field_value)
    return normalized


def build_outbox_event(
    *,
    event_type: str,
    tenant_id: UUID | str,
    entity_id: str,
    source_version: int,
    payload: Mapping[str, Any],
    event_id: UUID | str | None = None,
    occurred_at: datetime | None = None,
) -> OutboxEvent:
    """Validate and construct an outbox event (before enqueueing)."""
    topic_for_event_type(event_type)
    tenant_uuid = _coerce_uuid(tenant_id, "tenant_id")
    entity = _coerce_entity_id(entity_id)
    version = _coerce_source_version(source_version)
    normalized_payload, _ = _coerce_payload(payload)
    event_uuid = _coerce_uuid(event_id, "event_id") if event_id is not None else uuid4()
    when = _coerce_occurred_at(occurred_at)
    normalized = object.__new__(OutboxEvent)
    for field_name, field_value in (
        ("event_type", event_type),
        ("tenant_id", tenant_uuid),
        ("entity_id", entity),
        ("source_version", version),
        ("payload", normalized_payload),
        ("event_id", event_uuid),
        ("occurred_at", when),
    ):
        object.__setattr__(normalized, field_name, field_value)
    return normalized


def partition_key_for(event: OutboxEvent) -> str:
    normalized = normalize_outbox_event(event)
    return (
        f"{normalized.tenant_id}:"
        f"{entity_type_for_event_type(normalized.event_type)}:"
        f"{normalized.entity_id}"
    )


def build_event_envelope(event: OutboxEvent) -> dict[str, Any]:
    normalized = normalize_outbox_event(event)
    return {
        "schema_version": EVENT_SCHEMA_VERSION,
        "event_id": str(normalized.event_id),
        "event_type": normalized.event_type,
        "tenant_id": str(normalized.tenant_id),
        "entity_type": entity_type_for_event_type(normalized.event_type),
        "entity_id": normalized.entity_id,
        "source_version": normalized.source_version,
        "occurred_at": normalized.occurred_at.astimezone(timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "payload": normalized.payload,
    }


def encode_event_envelope(event: OutboxEvent) -> bytes:
    envelope = build_event_envelope(event)
    return json.dumps(
        envelope,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def parse_event_envelope(raw: Any) -> dict[str, Any]:
    """Decode and validate a Kafka event envelope (strict schema v1)."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise EventValidationError("event envelope is not UTF-8") from None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raise EventValidationError("event envelope is not valid JSON") from None
    if not isinstance(raw, Mapping):
        raise EventValidationError("event envelope must be an object")
    if set(raw.keys()) != _ENVELOPE_FIELDS:
        raise EventValidationError("event envelope fields are invalid")
    if raw["schema_version"] != EVENT_SCHEMA_VERSION or isinstance(
        raw["schema_version"], bool
    ):
        raise EventValidationError("event envelope schema_version is unsupported")
    event_type = raw["event_type"]
    topic_for_event_type(event_type)
    expected_entity_type = entity_type_for_event_type(event_type)
    if raw["entity_type"] != expected_entity_type:
        raise EventValidationError("event entity_type does not match event_type")
    event_id = str(_coerce_uuid(raw["event_id"], "event_id"))
    tenant_id = str(_coerce_uuid(raw["tenant_id"], "tenant_id"))
    entity_id = _coerce_entity_id(raw["entity_id"])
    source_version = _coerce_source_version(raw["source_version"])
    payload, _ = _coerce_payload(raw["payload"])
    occurred_at = raw["occurred_at"]
    if not isinstance(occurred_at, str):
        raise EventValidationError("occurred_at must be an ISO-8601 string")
    try:
        parsed_time = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    except ValueError:
        raise EventValidationError("occurred_at is not a valid timestamp") from None
    if parsed_time.tzinfo is None or parsed_time.utcoffset() is None:
        raise EventValidationError("occurred_at must include a timezone")
    canonical_time = (
        parsed_time.astimezone(timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )
    return {
        "schema_version": EVENT_SCHEMA_VERSION,
        "event_id": event_id,
        "event_type": event_type,
        "tenant_id": tenant_id,
        "entity_type": expected_entity_type,
        "entity_id": entity_id,
        "source_version": source_version,
        "occurred_at": canonical_time,
        "payload": payload,
    }


class OutboxWriter:
    """Write outbox rows inside the caller's existing business transaction."""

    @staticmethod
    async def enqueue(session: AsyncSession, event: OutboxEvent) -> UUID:
        normalized = normalize_outbox_event(event)
        _, payload_json = _coerce_payload(normalized.payload)
        topic = topic_for_event_type(normalized.event_type)
        entity_type = entity_type_for_event_type(normalized.event_type)
        partition_key = (
            f"{normalized.tenant_id}:{entity_type}:{normalized.entity_id}"
        )
        await session.execute(
            text(
                "INSERT INTO events.outbox "
                "(event_id, tenant_id, topic, event_type, entity_type, entity_id, "
                "source_version, partition_key, payload, occurred_at) "
                "VALUES (:event_id, :tenant_id, :topic, :event_type, :entity_type, "
                ":entity_id, :source_version, :partition_key, "
                "CAST(:payload AS jsonb), :occurred_at)"
            ),
            {
                "event_id": normalized.event_id,
                "tenant_id": normalized.tenant_id,
                "topic": topic,
                "event_type": normalized.event_type,
                "entity_type": entity_type,
                "entity_id": normalized.entity_id,
                "source_version": normalized.source_version,
                "partition_key": partition_key,
                "payload": payload_json,
                "occurred_at": normalized.occurred_at,
            },
        )
        return normalized.event_id


class EventProducer(Protocol):
    async def send_and_wait(self, topic: str, key: bytes, value: bytes) -> Any: ...


@dataclass(frozen=True)
class OutboxPublishResult:
    claimed: int
    published: int
    failed: int
    deferred: int
    pending: int
    oldest_pending_age_seconds: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "claimed": self.claimed,
            "published": self.published,
            "failed": self.failed,
            "deferred": self.deferred,
            "pending": self.pending,
            "oldest_pending_age_seconds": self.oldest_pending_age_seconds,
        }


_CLAIM_BATCH_SQL = text(
    """
    WITH candidates AS (
        SELECT id
        FROM events.outbox
        WHERE published_at IS NULL
          AND available_at <= now()
          AND (lease_until IS NULL OR lease_until <= now())
        ORDER BY id
        LIMIT :batch_size
        FOR UPDATE SKIP LOCKED
    )
    UPDATE events.outbox AS o
    SET claimed_by = :owner,
        lease_until = now() + make_interval(secs => CAST(:lease_seconds AS double precision))
    FROM candidates c
    WHERE o.id = c.id
    RETURNING o.id, o.event_id, o.tenant_id, o.topic, o.event_type,
              o.entity_type, o.entity_id, o.source_version, o.partition_key,
              o.payload, o.occurred_at, o.publish_attempts
    """
)

_MARK_PUBLISHED_SQL = text(
    """
    UPDATE events.outbox
    SET published_at = now(),
        publish_attempts = publish_attempts + 1,
        last_attempt_at = now(),
        last_error = NULL,
        claimed_by = NULL,
        lease_until = NULL
    WHERE id = :row_id
      AND claimed_by = :owner
      AND published_at IS NULL
    """
)

_MARK_FAILED_SQL = text(
    """
    UPDATE events.outbox
    SET publish_attempts = publish_attempts + 1,
        last_attempt_at = now(),
        last_error = :last_error,
        claimed_by = NULL,
        lease_until = NULL
    WHERE id = :row_id
      AND claimed_by = :owner
      AND published_at IS NULL
    """
)

_PENDING_STATS_SQL = text(
    """
    SELECT count(*) AS pending_count,
           EXTRACT(EPOCH FROM (now() - min(created_at))) AS oldest_age_seconds
    FROM events.outbox
    WHERE published_at IS NULL
    """
)


class OutboxPublisher:
    """Lease-based publisher from events.outbox to Kafka (at-least-once)."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        producer: EventProducer,
        *,
        owner_id: str | None = None,
        batch_size: int = 50,
        lease_seconds: float = 30.0,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be > 0")
        owner = f"outbox-{uuid4().hex}" if owner_id is None else owner_id
        if not isinstance(owner, str) or not 1 <= len(owner) <= 128:
            raise ValueError("owner_id is invalid")
        self._session_factory = session_factory
        self._producer = producer
        self._owner_id = owner
        self._batch_size = batch_size
        self._lease_seconds = lease_seconds

    @property
    def owner_id(self) -> str:
        return self._owner_id

    async def run_once(self) -> OutboxPublishResult:
        rows = sorted(await self._claim_batch(), key=lambda row: int(row["id"]))
        published = 0
        failed = 0
        for index, row in enumerate(rows):
            row_id = int(row["id"])
            try:
                event = _event_from_row(row)
                body = encode_event_envelope(event)
                await self._producer.send_and_wait(
                    str(row["topic"]),
                    str(row["partition_key"]).encode("utf-8"),
                    body,
                )
            except Exception as exc:  # noqa: BLE001 - keep committed outbox rows
                failed += 1
                await self._mark_failed(row_id, type(exc).__name__)
                remaining = [int(item["id"]) for item in rows[index + 1 :]]
                if remaining:
                    await self._release_claims(remaining)
                break
            else:
                await self._mark_published(row_id)
                published += 1
        pending, oldest_age = await self.pending_stats()
        claimed = len(rows)
        return OutboxPublishResult(
            claimed=claimed,
            published=published,
            failed=failed,
            deferred=max(0, claimed - published - failed),
            pending=pending,
            oldest_pending_age_seconds=oldest_age,
        )

    async def pending_stats(self) -> tuple[int, float | None]:
        async with self._session_factory() as session:
            async with session.begin():
                row = (
                    await session.execute(_PENDING_STATS_SQL)
                ).mappings().one()
        pending = int(row["pending_count"] or 0)
        age = row["oldest_age_seconds"]
        oldest = None if age is None else round(max(0.0, float(age)), 3)
        return pending, oldest

    async def _claim_batch(self) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    _CLAIM_BATCH_SQL,
                    {
                        "batch_size": self._batch_size,
                        "owner": self._owner_id,
                        "lease_seconds": float(self._lease_seconds),
                    },
                )
                return [dict(row) for row in result.mappings().all()]

    async def _mark_published(self, row_id: int) -> bool:
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    _MARK_PUBLISHED_SQL,
                    {"row_id": row_id, "owner": self._owner_id},
                )
                return result.rowcount == 1

    async def _mark_failed(self, row_id: int, error_type: str) -> bool:
        safe_error = error_type[:MAX_LAST_ERROR_LENGTH]
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    _MARK_FAILED_SQL,
                    {
                        "row_id": row_id,
                        "owner": self._owner_id,
                        "last_error": safe_error,
                    },
                )
                return result.rowcount == 1

    async def _release_claims(self, row_ids: list[int]) -> None:
        if not row_ids:
            return
        statement = text(
            "UPDATE events.outbox "
            "SET claimed_by = NULL, lease_until = NULL "
            "WHERE claimed_by = :owner "
            "AND published_at IS NULL "
            "AND id IN :row_ids"
        ).bindparams(bindparam("row_ids", expanding=True))
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    statement, {"owner": self._owner_id, "row_ids": row_ids}
                )


def _event_from_row(row: Mapping[str, Any]) -> OutboxEvent:
    payload = row["payload"]
    if isinstance(payload, (str, bytes, bytearray)):
        try:
            if isinstance(payload, (bytes, bytearray)):
                payload = payload.decode("utf-8")
            payload = json.loads(payload)
        except (UnicodeDecodeError, ValueError):
            raise EventValidationError("stored payload is not valid JSON") from None
    occurred_at = row["occurred_at"]
    if isinstance(occurred_at, str):
        try:
            occurred_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
        except ValueError:
            raise EventValidationError("stored occurred_at is invalid") from None
    return build_outbox_event(
        event_type=row["event_type"],
        tenant_id=row["tenant_id"],
        entity_id=row["entity_id"],
        source_version=int(row["source_version"]),
        payload=payload,
        event_id=row["event_id"],
        occurred_at=occurred_at,
    )
