from __future__ import annotations

import pytest

from app.iam.authorization import AccessDeniedError, require_permission
from app.iam.rbac import Permission, Role, has_permission, permissions_for


@pytest.mark.parametrize(
    ("role", "permission"),
    [
        (Role.CONSUMER, Permission.CONVERSATION_CHAT),
        (Role.CONSUMER, Permission.CART_MANAGE_OWN),
        (Role.CONSUMER, Permission.ORDER_READ_OWN),
        (Role.CONSUMER, Permission.TICKET_CREATE),
        (Role.OPERATOR, Permission.CATALOG_IMPORT),
        (Role.OPERATOR, Permission.KNOWLEDGE_PUBLISH),
        (Role.OPERATOR, Permission.TENANT_METRICS_READ),
        (Role.SUPPORT, Permission.TICKET_CLAIM),
        (Role.SUPPORT, Permission.TICKET_RESOLVE),
        (Role.SUPPORT, Permission.TENANT_CONVERSATIONS_READ),
        (Role.TENANT_ADMIN, Permission.MEMBER_MANAGE),
        (Role.TENANT_ADMIN, Permission.CATALOG_IMPORT),
        (Role.TENANT_ADMIN, Permission.TICKET_CLAIM),
        (Role.PLATFORM_ADMIN, Permission.PLATFORM_TENANTS_READ),
        (Role.PLATFORM_ADMIN, Permission.PLATFORM_METRICS_READ),
        (Role.PLATFORM_ADMIN, Permission.PLATFORM_TRACES_READ),
    ],
)
def test_role_permission_matrix_allows_expected_actions(role, permission):
    assert has_permission(role, permission) is True
    assert has_permission(role.value, permission.value) is True


@pytest.mark.parametrize(
    ("role", "permission"),
    [
        (Role.CONSUMER, Permission.KNOWLEDGE_PUBLISH),
        (Role.CONSUMER, Permission.MEMBER_MANAGE),
        (Role.CONSUMER, Permission.PLATFORM_TENANTS_READ),
        (Role.OPERATOR, Permission.MEMBER_MANAGE),
        (Role.OPERATOR, Permission.TENANT_CONVERSATIONS_READ),
        (Role.SUPPORT, Permission.CATALOG_IMPORT),
        (Role.SUPPORT, Permission.PLATFORM_TRACES_READ),
        (Role.TENANT_ADMIN, Permission.PLATFORM_TENANTS_READ),
        (Role.PLATFORM_ADMIN, Permission.CATALOG_IMPORT),
        (Role.PLATFORM_ADMIN, Permission.CART_MANAGE_OWN),
    ],
)
def test_role_permission_matrix_denies_unrelated_actions(role, permission):
    assert has_permission(role, permission) is False


def test_unknown_role_or_permission_is_denied_safely():
    assert has_permission("unknown-role", Permission.CONVERSATION_CHAT) is False
    assert has_permission(Role.CONSUMER, "unknown:permission") is False
    assert permissions_for("unknown-role") == frozenset()


def test_require_permission_raises_typed_denial():
    require_permission(Role.OPERATOR, Permission.CATALOG_IMPORT)
    with pytest.raises(AccessDeniedError) as exc_info:
        require_permission(Role.OPERATOR, Permission.MEMBER_MANAGE)
    assert exc_info.value.code == "PERMISSION_DENIED"
    assert str(exc_info.value) == "permission denied"
