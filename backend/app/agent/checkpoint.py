"""Independent AsyncPostgresSaver connection pool and tenant-scoped access.

The checkpoint database (``cm_checkpoint``) is isolated from the business
database. Runtime code only ever uses the app role through a bounded psycopg
async pool (``autocommit=True``, ``dict_row``, size 1-4) and never executes
DDL. Schema creation is performed once by the independent migration module
(``checkpoint_migration.py``) using the migrator role.

Every checkpoint read/write goes through :class:`ThreadAuthorizer`: thread ids
are namespaced by tenant and a small ownership registry rejects reuse of a
thread id by another tenant (F17). Callers cannot pass raw Saver configs with
an unmanaged ``thread_id`` through :class:`AuthorizedGraph`.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID, uuid4

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from typing import TypedDict

from app.core.config import Settings

logger = logging.getLogger(__name__)

_THREAD_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")
_SCOPED_THREAD_ID_MAX_LEN = 200
_REGISTRY_TABLE = "cm_thread_owners"


class CheckpointError(Exception):
    """Base error for checkpoint runtime and access failures."""


class CheckpointConfigurationError(CheckpointError):
    """Checkpoint pool or migration configuration is missing/invalid."""


class CheckpointStartupError(CheckpointError):
    """The checkpoint pool could not be opened or verified for read/write."""


class CheckpointAccessDeniedError(CheckpointError):
    """Caller attempted to bypass server-side thread scoping."""

    code = "checkpoint_access_denied"


class InvalidThreadIdError(CheckpointError):
    """Thread id does not match the accepted server-side format."""

    code = "checkpoint_invalid_thread_id"


class MissingTenantContextError(CheckpointError):
    """Checked operation has no valid tenant context."""

    code = "checkpoint_tenant_context_missing"


class CrossTenantThreadError(CheckpointError):
    """Thread id is owned by another tenant; access is rejected."""

    code = "checkpoint_cross_tenant_denied"


class SecurityEventSink(Protocol):
    """Sanitized security-event recorder (typically ``iam.record_security_event``)."""

    async def __call__(
        self,
        *,
        event_type: str,
        reason: str,
        request_id: str | None,
        tenant_id: UUID | None,
        actor_user_id: UUID | None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class ThreadKey:
    """Server-side mapping from a tenant-owned conversation to a Saver thread."""

    tenant_id: UUID
    thread_id: str

    @property
    def scoped_thread_id(self) -> str:
        return f"cm:{self.tenant_id.hex}:{self.thread_id}"


def _safe_uuid(value: UUID | str | None) -> UUID | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value).strip())
    except (ValueError, AttributeError, TypeError):
        return None


def build_thread_key(tenant_id: UUID | str | None, thread_id: str | None) -> ThreadKey:
    """Build a deterministic tenant-scoped thread key.

    A missing or malformed tenant context is rejected outright. Thread ids are
    validated so malicious separators cannot create ambiguous namespaces.
    """
    tenant_uuid = _safe_uuid(tenant_id)
    if tenant_uuid is None:
        raise MissingTenantContextError(
            "tenant context is required for checkpoint access"
        )
    if not isinstance(thread_id, str) or not _THREAD_ID_PATTERN.fullmatch(thread_id):
        raise InvalidThreadIdError("thread_id is not a valid checkpoint thread id")
    key = ThreadKey(tenant_uuid, thread_id)
    if len(key.scoped_thread_id) > _SCOPED_THREAD_ID_MAX_LEN:
        raise InvalidThreadIdError("scoped thread id exceeds the allowed length")
    return key


class ThreadAuthorizer:
    """Resolve and authorize tenant-scoped checkpoint thread keys.

    The registry table ``cm_thread_owners`` stores only ``(thread_id, tenant_id)``.
    The first tenant to use a raw thread id becomes its owner; any other tenant
    attempting the same thread id is denied and a sanitized security event is
    emitted before the state is ever read.
    """

    def __init__(
        self,
        pool: AsyncConnectionPool,
        *,
        security_events: SecurityEventSink | None = None,
    ) -> None:
        self._pool = pool
        self._security_events = security_events

    async def authorize(
        self,
        tenant_id: UUID | str | None,
        thread_id: str | None,
        *,
        request_id: str | None = None,
        actor_user_id: UUID | str | None = None,
    ) -> ThreadKey:
        actor_uuid = _safe_uuid(actor_user_id)
        try:
            key = build_thread_key(tenant_id, thread_id)
        except MissingTenantContextError:
            await self._record(
                event_type="checkpoint_tenant_context_missing",
                reason="tenant_context_missing",
                request_id=request_id,
                tenant_id=None,
                actor_user_id=actor_uuid,
            )
            raise

        owner = await self._claim_and_read_owner(key.thread_id, key.tenant_id)
        if owner != key.tenant_id:
            await self._record(
                event_type="checkpoint_cross_tenant_denied",
                reason="thread_owner_mismatch",
                request_id=request_id,
                tenant_id=key.tenant_id,
                actor_user_id=actor_uuid,
            )
            raise CrossTenantThreadError(
                "thread is not accessible in the caller's tenant context"
            )
        return key

    async def _claim_and_read_owner(self, thread_id: str, tenant_id: UUID) -> UUID:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                "INSERT INTO cm_thread_owners (thread_id, tenant_id) "
                "VALUES (%s, %s) ON CONFLICT (thread_id) DO NOTHING "
                "RETURNING tenant_id",
                (thread_id, tenant_id),
            )
            row = await cursor.fetchone()
            if row is not None:
                owner = _safe_uuid(row["tenant_id"])
                if owner is not None:
                    return owner
            cursor = await connection.execute(
                "SELECT tenant_id FROM cm_thread_owners WHERE thread_id = %s",
                (thread_id,),
            )
            row = await cursor.fetchone()
        owner = _safe_uuid(row["tenant_id"]) if row is not None else None
        if owner is None:
            raise CheckpointAccessDeniedError(
                "checkpoint thread ownership could not be resolved"
            )
        return owner

    async def _record(
        self,
        *,
        event_type: str,
        reason: str,
        request_id: str | None,
        tenant_id: UUID | None,
        actor_user_id: UUID | None,
    ) -> None:
        sink = self._security_events
        if sink is None:
            logger.warning(
                "security_event_unrecorded type=%s reason=%s request_id=%s tenant_id=%s",
                event_type,
                reason,
                request_id,
                tenant_id,
            )
            return
        try:
            await sink(
                event_type=event_type,
                reason=reason,
                request_id=request_id,
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
            )
        except Exception:
            # Denial must stand even if the audit sink is temporarily unavailable.
            logger.error(
                "security_event_sink_failed type=%s reason=%s request_id=%s",
                event_type,
                reason,
                request_id,
                exc_info=True,
            )


def _merge_config(config: dict[str, Any] | None, scoped_thread_id: str) -> dict[str, Any]:
    merged = dict(config or {})
    configurable = dict(merged.get("configurable") or {})
    if "thread_id" in configurable:
        raise CheckpointAccessDeniedError(
            "thread_id is server-managed and cannot be supplied by callers"
        )
    configurable["thread_id"] = scoped_thread_id
    merged["configurable"] = configurable
    return merged


class AuthorizedGraph:
    """Thin wrapper requiring tenant authorization before touching the graph.

    The wrapped graph must be compiled with the runtime's AsyncPostgresSaver.
    Callers cannot inject ``configurable.thread_id``; it is always derived from
    the authorized tenant key.
    """

    def __init__(self, graph: Any, *, authorizer: ThreadAuthorizer) -> None:
        if isinstance(graph, AuthorizedGraph):
            raise CheckpointConfigurationError("graph is already authorized")
        self._graph = graph
        self._authorizer = authorizer

    async def ainvoke(
        self,
        input: Any,
        *,
        tenant_id: UUID | str | None,
        thread_id: str | None,
        request_id: str | None = None,
        actor_user_id: UUID | str | None = None,
        config: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        key = await self._authorizer.authorize(
            tenant_id,
            thread_id,
            request_id=request_id,
            actor_user_id=actor_user_id,
        )
        return await self._graph.ainvoke(
            input, _merge_config(config, key.scoped_thread_id), **kwargs
        )

    async def aget_state(
        self,
        *,
        tenant_id: UUID | str | None,
        thread_id: str | None,
        request_id: str | None = None,
        actor_user_id: UUID | str | None = None,
        config: dict[str, Any] | None = None,
    ) -> Any:
        key = await self._authorizer.authorize(
            tenant_id,
            thread_id,
            request_id=request_id,
            actor_user_id=actor_user_id,
        )
        return await self._graph.aget_state(_merge_config(config, key.scoped_thread_id))

    async def aupdate_state(
        self,
        values: dict[str, Any],
        *,
        tenant_id: UUID | str | None,
        thread_id: str | None,
        request_id: str | None = None,
        actor_user_id: UUID | str | None = None,
        config: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        key = await self._authorizer.authorize(
            tenant_id,
            thread_id,
            request_id=request_id,
            actor_user_id=actor_user_id,
        )
        return await self._graph.aupdate_state(
            _merge_config(config, key.scoped_thread_id), values, **kwargs
        )

    async def aget_state_history(
        self,
        *,
        tenant_id: UUID | str | None,
        thread_id: str | None,
        request_id: str | None = None,
        actor_user_id: UUID | str | None = None,
        config: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        key = await self._authorizer.authorize(
            tenant_id,
            thread_id,
            request_id=request_id,
            actor_user_id=actor_user_id,
        )
        return self._graph.aget_state_history(
            _merge_config(config, key.scoped_thread_id), **kwargs
        )

    @property
    def graph(self) -> Any:
        return self._graph

    @property
    def authorizer(self) -> ThreadAuthorizer:
        return self._authorizer


class _ProbeState(TypedDict, total=False):
    value: int


def _probe_increment(state: _ProbeState) -> dict[str, int]:
    return {"value": int(state.get("value", 0)) + 1}


def build_probe_graph(checkpointer: AsyncPostgresSaver) -> Any:
    """Build a fixed deterministic single-node graph for Saver smoke checks."""
    builder = StateGraph(_ProbeState)
    builder.add_node("increment", _probe_increment)
    builder.add_edge(START, "increment")
    builder.add_edge("increment", END)
    return builder.compile(checkpointer=checkpointer)


async def verify_checkpoint_read_write(saver: AsyncPostgresSaver) -> None:
    """Prove the runtime role can persist and read back a checkpoint.

    No DDL is attempted. A unique probe thread is removed through the public
    Saver API (never by mutating Saver tables directly).
    """
    probe_thread = f"__cm_probe__{uuid4().hex}"
    graph = build_probe_graph(saver)
    config = {"configurable": {"thread_id": probe_thread}}
    try:
        result = await graph.ainvoke({"value": 41}, config)
        snapshot = await graph.aget_state(config)
        state_value = (snapshot.values or {}).get("value")
        if result.get("value") != 42 or state_value != 42:
            raise CheckpointStartupError(
                "checkpoint read/write verification returned unexpected state"
            )
    finally:
        try:
            await saver.adelete_thread(probe_thread)
        except Exception:
            logger.warning("checkpoint probe cleanup failed", exc_info=True)


def create_checkpoint_pool(settings: Settings) -> AsyncConnectionPool:
    """Create (but do not open) the per-process async Saver connection pool."""
    if not settings.checkpoint_app_password.get_secret_value():
        raise CheckpointConfigurationError(
            "CHECKPOINT_APP_PASSWORD is required for the checkpoint pool"
        )
    if not (
        1
        <= settings.checkpoint_pool_min_size
        <= settings.checkpoint_pool_max_size
        <= 4
    ):
        raise CheckpointConfigurationError(
            "checkpoint pool must satisfy 1 <= min <= max <= 4"
        )
    try:
        conninfo = settings.checkpoint_app_conninfo()
    except ValueError as exc:
        raise CheckpointConfigurationError(str(exc)) from None
    kwargs = {
        "autocommit": True,
        "row_factory": dict_row,
        "prepare_threshold": 0,
        "connect_timeout": settings.checkpoint_connect_timeout_sec,
    }
    return AsyncConnectionPool(
        conninfo=conninfo,
        min_size=settings.checkpoint_pool_min_size,
        max_size=settings.checkpoint_pool_max_size,
        kwargs=kwargs,
        open=False,
        timeout=settings.checkpoint_pool_timeout_sec,
        name="cm_checkpoint_pool",
    )


class CheckpointRuntime:
    """Per-process pool, Saver and authorized graph wrapper."""

    def __init__(
        self,
        *,
        pool: AsyncConnectionPool,
        saver: AsyncPostgresSaver,
        authorizer: ThreadAuthorizer,
    ) -> None:
        self.pool = pool
        self.saver = saver
        self.authorizer = authorizer

    def wrap(self, graph: Any) -> AuthorizedGraph:
        return AuthorizedGraph(graph, authorizer=self.authorizer)

    async def probe_read_write(self) -> None:
        """Verify runtime read/write capability without any DDL."""
        await verify_checkpoint_read_write(self.saver)

    async def aclose(self) -> None:
        await self.pool.close()


async def open_checkpoint_runtime(
    settings: Settings,
    *,
    security_events: SecurityEventSink | None = None,
    verify: bool = True,
    open_timeout: float | None = None,
) -> CheckpointRuntime:
    """Open and optionally probe the per-process checkpoint runtime.

    Startup verification only exercises read/write through the public Saver
    API. Schema setup is strictly the migrator's responsibility.
    """
    pool = create_checkpoint_pool(settings)
    timeout = open_timeout or max(settings.checkpoint_pool_timeout_sec, 5.0)
    try:
        await pool.open(wait=True, timeout=timeout)
        saver = AsyncPostgresSaver(pool)
        if verify:
            await verify_checkpoint_read_write(saver)
        authorizer = ThreadAuthorizer(pool, security_events=security_events)
        return CheckpointRuntime(pool=pool, saver=saver, authorizer=authorizer)
    except CheckpointError:
        await pool.close()
        raise
    except Exception as exc:
        await pool.close()
        raise CheckpointStartupError(
            "checkpoint runtime failed to open or pass read/write verification"
        ) from exc


# Keep a typed alias for callers building custom sinks without importing Protocol.
SecurityEventCallable = Callable[..., Awaitable[None]]
