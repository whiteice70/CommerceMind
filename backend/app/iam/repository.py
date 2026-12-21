"""Tenant-scoped repository helpers. RLS enforces the final boundary."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from .tenant import get_current_tenant_id

DbConnection = AsyncConnection | AsyncSession

MEMBERSHIP_ROLES = ("consumer", "operator", "support", "tenant_admin")


async def list_current_tenant(connection: DbConnection) -> dict[str, Any] | None:
    """Return the tenant bound by the transaction-local context, if any."""
    await get_current_tenant_id(connection)
    row = (
        await connection.execute(
            text(
                "SELECT id, slug, name, status FROM iam.tenants "
                "ORDER BY created_at, id LIMIT 1"
            )
        )
    ).mappings().first()
    return dict(row) if row is not None else None


async def list_current_members(connection: DbConnection) -> list[dict[str, Any]]:
    """List members visible inside the current tenant context."""
    await get_current_tenant_id(connection)
    result = await connection.execute(
        text(
            "SELECT m.user_id, u.email, u.display_name, m.role "
            "FROM iam.memberships m "
            "JOIN iam.users u ON u.id = m.user_id "
            "ORDER BY u.email"
        )
    )
    return [dict(row) for row in result.mappings().all()]


async def add_member(
    connection: DbConnection, *, user_id: UUID | str, role: str
) -> None:
    """Add a member to the tenant bound by the transaction-local context."""
    tenant_id = await get_current_tenant_id(connection)
    if role not in MEMBERSHIP_ROLES:
        raise ValueError(f"unsupported membership role: {role}")
    member_id = user_id if isinstance(user_id, UUID) else UUID(str(user_id))
    # tenant_id comes from the transaction context, never from request input.
    await connection.execute(
        text(
            "INSERT INTO iam.memberships (tenant_id, user_id, role) "
            "VALUES (:tenant_id, :user_id, :role)"
        ),
        {"tenant_id": tenant_id, "user_id": member_id, "role": role},
    )
