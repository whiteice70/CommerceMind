"""Application guard that rejects missing tenant context and records F17 events."""
from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .audit import record_security_event
from .tenant import TenantContext, TenantContextError, build_tenant_context

logger = logging.getLogger(__name__)


class TenantGuard:
    """Validate tenant context before work starts and persist security events.

    Security events are written in a separate short transaction so logging still
    succeeds if the request transaction is already aborted by an RLS error.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def require_context(
        self,
        tenant_id: UUID | str | None,
        *,
        user_id: UUID | str | None = None,
        request_id: str | None = None,
    ) -> TenantContext:
        try:
            return build_tenant_context(
                tenant_id, user_id=user_id, request_id=request_id
            )
        except TenantContextError as exc:
            await self._safe_record(
                event_type="tenant_context_rejected",
                reason=exc.code,
                request_id=request_id,
                tenant_id=tenant_id,
                actor_user_id=user_id,
            )
            raise

    async def record_write_rejected(
        self,
        *,
        tenant_id: UUID | str | None = None,
        user_id: UUID | str | None = None,
        request_id: str | None = None,
        reason: str = "cross_tenant_write_denied",
    ) -> None:
        """Record an application-observed cross-tenant write rejection."""
        await self._safe_record(
            event_type="tenant_write_rejected",
            reason=reason,
            request_id=request_id,
            tenant_id=tenant_id,
            actor_user_id=user_id,
        )

    async def _safe_record(
        self,
        *,
        event_type: str,
        reason: str,
        request_id: str | None,
        tenant_id: UUID | str | None,
        actor_user_id: UUID | str | None,
    ) -> None:
        try:
            async with self._session_factory() as session:
                await record_security_event(
                    session,
                    event_type=event_type,
                    reason=reason,
                    request_id=request_id,
                    tenant_id=tenant_id,
                    actor_user_id=actor_user_id,
                )
                await session.commit()
        except Exception:
            # Never let event persistence replace the original rejection.
            logger.exception("failed to persist tenant security event")
