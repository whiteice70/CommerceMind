"""Sanitized security-event recording for tenant isolation violations."""
from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

logger = logging.getLogger(__name__)

DbConnection = AsyncConnection | AsyncSession


def _safe_uuid(value: UUID | str | None) -> UUID | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value).strip())
    except (ValueError, AttributeError, TypeError):
        return None


async def record_security_event(
    connection: DbConnection,
    *,
    event_type: str,
    reason: str,
    request_id: str | None = None,
    tenant_id: UUID | str | None = None,
    actor_user_id: UUID | str | None = None,
) -> None:
    """Insert one sanitized security event through a security-definer function.

    Only event metadata is stored; prompts, payloads, tokens and raw request
    bodies are never written. The caller owns the transaction boundary.
    """
    tenant_uuid = _safe_uuid(tenant_id)
    actor_uuid = _safe_uuid(actor_user_id)
    await connection.execute(
        text(
            "SELECT iam.record_security_event("
            ":event_type, :reason, :request_id, :tenant_id, :actor_user_id)"
        ),
        {
            "event_type": event_type,
            "reason": reason,
            "request_id": request_id,
            "tenant_id": tenant_uuid,
            "actor_user_id": actor_uuid,
        },
    )
    logger.warning(
        "security_event type=%s reason=%s request_id=%s tenant_id=%s",
        event_type,
        reason,
        request_id,
        tenant_uuid,
    )
