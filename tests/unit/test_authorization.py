from __future__ import annotations

from uuid import uuid4

import pytest

from app.iam.authorization import (
    AccessDeniedError,
    OwnedResource,
    authorize_own_resource,
    is_own_resource,
)
from app.iam.rbac import Permission, Role
from app.iam.tenant import TenantContext

TENANT_A = uuid4()
TENANT_B = uuid4()
USER_A = uuid4()
USER_B = uuid4()


def _context(tenant_id=TENANT_A, user_id=USER_A) -> TenantContext:
    return TenantContext(tenant_id=tenant_id, user_id=user_id, request_id="req-own")


def _resource(tenant_id=TENANT_A, owner_user_id=USER_A) -> OwnedResource:
    return OwnedResource(tenant_id=tenant_id, owner_user_id=owner_user_id)


def test_owner_can_access_own_resource_in_same_tenant():
    resource = _resource()
    result = authorize_own_resource(
        _context(),
        resource,
        role=Role.CONSUMER,
        permission=Permission.ORDER_READ_OWN,
    )

    assert result is resource
    assert is_own_resource(_context(), resource) is True


def test_other_users_resource_is_not_visible():
    with pytest.raises(AccessDeniedError) as exc_info:
        authorize_own_resource(_context(), _resource(owner_user_id=USER_B))
    assert exc_info.value.code == "RESOURCE_NOT_VISIBLE"


def test_other_tenants_resource_is_not_visible():
    with pytest.raises(AccessDeniedError) as exc_info:
        authorize_own_resource(_context(), _resource(tenant_id=TENANT_B))
    assert exc_info.value.code == "RESOURCE_NOT_VISIBLE"


def test_missing_authentication_is_rejected():
    for context in (None, TenantContext(tenant_id=TENANT_A, user_id=None)):
        with pytest.raises(AccessDeniedError) as exc_info:
            authorize_own_resource(context, _resource())
        assert exc_info.value.code == "AUTHENTICATION_REQUIRED"


def test_missing_resource_is_not_visible():
    with pytest.raises(AccessDeniedError) as exc_info:
        authorize_own_resource(_context(), None)
    assert exc_info.value.code == "RESOURCE_NOT_VISIBLE"


def test_permission_is_checked_before_resource_access():
    with pytest.raises(AccessDeniedError) as exc_info:
        authorize_own_resource(
            _context(),
            _resource(),
            role=Role.CONSUMER,
            permission=Permission.KNOWLEDGE_PUBLISH,
        )
    assert exc_info.value.code == "PERMISSION_DENIED"

    with pytest.raises(AccessDeniedError) as missing_role:
        authorize_own_resource(
            _context(),
            _resource(),
            permission=Permission.ORDER_READ_OWN,
        )
    assert missing_role.value.code == "PERMISSION_DENIED"


def test_is_own_resource_requires_tenant_owner_and_user():
    assert is_own_resource(_context(), _resource()) is True
    assert is_own_resource(_context(), _resource(tenant_id=TENANT_B)) is False
    assert is_own_resource(_context(), _resource(owner_user_id=USER_B)) is False
    assert is_own_resource(TenantContext(TENANT_A, None), _resource()) is False
    assert is_own_resource(None, _resource()) is False
    assert is_own_resource(_context(), None) is False
