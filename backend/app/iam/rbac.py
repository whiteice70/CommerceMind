"""Role and permission matrix for CommerceMind V2.6.1."""
from __future__ import annotations

from enum import Enum


class Role(str, Enum):
    CONSUMER = "consumer"
    OPERATOR = "operator"
    SUPPORT = "support"
    TENANT_ADMIN = "tenant_admin"
    PLATFORM_ADMIN = "platform_admin"


class Permission(str, Enum):
    CONVERSATION_CHAT = "conversation:chat"
    CART_MANAGE_OWN = "cart:manage_own"
    ORDER_READ_OWN = "order:read_own"
    TICKET_CREATE = "ticket:create"
    TICKET_CLAIM = "ticket:claim"
    TICKET_RESOLVE = "ticket:resolve"
    TENANT_CONVERSATIONS_READ = "tenant:conversations:read"
    TENANT_METRICS_READ = "tenant:metrics:read"
    CATALOG_IMPORT = "admin:catalog:import"
    KNOWLEDGE_PUBLISH = "admin:knowledge:publish"
    MEMBER_MANAGE = "admin:member:manage"
    PLATFORM_TENANTS_READ = "platform:tenants:read"
    PLATFORM_METRICS_READ = "platform:metrics:read"
    PLATFORM_TRACES_READ = "platform:traces:read"


CONSUMER_PERMISSIONS = frozenset(
    {
        Permission.CONVERSATION_CHAT,
        Permission.CART_MANAGE_OWN,
        Permission.ORDER_READ_OWN,
        Permission.TICKET_CREATE,
    }
)
OPERATOR_PERMISSIONS = frozenset(
    {
        Permission.CATALOG_IMPORT,
        Permission.KNOWLEDGE_PUBLISH,
        Permission.TENANT_METRICS_READ,
    }
)
SUPPORT_PERMISSIONS = frozenset(
    {
        Permission.TICKET_CLAIM,
        Permission.TICKET_RESOLVE,
        Permission.TENANT_CONVERSATIONS_READ,
    }
)
TENANT_ADMIN_PERMISSIONS = frozenset(
    {
        Permission.CATALOG_IMPORT,
        Permission.KNOWLEDGE_PUBLISH,
        Permission.MEMBER_MANAGE,
        Permission.TENANT_METRICS_READ,
        Permission.TENANT_CONVERSATIONS_READ,
        Permission.TICKET_CLAIM,
        Permission.TICKET_RESOLVE,
    }
)
PLATFORM_ADMIN_PERMISSIONS = frozenset(
    {
        Permission.PLATFORM_TENANTS_READ,
        Permission.PLATFORM_METRICS_READ,
        Permission.PLATFORM_TRACES_READ,
    }
)

ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.CONSUMER: CONSUMER_PERMISSIONS,
    Role.OPERATOR: OPERATOR_PERMISSIONS,
    Role.SUPPORT: SUPPORT_PERMISSIONS,
    Role.TENANT_ADMIN: TENANT_ADMIN_PERMISSIONS,
    Role.PLATFORM_ADMIN: PLATFORM_ADMIN_PERMISSIONS,
}


def parse_role(value: Role | str) -> Role:
    if isinstance(value, Role):
        return value
    return Role(str(value))


def parse_permission(value: Permission | str) -> Permission:
    if isinstance(value, Permission):
        return value
    return Permission(str(value))


def permissions_for(role: Role | str) -> frozenset[Permission]:
    try:
        parsed = parse_role(role)
    except ValueError:
        return frozenset()
    return ROLE_PERMISSIONS[parsed]


def has_permission(role: Role | str, permission: Permission | str) -> bool:
    try:
        parsed_permission = parse_permission(permission)
    except ValueError:
        return False
    return parsed_permission in permissions_for(role)
