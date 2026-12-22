from __future__ import annotations

from uuid import uuid4

import pytest

from app.core.config import Settings
from app.iam.tenant import TenantContext
from app.model_gateway import (
    LocalConcurrencyGate,
    ModelCallRequest,
    ModelGateway,
    PaidModelDisabledError,
    RateCard,
    TokenUsage,
    UsageValidationError,
    calculate_cost_minor,
    worst_case_reservation_minor,
)


def _rate(**overrides):
    values = dict(
        id="r1", provider="fixture-primary", model="cm-primary-v1", currency="CNY",
        input_per_million_minor=2000, cached_read_per_million_minor=500,
        output_per_million_minor=6000, simulated=True,
    )
    values.update(overrides)
    return RateCard(**values)


def test_a09_cached_read_breakdown_and_charge_once_formula():
    usage = TokenUsage(input_tokens=12000, cached_read_tokens=9000, output_tokens=0)
    assert usage.normal_input_tokens == 3000
    assert usage.cached_read_tokens == 9000
    assert usage.input_tokens == 12000
    assert usage.cached_read_ratio == 0.75
    # 3000 normal * 2000/M + 9000 cached * 500/M = 10.5M numerator -> 11 minor.
    assert calculate_cost_minor(_rate(), usage) == 11
    worst = worst_case_reservation_minor(_rate(), input_token_limit=16000, output_token_limit=4096)
    assert worst == 57
    assert calculate_cost_minor(_rate(), usage) <= worst


def test_usage_validation_rejects_bad_counts():
    with pytest.raises(UsageValidationError):
        TokenUsage(input_tokens=10, cached_read_tokens=11)
    with pytest.raises(UsageValidationError):
        TokenUsage(input_tokens=-1)
    with pytest.raises(UsageValidationError):
        TokenUsage(input_tokens=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        worst_case_reservation_minor(_rate(), input_token_limit=0, output_token_limit=1)


def test_local_gate_enforces_global_tenant_user_and_releases_by_token():
    gate = LocalConcurrencyGate(global_limit=3, tenant_limit=2, user_limit=1)
    t1 = uuid4(); t2 = uuid4(); u1 = uuid4(); u2 = uuid4()
    c1 = TenantContext(tenant_id=t1, user_id=u1)
    c2 = TenantContext(tenant_id=t1, user_id=u2)
    c3 = TenantContext(tenant_id=t2, user_id=u1)
    tok1 = gate.try_acquire(c1)
    assert tok1 is not None and gate.try_acquire(c1) is None
    tok2 = gate.try_acquire(c2)
    assert tok2 is not None and gate.try_acquire(c2) is None
    # Tenant t1 reached two slots; another user there is denied before global.
    assert gate.try_acquire(TenantContext(tenant_id=t1, user_id=uuid4())) is None
    tok3 = gate.try_acquire(c3)
    assert tok3 is not None
    assert gate.occupied(c1) == 1
    gate.release(tok1); gate.release(tok1)
    assert gate.occupied(c1) == 0 and gate.try_acquire(c1) is not None


def test_paid_provider_refused_before_any_ledger_reservation():
    import asyncio

    class PaidFake:
        provider_name = "real-vendor"; model = "real-model"; simulated = False
        async def invoke(self, request, attempt_id):
            raise AssertionError("must not be called")
        async def confirm_stopped(self, attempt_id):
            return True

    gateway = ModelGateway(object(), model_mode="fixture", allow_paid_llm=False)
    with pytest.raises(PaidModelDisabledError):
        asyncio.run(gateway.invoke(
            TenantContext(tenant_id=uuid4(), user_id=uuid4()),
            ModelCallRequest(run_id=uuid4(), input_token_limit=100, output_token_limit=10),
            primary=PaidFake(),
        ))


def test_model_config_limits_and_modes_validated():
    with pytest.raises(ValueError):
        Settings(model_mode="unknown")
    with pytest.raises(ValueError):
        Settings(llm_global_limit=2, llm_tenant_limit=3, llm_user_limit=1)
    s = Settings()
    assert s.model_mode == "fixture" and s.allow_paid_llm is False
