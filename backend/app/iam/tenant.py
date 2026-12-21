"""Transaction-local tenant context for PostgreSQL RLS.

The database policies read ``app.tenant_id`` through
``iam.current_tenant_id()``. ``set_config(..., true)`` makes the value local to
the current transaction, so pooled connections never leak a previous tenant to
the next request.
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

DbConnection = AsyncConnection | AsyncSession


class TenantContextError(Exception):
    """Raised when tenant context is missing or invalid; requests must stop."""

    def __init__(
        self, code: str, reason: str, *, request_id: str | None = None
    ) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.request_id = request_id


@dataclass(frozen=True)
class TenantContext:
    tenant_id: UUID
    user_id: UUID | None = None
    request_id: str | None = None


def _parse_uuid(value: UUID | str, field: str) -> UUID:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            try:
                return UUID(stripped)
            except ValueError:
                pass
    raise TenantContextError(
        "TENANT_CONTEXT_INVALID", f"{field} must be a valid UUID"
    )


def build_tenant_context(
    tenant_id: UUID | str | None,
    *,
    user_id: UUID | str | None = None,
    request_id: str | None = None,
) -> TenantContext:
    """Validate and normalize caller-supplied tenant context."""
    if tenant_id is None or (isinstance(tenant_id, str) and not tenant_id.strip()):
        raise TenantContextError(
            "TENANT_CONTEXT_MISSING",
            "tenant context is required",
            request_id=request_id,
        )
    try:
        parsed_tenant = _parse_uuid(tenant_id, "tenant_id")
        parsed_user = (
            None if user_id is None else _parse_uuid(user_id, "user_id")
        )
    except TenantContextError as exc:
        raise TenantContextError(
            exc.code, exc.reason, request_id=request_id
        ) from None
    return TenantContext(
        tenant_id=parsed_tenant,
        user_id=parsed_user,
        request_id=request_id,
    )


async def apply_tenant_context(
    connection: DbConnection, context: TenantContext
) -> None:
    """Bind transaction-local tenant/user settings for the current transaction."""
    await connection.execute(
        text(
            "SELECT set_config('app.tenant_id', :tenant_id, true), "
            "set_config('app.user_id', :user_id, true)"
        ),
        {
            "tenant_id": str(context.tenant_id),
            "user_id": str(context.user_id) if context.user_id else "",
        },
    )


async def clear_tenant_context(connection: DbConnection) -> None:
    """Clear transaction-local tenant/user settings."""
    await connection.execute(
        text(
            "SELECT set_config('app.tenant_id', '', true), "
            "set_config('app.user_id', '', true)"
        )
    )


async def get_current_tenant_id(connection: DbConnection) -> UUID:
    """Return the transaction-local tenant id or reject the operation."""
    raw = (
        await connection.execute(
            text("SELECT NULLIF(current_setting('app.tenant_id', true), '')")
        )
    ).scalar_one_or_none()
    if raw is None:
        raise TenantContextError(
            "TENANT_CONTEXT_MISSING",
            "transaction tenant context is missing",
        )
    try:
        return UUID(str(raw))
    except ValueError:
        raise TenantContextError(
            "TENANT_CONTEXT_INVALID",
            "transaction tenant context is invalid",
        ) from None
