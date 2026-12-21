from __future__ import annotations

from uuid import UUID

import pytest

from app.iam.tenant import (
    TenantContext,
    TenantContextError,
    apply_tenant_context,
    build_tenant_context,
    clear_tenant_context,
    get_current_tenant_id,
)

TENANT_ID = "11111111-1111-4111-8111-111111111111"
USER_ID = "22222222-2222-4222-8222-222222222222"


@pytest.mark.parametrize("missing", [None, "", "   "])
def test_build_tenant_context_rejects_missing_tenant(missing):
    with pytest.raises(TenantContextError) as exc_info:
        build_tenant_context(missing, request_id="req-missing")

    assert exc_info.value.code == "TENANT_CONTEXT_MISSING"
    assert exc_info.value.request_id == "req-missing"


@pytest.mark.parametrize("bad_tenant", ["not-a-uuid", "1234", 123])
def test_build_tenant_context_rejects_invalid_tenant(bad_tenant):
    with pytest.raises(TenantContextError) as exc_info:
        build_tenant_context(bad_tenant)

    assert exc_info.value.code == "TENANT_CONTEXT_INVALID"


def test_build_tenant_context_rejects_invalid_user():
    with pytest.raises(TenantContextError) as exc_info:
        build_tenant_context(TENANT_ID, user_id="bad-user")

    assert exc_info.value.code == "TENANT_CONTEXT_INVALID"


def test_build_tenant_context_normalizes_uuids():
    context = build_tenant_context(
        f" {TENANT_ID} ", user_id=USER_ID, request_id="req-ok"
    )

    assert context == TenantContext(
        tenant_id=UUID(TENANT_ID),
        user_id=UUID(USER_ID),
        request_id="req-ok",
    )


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _CapturingConnection:
    def __init__(self, scalar=None):
        self.calls: list[tuple[str, dict | None]] = []
        self._scalar = scalar

    async def execute(self, statement, params=None):
        self.calls.append((str(statement), params))
        return _FakeResult(self._scalar)


def test_apply_and_clear_context_use_transaction_local_set_config():
    import asyncio

    connection = _CapturingConnection()
    context = build_tenant_context(TENANT_ID, user_id=USER_ID)

    asyncio.run(apply_tenant_context(connection, context))  # type: ignore[arg-type]
    asyncio.run(clear_tenant_context(connection))  # type: ignore[arg-type]

    apply_sql, apply_params = connection.calls[0]
    assert "set_config('app.tenant_id', :tenant_id, true)" in apply_sql
    assert "set_config('app.user_id', :user_id, true)" in apply_sql
    assert apply_params == {"tenant_id": TENANT_ID, "user_id": USER_ID}
    clear_sql, _ = connection.calls[1]
    assert "set_config('app.tenant_id', '', true)" in clear_sql


def test_get_current_tenant_id_rejects_missing_or_invalid_setting():
    import asyncio

    with pytest.raises(TenantContextError) as missing:
        asyncio.run(get_current_tenant_id(_CapturingConnection(None)))  # type: ignore[arg-type]
    assert missing.value.code == "TENANT_CONTEXT_MISSING"

    with pytest.raises(TenantContextError) as invalid:
        asyncio.run(get_current_tenant_id(_CapturingConnection("not-uuid")))  # type: ignore[arg-type]
    assert invalid.value.code == "TENANT_CONTEXT_INVALID"

    assert asyncio.run(
        get_current_tenant_id(_CapturingConnection(TENANT_ID))  # type: ignore[arg-type]
    ) == UUID(TENANT_ID)
