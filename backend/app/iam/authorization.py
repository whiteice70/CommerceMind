"""Generic authorization helpers: RBAC checks and own-resource ownership."""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from .rbac import Permission, Role, has_permission
from .tenant import TenantContext


class AccessDeniedError(Exception):
    """Generic authorization failure; never reveals whether a resource exists."""

    def __init__(self, code: str, message: str = "access denied") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class OwnedResource:
    tenant_id: UUID
    owner_user_id: UUID


def require_permission(role: Role | str, permission: Permission | str) -> None:
    if not has_permission(role, permission):
        raise AccessDeniedError("PERMISSION_DENIED", "permission denied")


def is_own_resource(
    context: TenantContext | None, resource: OwnedResource | None
) -> bool:
    return bool(
        context is not None
        and context.user_id is not None
        and resource is not None
        and resource.tenant_id == context.tenant_id
        and resource.owner_user_id == context.user_id
    )


def authorize_own_resource(
    context: TenantContext | None,
    resource: OwnedResource | None,
    *,
    role: Role | str | None = None,
    permission: Permission | str | None = None,
) -> OwnedResource:
    """Authorize a personal resource (order, cart, conversation, ...).

    Requires an authenticated user, matching tenant, matching owner and — when
    a permission is supplied — an RBAC grant for the caller's role. All denials
    share a single non-enumerating error code for missing/foreign resources.
    """
    if context is None or context.user_id is None:
        raise AccessDeniedError(
            "AUTHENTICATION_REQUIRED", "authenticated user context is required"
        )
    if permission is not None and (
        role is None or not has_permission(role, permission)
    ):
        raise AccessDeniedError("PERMISSION_DENIED", "permission denied")
    if not is_own_resource(context, resource):
        raise AccessDeniedError("RESOURCE_NOT_VISIBLE", "resource is not visible")
    assert resource is not None
    return resource
