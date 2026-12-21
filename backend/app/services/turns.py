"""Conversation ownership, messages, runs and short T1/T2 turn transactions.

T1 (``claim_turn``) runs in a short business transaction: it authorizes the
caller, deduplicates ``client_message_id``, claims a single active execution
with a monotonic execution version, writes the user input and the run row,
and commits. No database connection is held while the graph runs.

T2 (``complete_turn``) runs in another short transaction: it re-checks the
execution version, lease and graph checkpoint markers, then atomically writes
the unique assistant reply and optional product batch, marks the run completed,
stores the committed checkpoint reference and releases the execution right.

The graph runs through the M1-04 tenant-scoped checkpoint wrapper and is
provided by the caller (a fixed deterministic graph for M1-06).
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.checkpoint import (
    CheckpointRuntime,
    CrossTenantThreadError,
    MissingTenantContextError,
)
from app.iam.tenant import TenantContext, apply_tenant_context

_CLIENT_MESSAGE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MAX_INPUT_CHARS = 8000
_MAX_LEASE_TTL_SECONDS = 300.0
_MIN_LEASE_TTL_SECONDS = 0.05


class TurnError(Exception):
    """Conversation/turn failure with a stable error code."""

    code = "TURN_ERROR"
    http_status = 400

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        http_status: int | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        super().__init__(message or self.code)


class TurnInputError(TurnError):
    code = "TURN_INPUT_INVALID"
    http_status = 422


class ConversationNotFoundError(TurnError):
    code = "CONVERSATION_NOT_FOUND"
    http_status = 404


class TurnNotFoundError(TurnError):
    code = "RUN_NOT_FOUND"
    http_status = 404


class ConversationAccessDeniedError(TurnError):
    code = "MEMBERSHIP_UNAVAILABLE"
    http_status = 403


class RequestConflictError(TurnError):
    code = "CLIENT_MESSAGE_CONFLICT"
    http_status = 409


class ConversationBusyError(TurnError):
    code = "CONVERSATION_BUSY"
    http_status = 409


class LeaseNotExpiredError(TurnError):
    code = "LEASE_NOT_EXPIRED"
    http_status = 409


class ExecutorNotStoppedError(TurnError):
    code = "EXECUTOR_STILL_ACTIVE"
    http_status = 409


class TurnVersionConflictError(TurnError):
    code = "TURN_VERSION_CONFLICT"
    http_status = 409


class ReconciliationRequiredError(TurnError):
    code = "RECONCILIATION_REQUIRED"
    http_status = 409


class CheckpointStateInvalidError(TurnError):
    code = "CHECKPOINT_STATE_INVALID"
    http_status = 409


class TurnExecutionError(TurnError):
    code = "TURN_EXECUTION_FAILED"
    http_status = 503


@dataclass(frozen=True)
class ConversationRecord:
    id: UUID
    tenant_id: UUID
    user_id: UUID
    thread_id: str
    execution_version: int
    active_run_id: UUID | None
    lease_owner: str | None
    lease_expires_at: datetime | None
    last_committed_checkpoint_id: str | None
    last_committed_run_id: UUID | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class MessageRecord:
    id: UUID
    conversation_id: UUID
    run_id: UUID
    seq: int
    role: str
    content: str
    payload: dict[str, Any]
    created_at: datetime


@dataclass(frozen=True)
class RunRecord:
    id: UUID
    conversation_id: UUID
    client_message_id: str
    request_digest: str
    expected_execution_version: int
    execution_version: int
    checkpoint_version: int
    status: str
    trace_id: str | None
    last_committed_checkpoint_id: str | None
    committed_checkpoint_id: str | None
    response_message_id: UUID | None
    completion_snapshot: dict[str, Any] | None
    error_code: str | None
    error_reason: str | None
    recovery_count: int
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None


@dataclass(frozen=True)
class TurnRequest:
    client_message_id: str
    text: str
    reference_batch_id: UUID | None
    digest: str


@dataclass(frozen=True)
class TurnClaim:
    conversation_id: UUID
    tenant_id: UUID
    user_id: UUID
    thread_id: str
    run_id: UUID
    execution_version: int
    checkpoint_version: int
    status: str
    duplicate: bool
    client_message_id: str
    request_digest: str
    text: str | None = None
    reference_batch_id: UUID | None = None
    owner_id: str | None = None
    completion_snapshot: dict[str, Any] | None = None
    error_code: str | None = None
    recovered: bool = False


@dataclass(frozen=True)
class GraphCheckpoint:
    run_id: UUID
    execution_version: int
    checkpoint_version: int
    checkpoint_id: str
    state: dict[str, Any]


@dataclass(frozen=True)
class FinalTurnOutput:
    reply_text: str
    batch_id: UUID | None
    batch_items: list[dict[str, Any]]
    goal_id: UUID | None
    degraded: bool


@dataclass(frozen=True)
class TurnResult:
    conversation_id: UUID
    run_id: UUID
    status: str
    execution_version: int
    duplicate: bool
    reply: dict[str, Any] | None = None
    error_code: str | None = None


def compute_request_digest(text: str, reference_batch_id: UUID | str | None) -> str:
    """Stable SHA-256 digest of the request content used for input dedupe."""
    ref = str(reference_batch_id) if reference_batch_id is not None else None
    canonical = json.dumps(
        {"text": text, "reference_batch_id": ref},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_uuid(value: Any, field: str) -> UUID:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value).strip())
    except (ValueError, AttributeError, TypeError):
        raise TurnInputError(f"{field} must be a valid UUID") from None


def normalize_turn_request(
    *,
    client_message_id: str,
    text: str,
    reference_batch_id: UUID | str | None = None,
) -> TurnRequest:
    """Validate a chat input without touching the database."""
    if not isinstance(client_message_id, str) or not _CLIENT_MESSAGE_ID_PATTERN.fullmatch(
        client_message_id
    ):
        raise TurnInputError("client_message_id is invalid")
    if not isinstance(text, str) or not text.strip():
        raise TurnInputError("text must not be empty")
    if "\x00" in text:
        raise TurnInputError("text contains invalid characters")
    if len(text) > _MAX_INPUT_CHARS:
        raise TurnInputError("text exceeds the maximum input length")
    reference = (
        None
        if reference_batch_id in (None, "")
        else _parse_uuid(reference_batch_id, "reference_batch_id")
    )
    return TurnRequest(
        client_message_id=client_message_id,
        text=text,
        reference_batch_id=reference,
        digest=compute_request_digest(text, reference),
    )


def _decode_json(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        return json.loads(value)
    return value


def parse_final_state(
    state: Mapping[str, Any] | None,
    *,
    expected_run_id: UUID | str | None = None,
    expected_checkpoint_version: int | None = None,
) -> FinalTurnOutput:
    """Validate the final graph state before T2 may persist it."""
    if not isinstance(state, Mapping):
        raise CheckpointStateInvalidError("graph state is missing")
    if state.get("final_ready") is not True:
        raise CheckpointStateInvalidError("graph state is not final")
    raw_run = state.get("run_id")
    if raw_run in (None, "") or not str(raw_run).strip():
        raise CheckpointStateInvalidError("checkpoint run marker is missing")
    if expected_run_id is not None and str(raw_run) != str(expected_run_id):
        raise CheckpointStateInvalidError("checkpoint run marker mismatch")
    version = state.get("execution_version")
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version <= 0
    ):
        raise CheckpointStateInvalidError("checkpoint version marker is invalid")
    if expected_checkpoint_version is not None and version != expected_checkpoint_version:
        raise CheckpointStateInvalidError("checkpoint version marker mismatch")

    reply_text = state.get("reply_text")
    if (
        not isinstance(reply_text, str)
        or not reply_text.strip()
        or len(reply_text) > 16000
        or "\x00" in reply_text
    ):
        raise CheckpointStateInvalidError("final reply text is invalid")

    raw_batch = state.get("planned_batch_id")
    if raw_batch in (None, ""):
        batch_id = None
    else:
        try:
            batch_id = UUID(str(raw_batch))
        except (ValueError, AttributeError, TypeError):
            raise CheckpointStateInvalidError("planned_batch_id is invalid") from None

    raw_items = state.get("batch_items")
    if raw_items is None:
        raw_items = []
    if not isinstance(raw_items, (list, tuple)) or len(raw_items) > 100:
        raise CheckpointStateInvalidError("batch_items is invalid")
    items: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            raise CheckpointStateInvalidError("batch item must be an object")
        try:
            serialized = json.dumps(dict(item), ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise CheckpointStateInvalidError("batch item is not JSON serializable") from None
        if len(serialized) > 4000:
            raise CheckpointStateInvalidError("batch item is too large")
        items.append(json.loads(serialized))
    if batch_id is None and items:
        raise CheckpointStateInvalidError("batch items require a planned_batch_id")

    raw_goal = state.get("goal_id")
    if raw_goal in (None, ""):
        goal_id = None
    else:
        try:
            goal_id = UUID(str(raw_goal))
        except (ValueError, AttributeError, TypeError):
            raise CheckpointStateInvalidError("goal_id is invalid") from None

    degraded = state.get("degraded", False)
    if not isinstance(degraded, bool):
        raise CheckpointStateInvalidError("degraded flag is invalid")

    return FinalTurnOutput(
        reply_text=reply_text,
        batch_id=batch_id,
        batch_items=items,
        goal_id=goal_id,
        degraded=degraded,
    )


class TurnService:
    """Own conversations/messages/runs with T1/T2 short transactions."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        checkpoint_runtime: CheckpointRuntime,
        graph: Any,
        owner_id: str | None = None,
        lease_ttl_seconds: float = 45.0,
    ) -> None:
        if not (
            _MIN_LEASE_TTL_SECONDS
            <= float(lease_ttl_seconds)
            <= _MAX_LEASE_TTL_SECONDS
        ):
            raise ValueError(
                f"lease_ttl_seconds must be between {_MIN_LEASE_TTL_SECONDS} "
                f"and {_MAX_LEASE_TTL_SECONDS}"
            )
        self._session_factory = session_factory
        self._checkpoint_runtime = checkpoint_runtime
        self._wrapped_graph = checkpoint_runtime.wrap(graph)
        self._owner_id = owner_id or f"api-{uuid4().hex}"
        self._lease_ttl_seconds = float(lease_ttl_seconds)

    @property
    def owner_id(self) -> str:
        return self._owner_id

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _require_actor(context: TenantContext) -> tuple[UUID, UUID]:
        if not isinstance(context, TenantContext):
            raise TurnInputError("tenant context is required")
        if not isinstance(context.tenant_id, UUID):
            raise TurnInputError("tenant context is invalid")
        if context.user_id is None or not isinstance(context.user_id, UUID):
            raise TurnInputError("user context is required")
        return context.tenant_id, context.user_id

    @asynccontextmanager
    async def _tenant_tx(self, context: TenantContext):
        async with self._session_factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                yield session

    async def _require_membership(
        self, session: AsyncSession, tenant_id: UUID, user_id: UUID
    ) -> None:
        row = (
            await session.execute(
                sql_text(
                    "SELECT 1 FROM iam.memberships m "
                    "JOIN iam.tenants t ON t.id = m.tenant_id AND t.status = 'active' "
                    "JOIN iam.users u ON u.id = m.user_id AND u.status = 'active' "
                    "WHERE m.tenant_id = :tenant_id AND m.user_id = :user_id"
                ),
                {"tenant_id": tenant_id, "user_id": user_id},
            )
        ).first()
        if row is None:
            raise ConversationAccessDeniedError(
                "active membership is required for this tenant"
            )

    async def _fetch_conversation_row(
        self,
        session: AsyncSession,
        context: TenantContext,
        conversation_id: UUID,
        *,
        lock: bool = False,
    ) -> dict[str, Any]:
        tenant_id, user_id = self._require_actor(context)
        suffix = " FOR UPDATE" if lock else ""
        row = (
            await session.execute(
                sql_text(
                    "SELECT id, tenant_id, user_id, thread_id, execution_version, "
                    "active_run_id, lease_owner, lease_expires_at, "
                    "last_committed_checkpoint_id, last_committed_run_id, "
                    "created_at, updated_at, "
                    "(lease_expires_at IS NOT NULL AND lease_expires_at > now()) "
                    "AS lease_active "
                    "FROM agent.conversations "
                    "WHERE id = :conversation_id AND tenant_id = :tenant_id "
                    "AND user_id = :user_id" + suffix
                ),
                {
                    "conversation_id": conversation_id,
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                },
            )
        ).mappings().first()
        if row is None:
            raise ConversationNotFoundError("conversation was not found")
        return dict(row)

    async def _fetch_run_row(
        self,
        session: AsyncSession,
        conversation_id: UUID,
        *,
        run_id: UUID | None = None,
        client_message_id: str | None = None,
        lock: bool = False,
    ) -> dict[str, Any] | None:
        if run_id is None and client_message_id is None:
            raise ValueError("run_id or client_message_id is required")
        filters = ["conversation_id = :conversation_id"]
        params: dict[str, Any] = {"conversation_id": conversation_id}
        if run_id is not None:
            filters.append("id = :run_id")
            params["run_id"] = run_id
        if client_message_id is not None:
            filters.append("client_message_id = :client_message_id")
            params["client_message_id"] = client_message_id
        suffix = " FOR UPDATE" if lock else ""
        row = (
            await session.execute(
                sql_text(
                    "SELECT id, conversation_id, tenant_id, user_id, client_message_id, "
                    "request_digest, expected_execution_version, execution_version, "
                    "checkpoint_version, status, trace_id, "
                    "last_committed_checkpoint_id, committed_checkpoint_id, "
                    "response_message_id, completion_snapshot, error_code, "
                    "error_reason, recovery_count, created_at, updated_at, completed_at "
                    "FROM agent.runs WHERE "
                    + " AND ".join(filters)
                    + suffix
                ),
                params,
            )
        ).mappings().first()
        return dict(row) if row is not None else None

    def _conversation_record(self, row: Mapping[str, Any]) -> ConversationRecord:
        return ConversationRecord(
            id=row["id"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            thread_id=row["thread_id"],
            execution_version=int(row["execution_version"]),
            active_run_id=row["active_run_id"],
            lease_owner=row["lease_owner"],
            lease_expires_at=row["lease_expires_at"],
            last_committed_checkpoint_id=row["last_committed_checkpoint_id"],
            last_committed_run_id=row["last_committed_run_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _run_record(self, row: Mapping[str, Any]) -> RunRecord:
        snapshot = _decode_json(row["completion_snapshot"])
        return RunRecord(
            id=row["id"],
            conversation_id=row["conversation_id"],
            client_message_id=row["client_message_id"],
            request_digest=row["request_digest"],
            expected_execution_version=int(row["expected_execution_version"]),
            execution_version=int(row["execution_version"]),
            checkpoint_version=int(row["checkpoint_version"]),
            status=row["status"],
            trace_id=row["trace_id"],
            last_committed_checkpoint_id=row["last_committed_checkpoint_id"],
            committed_checkpoint_id=row["committed_checkpoint_id"],
            response_message_id=row["response_message_id"],
            completion_snapshot=snapshot if isinstance(snapshot, dict) else None,
            error_code=row["error_code"],
            error_reason=row["error_reason"],
            recovery_count=int(row["recovery_count"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
        )

    @staticmethod
    def _claim_from_existing(
        conversation_row: Mapping[str, Any], run_row: Mapping[str, Any]
    ) -> TurnClaim:
        snapshot = _decode_json(run_row["completion_snapshot"])
        return TurnClaim(
            conversation_id=conversation_row["id"],
            tenant_id=conversation_row["tenant_id"],
            user_id=conversation_row["user_id"],
            thread_id=conversation_row["thread_id"],
            run_id=run_row["id"],
            execution_version=int(run_row["execution_version"]),
            checkpoint_version=int(run_row["checkpoint_version"]),
            status=run_row["status"],
            duplicate=True,
            client_message_id=run_row["client_message_id"],
            request_digest=run_row["request_digest"],
            completion_snapshot=snapshot if isinstance(snapshot, dict) else None,
            error_code=run_row["error_code"],
        )

    @staticmethod
    def _result_from_claim(claim: TurnClaim) -> TurnResult:
        return TurnResult(
            conversation_id=claim.conversation_id,
            run_id=claim.run_id,
            status=claim.status,
            execution_version=claim.execution_version,
            duplicate=claim.duplicate,
            reply=claim.completion_snapshot,
            error_code=claim.error_code,
        )

    @staticmethod
    def _extract_checkpoint_id(snapshot: Any) -> str | None:
        config = getattr(snapshot, "config", None) or {}
        configurable = config.get("configurable") or {}
        value = configurable.get("checkpoint_id")
        return str(value) if value else None

    def _require_owned_claim(self, claim: TurnClaim) -> None:
        if claim.duplicate:
            raise TurnVersionConflictError("duplicate claims cannot advance or commit")
        if claim.owner_id != self._owner_id:
            raise TurnVersionConflictError(
                "execution claim belongs to a different worker"
            )

    async def _assert_claim_current(
        self, context: TenantContext, claim: TurnClaim
    ) -> None:
        tenant_id, user_id = self._require_actor(context)
        if tenant_id != claim.tenant_id or user_id != claim.user_id:
            raise TurnVersionConflictError("claim context does not match caller")
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            conversation = await self._fetch_conversation_row(
                session, context, claim.conversation_id
            )
            run_row = await self._fetch_run_row(
                session, claim.conversation_id, run_id=claim.run_id
            )
            if (
                conversation["active_run_id"] != claim.run_id
                or int(conversation["execution_version"]) != claim.execution_version
                or conversation["lease_owner"] != self._owner_id
                or not bool(conversation["lease_active"])
                or run_row is None
                or run_row["status"] != "running"
                or int(run_row["execution_version"]) != claim.execution_version
                or int(run_row["checkpoint_version"]) != claim.checkpoint_version
            ):
                raise TurnVersionConflictError(
                    "execution claim is no longer current"
                )

    # ------------------------------------------------------------ conversations
    async def create_conversation(self, context: TenantContext) -> ConversationRecord:
        tenant_id, user_id = self._require_actor(context)
        conversation_id = uuid4()
        thread_id = f"cmconv-{uuid4().hex}"
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            row = (
                await session.execute(
                    sql_text(
                        "INSERT INTO agent.conversations "
                        "(id, tenant_id, user_id, thread_id) "
                        "VALUES (:id, :tenant_id, :user_id, :thread_id) "
                        "RETURNING id, tenant_id, user_id, thread_id, "
                        "execution_version, active_run_id, lease_owner, "
                        "lease_expires_at, last_committed_checkpoint_id, "
                        "last_committed_run_id, created_at, updated_at"
                    ),
                    {
                        "id": conversation_id,
                        "tenant_id": tenant_id,
                        "user_id": user_id,
                        "thread_id": thread_id,
                    },
                )
            ).mappings().one()
        return self._conversation_record(row)

    async def get_conversation(
        self, context: TenantContext, conversation_id: UUID | str
    ) -> ConversationRecord:
        tenant_id, user_id = self._require_actor(context)
        cid = _parse_uuid(conversation_id, "conversation_id")
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            row = await self._fetch_conversation_row(session, context, cid)
        return self._conversation_record(row)

    async def list_conversations(
        self, context: TenantContext, *, limit: int = 50
    ) -> list[ConversationRecord]:
        tenant_id, user_id = self._require_actor(context)
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            raise TurnInputError("limit must be between 1 and 100")
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            rows = (
                await session.execute(
                    sql_text(
                        "SELECT id, tenant_id, user_id, thread_id, execution_version, "
                        "active_run_id, lease_owner, lease_expires_at, "
                        "last_committed_checkpoint_id, last_committed_run_id, "
                        "created_at, updated_at FROM agent.conversations "
                        "WHERE tenant_id = :tenant_id AND user_id = :user_id "
                        "ORDER BY created_at DESC, id DESC LIMIT :limit"
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id, "limit": limit},
                )
            ).mappings().all()
        return [self._conversation_record(row) for row in rows]

    async def list_messages(
        self,
        context: TenantContext,
        conversation_id: UUID | str,
        *,
        after_seq: int = 0,
        limit: int = 50,
    ) -> list[MessageRecord]:
        tenant_id, user_id = self._require_actor(context)
        cid = _parse_uuid(conversation_id, "conversation_id")
        if not isinstance(after_seq, int) or after_seq < 0:
            raise TurnInputError("after_seq must be a non-negative integer")
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            raise TurnInputError("limit must be between 1 and 100")
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            await self._fetch_conversation_row(session, context, cid)
            rows = (
                await session.execute(
                    sql_text(
                        "SELECT id, conversation_id, run_id, seq, role, content, "
                        "payload, created_at FROM agent.messages "
                        "WHERE conversation_id = :conversation_id AND seq > :after_seq "
                        "ORDER BY seq ASC LIMIT :limit"
                    ),
                    {"conversation_id": cid, "after_seq": after_seq, "limit": limit},
                )
            ).mappings().all()
        messages: list[MessageRecord] = []
        for row in rows:
            payload = _decode_json(row["payload"])
            messages.append(
                MessageRecord(
                    id=row["id"],
                    conversation_id=row["conversation_id"],
                    run_id=row["run_id"],
                    seq=int(row["seq"]),
                    role=row["role"],
                    content=row["content"],
                    payload=payload if isinstance(payload, dict) else {},
                    created_at=row["created_at"],
                )
            )
        return messages

    async def get_run(
        self, context: TenantContext, run_id: UUID | str
    ) -> RunRecord:
        tenant_id, user_id = self._require_actor(context)
        rid = _parse_uuid(run_id, "run_id")
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            row = (
                await session.execute(
                    sql_text(
                        "SELECT r.id, r.conversation_id, r.tenant_id, r.user_id, "
                        "r.client_message_id, r.request_digest, "
                        "r.expected_execution_version, r.execution_version, "
                        "r.checkpoint_version, r.status, r.trace_id, "
                        "r.last_committed_checkpoint_id, r.committed_checkpoint_id, "
                        "r.response_message_id, r.completion_snapshot, "
                        "r.error_code, r.error_reason, r.recovery_count, "
                        "r.created_at, r.updated_at, r.completed_at "
                        "FROM agent.runs r "
                        "JOIN agent.conversations c ON c.id = r.conversation_id "
                        "WHERE r.id = :run_id AND r.tenant_id = :tenant_id "
                        "AND c.user_id = :user_id"
                    ),
                    {"run_id": rid, "tenant_id": tenant_id, "user_id": user_id},
                )
            ).mappings().first()
        if row is None:
            raise TurnNotFoundError("run was not found")
        return self._run_record(row)

    # ------------------------------------------------------------------- T1/T2
    async def claim_turn(
        self,
        context: TenantContext,
        conversation_id: UUID | str,
        *,
        client_message_id: str,
        text: str,
        reference_batch_id: UUID | str | None = None,
    ) -> TurnClaim:
        """T1: authorize, deduplicate, claim execution, write input + run."""
        tenant_id, user_id = self._require_actor(context)
        cid = _parse_uuid(conversation_id, "conversation_id")
        request = normalize_turn_request(
            client_message_id=client_message_id,
            text=text,
            reference_batch_id=reference_batch_id,
        )
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            conversation = await self._fetch_conversation_row(
                session, context, cid, lock=True
            )
            existing = await self._fetch_run_row(
                session, cid, client_message_id=request.client_message_id
            )
            if existing is not None:
                if existing["request_digest"] != request.digest:
                    raise RequestConflictError(
                        "client_message_id was already used with a different request"
                    )
                return self._claim_from_existing(conversation, existing)

            if conversation["active_run_id"] is not None:
                raise ConversationBusyError(
                    "conversation already has an active execution"
                )

            run_id = uuid4()
            old_version = int(conversation["execution_version"])
            new_version = old_version + 1
            await session.execute(
                sql_text(
                    "INSERT INTO agent.runs "
                    "(id, conversation_id, tenant_id, user_id, client_message_id, "
                    "request_digest, expected_execution_version, execution_version, "
                    "checkpoint_version, status, last_committed_checkpoint_id) "
                    "VALUES (:id, :conversation_id, :tenant_id, :user_id, "
                    ":client_message_id, :request_digest, :expected_version, "
                    ":execution_version, :checkpoint_version, 'running', "
                    ":last_checkpoint)"
                ),
                {
                    "id": run_id,
                    "conversation_id": cid,
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "client_message_id": request.client_message_id,
                    "request_digest": request.digest,
                    "expected_version": old_version,
                    "execution_version": new_version,
                    "checkpoint_version": new_version,
                    "last_checkpoint": conversation["last_committed_checkpoint_id"],
                },
            )
            next_seq = int(
                (
                    await session.execute(
                        sql_text(
                            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq "
                            "FROM agent.messages WHERE conversation_id = :cid"
                        ),
                        {"cid": cid},
                    )
                ).scalar_one()
            )
            await session.execute(
                sql_text(
                    "INSERT INTO agent.messages "
                    "(conversation_id, tenant_id, run_id, seq, role, content, payload) "
                    "VALUES (:conversation_id, :tenant_id, :run_id, :seq, 'user', "
                    ":content, CAST(:payload AS jsonb))"
                ),
                {
                    "conversation_id": cid,
                    "tenant_id": tenant_id,
                    "run_id": run_id,
                    "seq": next_seq,
                    "content": request.text,
                    "payload": json.dumps(
                        {
                            "client_message_id": request.client_message_id,
                            "reference_batch_id": (
                                str(request.reference_batch_id)
                                if request.reference_batch_id
                                else None
                            ),
                        },
                        ensure_ascii=False,
                    ),
                },
            )
            updated = (
                await session.execute(
                    sql_text(
                        "UPDATE agent.conversations SET "
                        "active_run_id = :run_id, execution_version = :new_version, "
                        "lease_owner = :lease_owner, "
                        "lease_expires_at = now() + "
                        "make_interval(secs => CAST(:lease_ttl AS double precision)), "
                        "updated_at = now() "
                        "WHERE id = :cid AND tenant_id = :tenant_id "
                        "AND user_id = :user_id AND active_run_id IS NULL "
                        "AND execution_version = :old_version "
                        "RETURNING id"
                    ),
                    {
                        "run_id": run_id,
                        "new_version": new_version,
                        "lease_owner": self._owner_id,
                        "lease_ttl": self._lease_ttl_seconds,
                        "cid": cid,
                        "tenant_id": tenant_id,
                        "user_id": user_id,
                        "old_version": old_version,
                    },
                )
            ).first()
            if updated is None:
                raise TurnVersionConflictError("conversation claim raced")
            return TurnClaim(
                conversation_id=cid,
                tenant_id=tenant_id,
                user_id=user_id,
                thread_id=conversation["thread_id"],
                run_id=run_id,
                execution_version=new_version,
                checkpoint_version=new_version,
                status="running",
                duplicate=False,
                client_message_id=request.client_message_id,
                request_digest=request.digest,
                text=request.text,
                reference_batch_id=request.reference_batch_id,
                owner_id=self._owner_id,
            )

    async def renew_lease(
        self, context: TenantContext, claim: TurnClaim
    ) -> datetime:
        """Renew the active lease while an execution is still making progress."""
        self._require_owned_claim(claim)
        tenant_id, user_id = self._require_actor(context)
        if tenant_id != claim.tenant_id or user_id != claim.user_id:
            raise TurnVersionConflictError("claim context does not match caller")
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            row = (
                await session.execute(
                    sql_text(
                        "UPDATE agent.conversations SET "
                        "lease_expires_at = now() + "
                        "make_interval(secs => CAST(:lease_ttl AS double precision)), "
                        "updated_at = now() "
                        "WHERE id = :cid AND active_run_id = :run_id "
                        "AND execution_version = :execution_version "
                        "AND lease_owner = :lease_owner "
                        "AND lease_expires_at > now() "
                        "RETURNING lease_expires_at"
                    ),
                    {
                        "lease_ttl": self._lease_ttl_seconds,
                        "cid": claim.conversation_id,
                        "run_id": claim.run_id,
                        "execution_version": claim.execution_version,
                        "lease_owner": self._owner_id,
                    },
                )
            ).mappings().first()
        if row is None:
            raise TurnVersionConflictError("execution lease is no longer current")
        return row["lease_expires_at"]

    async def advance_graph(
        self, context: TenantContext, claim: TurnClaim
    ) -> GraphCheckpoint:
        """Run the fixed graph and wait for Saver confirmation of the final checkpoint.

        No business database connection is held during model/graph execution.
        """
        self._require_owned_claim(claim)
        if claim.text is None:
            raise TurnVersionConflictError("claim has no input text")
        await self._assert_claim_current(context, claim)
        payload = {
            "run_id": str(claim.run_id),
            "execution_version": claim.checkpoint_version,
            "text": claim.text,
            "client_message_id": claim.client_message_id,
            "reference_batch_id": (
                str(claim.reference_batch_id) if claim.reference_batch_id else None
            ),
            "final_ready": False,
        }
        runtime_config = {
            "configurable": {
                "cm_tenant_id": str(context.tenant_id),
                "cm_user_id": str(claim.user_id),
                "cm_conversation_id": str(claim.conversation_id),
                "cm_request_id": context.request_id or "",
            }
        }
        try:
            await self._wrapped_graph.ainvoke(
                payload,
                tenant_id=context.tenant_id,
                thread_id=claim.thread_id,
                request_id=context.request_id,
                actor_user_id=context.user_id,
                config=runtime_config,
            )
            snapshot = await self._wrapped_graph.aget_state(
                tenant_id=context.tenant_id,
                thread_id=claim.thread_id,
                request_id=context.request_id,
                actor_user_id=context.user_id,
            )
        except (CrossTenantThreadError, MissingTenantContextError):
            raise
        except Exception as exc:
            raise TurnExecutionError("graph execution failed") from exc
        values = dict(getattr(snapshot, "values", None) or {})
        checkpoint_id = self._extract_checkpoint_id(snapshot)
        if not checkpoint_id:
            raise CheckpointStateInvalidError("final checkpoint id is missing")
        parse_final_state(
            values,
            expected_run_id=claim.run_id,
            expected_checkpoint_version=claim.checkpoint_version,
        )
        return GraphCheckpoint(
            run_id=claim.run_id,
            execution_version=claim.execution_version,
            checkpoint_version=claim.checkpoint_version,
            checkpoint_id=checkpoint_id,
            state=values,
        )

    async def complete_turn(
        self,
        context: TenantContext,
        claim: TurnClaim,
        checkpoint: GraphCheckpoint,
    ) -> TurnResult:
        """T2: conditionally commit reply, batch, run completion and lease release."""
        self._require_owned_claim(claim)
        if (
            checkpoint.run_id != claim.run_id
            or checkpoint.execution_version != claim.execution_version
            or checkpoint.checkpoint_version != claim.checkpoint_version
        ):
            raise CheckpointStateInvalidError("checkpoint does not match the claim")
        output = parse_final_state(
            checkpoint.state,
            expected_run_id=claim.run_id,
            expected_checkpoint_version=claim.checkpoint_version,
        )
        snapshot = {
            "reply_text": output.reply_text,
            "batch_id": str(output.batch_id) if output.batch_id else None,
            "batch_items": output.batch_items if output.batch_id else [],
            "goal_id": str(output.goal_id) if output.goal_id else None,
            "degraded": output.degraded,
            "checkpoint_id": checkpoint.checkpoint_id,
            "execution_version": claim.execution_version,
        }

        tenant_id, user_id = self._require_actor(context)
        if tenant_id != claim.tenant_id or user_id != claim.user_id:
            raise TurnVersionConflictError("claim context does not match caller")
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            conversation = await self._fetch_conversation_row(
                session, context, claim.conversation_id, lock=True
            )
            if (
                conversation["active_run_id"] != claim.run_id
                or int(conversation["execution_version"]) != claim.execution_version
                or conversation["lease_owner"] != self._owner_id
                or not bool(conversation["lease_active"])
            ):
                raise TurnVersionConflictError(
                    "conversation execution version or lease no longer matches"
                )
            run_row = await self._fetch_run_row(
                session,
                claim.conversation_id,
                run_id=claim.run_id,
                lock=True,
            )
            if (
                run_row is None
                or run_row["status"] != "running"
                or int(run_row["execution_version"]) != claim.execution_version
                or int(run_row["checkpoint_version"]) != claim.checkpoint_version
                or run_row["request_digest"] != claim.request_digest
            ):
                raise TurnVersionConflictError(
                    "run execution version or state no longer matches"
                )

            reply_seq = int(
                (
                    await session.execute(
                        sql_text(
                            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq "
                            "FROM agent.messages WHERE conversation_id = :cid"
                        ),
                        {"cid": claim.conversation_id},
                    )
                ).scalar_one()
            )
            user_row = (
                await session.execute(
                    sql_text(
                        "SELECT id, seq FROM agent.messages "
                        "WHERE run_id = :run_id AND role = 'user'"
                    ),
                    {"run_id": claim.run_id},
                )
            ).mappings().first()
            if user_row is None:
                raise TurnVersionConflictError(
                    "cannot complete a run without its committed user input"
                )
            reply_message_id = uuid4()
            message_payload = {
                "batch_id": str(output.batch_id) if output.batch_id else None,
                "goal_id": str(output.goal_id) if output.goal_id else None,
                "degraded": output.degraded,
                "checkpoint_id": checkpoint.checkpoint_id,
            }
            await session.execute(
                sql_text(
                    "INSERT INTO agent.messages "
                    "(id, conversation_id, tenant_id, run_id, seq, role, content, payload) "
                    "VALUES (:id, :conversation_id, :tenant_id, :run_id, :seq, "
                    "'assistant', :content, CAST(:payload AS jsonb))"
                ),
                {
                    "id": reply_message_id,
                    "conversation_id": claim.conversation_id,
                    "tenant_id": tenant_id,
                    "run_id": claim.run_id,
                    "seq": reply_seq,
                    "content": output.reply_text,
                    "payload": json.dumps(message_payload, ensure_ascii=False),
                },
            )
            if output.batch_id is not None:
                await session.execute(
                    sql_text(
                        "INSERT INTO agent.product_batches "
                        "(id, conversation_id, tenant_id, run_id, message_id, "
                        "message_seq, goal_id, items, degraded) "
                        "VALUES (:id, :conversation_id, :tenant_id, :run_id, "
                        ":message_id, :message_seq, :goal_id, CAST(:items AS jsonb), "
                        ":degraded)"
                    ),
                    {
                        "id": output.batch_id,
                        "conversation_id": claim.conversation_id,
                        "tenant_id": tenant_id,
                        "run_id": claim.run_id,
                        "message_id": reply_message_id,
                        "message_seq": reply_seq,
                        "goal_id": output.goal_id,
                        "items": json.dumps(output.batch_items, ensure_ascii=False),
                        "degraded": output.degraded,
                    },
                )
            snapshot["message_id"] = str(reply_message_id)
            snapshot["message_seq"] = reply_seq
            snapshot["user_message_id"] = str(user_row["id"])
            snapshot["user_message_seq"] = int(user_row["seq"])
            snapshot["conversation_id"] = str(claim.conversation_id)
            snapshot["run_id"] = str(claim.run_id)

            updated_run = (
                await session.execute(
                    sql_text(
                        "UPDATE agent.runs SET status = 'completed', "
                        "response_message_id = :message_id, "
                        "committed_checkpoint_id = :checkpoint_id, "
                        "completion_snapshot = CAST(:snapshot AS jsonb), "
                        "completed_at = now(), updated_at = now() "
                        "WHERE id = :run_id AND execution_version = :execution_version "
                        "AND status = 'running' RETURNING id"
                    ),
                    {
                        "message_id": reply_message_id,
                        "checkpoint_id": checkpoint.checkpoint_id,
                        "snapshot": json.dumps(snapshot, ensure_ascii=False),
                        "run_id": claim.run_id,
                        "execution_version": claim.execution_version,
                    },
                )
            ).first()
            if updated_run is None:
                raise TurnVersionConflictError("run conditional update failed")

            updated_conversation = (
                await session.execute(
                    sql_text(
                        "UPDATE agent.conversations SET active_run_id = NULL, "
                        "lease_owner = NULL, lease_expires_at = NULL, "
                        "last_committed_checkpoint_id = :checkpoint_id, "
                        "last_committed_run_id = :run_id, updated_at = now() "
                        "WHERE id = :cid AND active_run_id = :run_id "
                        "AND execution_version = :execution_version "
                        "AND lease_owner = :lease_owner "
                        "AND lease_expires_at > now() RETURNING id"
                    ),
                    {
                        "checkpoint_id": checkpoint.checkpoint_id,
                        "run_id": claim.run_id,
                        "cid": claim.conversation_id,
                        "execution_version": claim.execution_version,
                        "lease_owner": self._owner_id,
                    },
                )
            ).first()
            if updated_conversation is None:
                raise TurnVersionConflictError("conversation conditional update failed")

        return TurnResult(
            conversation_id=claim.conversation_id,
            run_id=claim.run_id,
            status="completed",
            execution_version=claim.execution_version,
            duplicate=False,
            reply=snapshot,
        )

    async def execute_turn(
        self,
        context: TenantContext,
        conversation_id: UUID | str,
        *,
        client_message_id: str,
        text: str,
        reference_batch_id: UUID | str | None = None,
    ) -> TurnResult:
        """Run T1, the fixed graph and T2 for a new turn (or return duplicate status)."""
        claim = await self.claim_turn(
            context,
            conversation_id,
            client_message_id=client_message_id,
            text=text,
            reference_batch_id=reference_batch_id,
        )
        if claim.duplicate:
            return self._result_from_claim(claim)
        checkpoint = await self.advance_graph(context, claim)
        return await self.complete_turn(context, claim, checkpoint)

    # ----------------------------------------------------------------- recovery
    async def recover_turn(
        self,
        context: TenantContext,
        conversation_id: UUID | str,
        run_id: UUID | str | None = None,
        *,
        previous_executor_stopped: bool
        | Callable[[str], Awaitable[bool]] = False,
    ) -> TurnResult:
        """Recover a run whose lease expired after the previous executor stopped.

        The old executor must be explicitly confirmed stopped outside any held
        database transaction. A valid final checkpoint for the run is committed
        once by T2 under a new execution version; otherwise the run is marked
        RECONCILING and the thread stays blocked for manual inspection.
        """
        tenant_id, user_id = self._require_actor(context)
        cid = _parse_uuid(conversation_id, "conversation_id")
        rid = _parse_uuid(run_id, "run_id") if run_id is not None else None

        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            conversation = await self._fetch_conversation_row(session, context, cid)
            active_run_id = conversation["active_run_id"]
            if active_run_id is None:
                if rid is None:
                    raise TurnNotFoundError("conversation has no active run")
                run_row = await self._fetch_run_row(session, cid, run_id=rid)
                if run_row is None:
                    raise TurnNotFoundError("run was not found")
                if run_row["status"] == "completed":
                    claim = self._claim_from_existing(conversation, run_row)
                    return self._result_from_claim(claim)
                raise ReconciliationRequiredError(
                    "run is not active and requires manual reconciliation"
                )
            if rid is not None and active_run_id != rid:
                raise TurnVersionConflictError(
                    "requested run is not the active run of this conversation"
                )
            rid = active_run_id
            run_row = await self._fetch_run_row(session, cid, run_id=rid)
            if run_row is None:
                raise TurnNotFoundError("active run was not found")
            if run_row["status"] == "completed":
                claim = self._claim_from_existing(conversation, run_row)
                return self._result_from_claim(claim)
            if run_row["status"] == "reconciling":
                raise ReconciliationRequiredError(
                    "run is already marked RECONCILING"
                )
            if (
                conversation["lease_expires_at"] is None
                or bool(conversation["lease_active"])
            ):
                raise LeaseNotExpiredError(
                    "execution lease has not expired; recovery is not allowed"
                )
            old_owner = conversation["lease_owner"]
            old_version = int(conversation["execution_version"])
            if not old_owner:
                raise ReconciliationRequiredError("lease owner is missing")
            if (
                run_row["status"] != "running"
                or int(run_row["execution_version"]) != old_version
            ):
                raise ReconciliationRequiredError(
                    "run and conversation execution versions do not match"
                )
            run_checkpoint_version = int(run_row["checkpoint_version"])
            run_client_message_id = run_row["client_message_id"]
            run_request_digest = run_row["request_digest"]
            thread_id = conversation["thread_id"]

        # External execution-liveness check happens with no database tx open.
        if callable(previous_executor_stopped):
            stopped = bool(await previous_executor_stopped(old_owner))
        else:
            stopped = bool(previous_executor_stopped)
        if not stopped:
            raise ExecutorNotStoppedError(
                "previous executor is still active; recovery refused"
            )

        new_version = old_version + 1
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            conversation = await self._fetch_conversation_row(
                session, context, cid, lock=True
            )
            run_row = await self._fetch_run_row(
                session, cid, run_id=rid, lock=True
            )
            if (
                conversation["active_run_id"] != rid
                or int(conversation["execution_version"]) != old_version
                or conversation["lease_owner"] != old_owner
                or bool(conversation["lease_active"])
                or run_row is None
                or run_row["status"] != "running"
                or int(run_row["execution_version"]) != old_version
            ):
                raise TurnVersionConflictError(
                    "recovery claim raced with another executor"
                )
            updated_conversation = (
                await session.execute(
                    sql_text(
                        "UPDATE agent.conversations SET execution_version = :new_version, "
                        "lease_owner = :lease_owner, "
                        "lease_expires_at = now() + "
                        "make_interval(secs => CAST(:lease_ttl AS double precision)), "
                        "updated_at = now() "
                        "WHERE id = :cid AND active_run_id = :run_id "
                        "AND execution_version = :old_version "
                        "AND lease_owner = :old_owner "
                        "AND lease_expires_at <= now() RETURNING id"
                    ),
                    {
                        "new_version": new_version,
                        "lease_owner": self._owner_id,
                        "lease_ttl": self._lease_ttl_seconds,
                        "cid": cid,
                        "run_id": rid,
                        "old_version": old_version,
                        "old_owner": old_owner,
                    },
                )
            ).first()
            updated_run = (
                await session.execute(
                    sql_text(
                        "UPDATE agent.runs SET execution_version = :new_version, "
                        "recovery_count = recovery_count + 1, updated_at = now() "
                        "WHERE id = :run_id AND execution_version = :old_version "
                        "AND status = 'running' RETURNING id"
                    ),
                    {
                        "new_version": new_version,
                        "run_id": rid,
                        "old_version": old_version,
                    },
                )
            ).first()
            if updated_conversation is None or updated_run is None:
                raise TurnVersionConflictError(
                    "recovery claim raced with another executor"
                )

        recovery_claim = TurnClaim(
            conversation_id=cid,
            tenant_id=tenant_id,
            user_id=user_id,
            thread_id=thread_id,
            run_id=rid,
            execution_version=new_version,
            checkpoint_version=run_checkpoint_version,
            status="running",
            duplicate=False,
            client_message_id=run_client_message_id,
            request_digest=run_request_digest,
            owner_id=self._owner_id,
            recovered=True,
        )

        try:
            snapshot = await self._wrapped_graph.aget_state(
                tenant_id=tenant_id,
                thread_id=thread_id,
                request_id=context.request_id,
                actor_user_id=user_id,
            )
        except Exception as exc:
            raise TurnExecutionError(
                "checkpoint state could not be read during recovery"
            ) from exc
        values = dict(getattr(snapshot, "values", None) or {})
        checkpoint_id = self._extract_checkpoint_id(snapshot)
        final_valid = False
        if checkpoint_id:
            try:
                parse_final_state(
                    values,
                    expected_run_id=rid,
                    expected_checkpoint_version=run_checkpoint_version,
                )
                final_valid = True
            except CheckpointStateInvalidError:
                final_valid = False

        if not final_valid:
            async with self._tenant_tx(context) as session:
                await self._require_membership(session, tenant_id, user_id)
                await self._fetch_conversation_row(
                    session, context, cid, lock=True
                )
                await session.execute(
                    sql_text(
                        "UPDATE agent.runs SET status = 'reconciling', "
                        "error_code = 'RECONCILIATION_REQUIRED', "
                        "error_reason = 'final_checkpoint_missing_or_invalid', "
                        "updated_at = now() "
                        "WHERE id = :run_id AND execution_version = :new_version "
                        "AND status = 'running'"
                    ),
                    {"run_id": rid, "new_version": new_version},
                )
            raise ReconciliationRequiredError(
                "no valid final checkpoint found; run marked RECONCILING"
            )

        checkpoint = GraphCheckpoint(
            run_id=rid,
            execution_version=new_version,
            checkpoint_version=run_checkpoint_version,
            checkpoint_id=checkpoint_id,
            state=values,
        )
        return await self.complete_turn(context, recovery_claim, checkpoint)
