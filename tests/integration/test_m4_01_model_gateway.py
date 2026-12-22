from __future__ import annotations

import asyncio
import json
import secrets
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_m2_02_outbox_kafka import (
    _run, _drop_database, _prepare_outbox_database, _ctx,
)
from tests.integration.test_m2_04_product_static_cache import _admin_query
from app.core.config import Settings
from app.model_gateway import (
    BudgetExceededError,
    LocalConcurrencyGate,
    ModelCallRequest,
    ModelGateway,
    ModelLedger,
    ProviderError,
    ProviderResponse,
    ProviderStopUnconfirmedError,
    SettlementConflictError,
    TokenUsage,
)


def _ctx_user(data, key):
    # tenant_a users: operator_a and buyer_a; both active members.
    return _ctx(data, "tenant_a", key)


@pytest.fixture
def model_env(isolated_test_env: dict[str, str]):
    db_name = f"cmh_m401_{secrets.token_hex(4)}"
    data = _run(_prepare_outbox_database(isolated_test_env, db_name))
    data["env"] = isolated_test_env
    data["db_name"] = db_name
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


class FakeProvider:
    def __init__(
        self,
        *,
        provider_name="fixture-primary",
        model="cm-primary-v1",
        simulated=True,
        behavior="success",
        usage=None,
        receipt="rcpt-1",
        confirm_stop=True,
    ):
        self.provider_name = provider_name
        self.model = model
        self.simulated = simulated
        self.behavior = behavior
        self.usage = usage
        self.receipt = receipt
        self.confirm_stop = confirm_stop
        self.calls = 0
        self.attempt_ids = []
        self.active = set()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def invoke(self, request, attempt_id):
        self.calls += 1
        self.attempt_ids.append(attempt_id)
        self.active.add(attempt_id)
        try:
            if self.behavior == "reject429":
                raise ProviderError("rate limited", status_code=429, dispatched=False)
            if self.behavior == "timeout":
                await asyncio.sleep(10)
            if self.behavior == "wait":
                self.started.set()
                await self.release.wait()
            if self.behavior == "no_usage":
                return ProviderResponse("ok", None, self.receipt)
            return ProviderResponse("fixture text", self.usage, self.receipt)
        finally:
            self.active.discard(attempt_id)

    async def confirm_stopped(self, attempt_id):
        if not self.confirm_stop:
            return False
        return attempt_id not in self.active


async def _open_ledger(data):
    settings = Settings(
        pg_host="127.0.0.1", pg_port=15432, postgres_db=data["db_name"],
        pg_app_password=data["env"]["PG_APP_PASSWORD"],
        model_mode="fixture", allow_paid_llm=False,
        llm_global_limit=4, llm_tenant_limit=2, llm_user_limit=1,
    )
    engine = create_async_engine(settings.sqlalchemy_url(), pool_size=3, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, ModelLedger(factory)


def test_a09_usage_settlement_duplicate_zero_and_conflict(model_env):
    data = model_env
    async def scenario():
        engine, ledger = await _open_ledger(data)
        ctx = _ctx_user(data, "operator_a")
        run_id = uuid4()
        try:
            budget = await ledger.open_run_budget(ctx, run_id=run_id, limit_minor=100)
            assert budget["available_minor"] == 100
            usage = TokenUsage(input_tokens=12000, cached_read_tokens=9000, output_tokens=0)
            provider = FakeProvider(usage=usage, receipt="p-req-a09")
            gateway = ModelGateway(ledger, model_mode="fixture", allow_paid_llm=False)
            result = await gateway.invoke(
                ctx,
                ModelCallRequest(
                    run_id=run_id, input_token_limit=16000, output_token_limit=4096,
                    total_timeout_sec=2.0, primary_timeout_sec=1.0,
                ),
                primary=provider, max_attempts=1,
            )
            assert result.text == "fixture text"
            assert result.total_settled_minor == 11
            assert result.selected.state == "SETTLED"
            assert result.selected.settled_minor == 11
            stored_usage = result.selected.usage
            assert stored_usage == {
                "input_tokens": 12000, "normal_input_tokens": 3000,
                "cached_read_tokens": 9000, "output_tokens": 0,
            }
            after = await ledger.budget_summary(ctx, run_id=run_id)
            assert after["settled_minor"] == 11 and after["reserved_minor"] == 0
            assert after["available_minor"] == 89
            # Duplicate usage receipt: no extra charge.
            dup = await ledger.settle_usage(
                ctx, result.selected.attempt_id, usage, provider_receipt_id="p-req-a09"
            )
            assert dup.duplicate is True and dup.delta_settled_minor == 0
            assert (await ledger.budget_summary(ctx, run_id=run_id))["settled_minor"] == 11
            # Conflicting different usage after settlement -> manual reconciliation.
            with pytest.raises(SettlementConflictError):
                await ledger.settle_usage(ctx, result.selected.attempt_id, TokenUsage(100, 0, 50))
            summary = await ledger.budget_summary(ctx, run_id=run_id)
            assert summary["settled_minor"] == 11 and summary["reserved_minor"] == 0
            conflicts = await _admin_query(
                data["env"], data["db_name"],
                "SELECT kind, count(*) FROM model.reconciliation_conflicts GROUP BY kind",
            )
            assert dict(conflicts).get("usage_conflict") == 1
            receipts = await _admin_query(
                data["env"], data["db_name"],
                "SELECT count(*), sum(amount_minor) FROM model.settlement_receipts",
            )
            assert receipts == [(1, 11)]
        finally:
            await engine.dispose()
    _run(scenario())


def test_a22_timeout_unknown_backup_and_late_usage_settled_once(model_env):
    data = model_env
    async def scenario():
        engine, ledger = await _open_ledger(data)
        ctx = _ctx_user(data, "operator_a")
        run_id = uuid4()
        try:
            await ledger.open_run_budget(ctx, run_id=run_id, limit_minor=120)
            primary = FakeProvider(behavior="timeout", confirm_stop=True, receipt="late-primary")
            backup_usage = TokenUsage(input_tokens=1000, cached_read_tokens=0, output_tokens=100)
            backup = FakeProvider(
                provider_name="fixture-backup", model="cm-backup-v1",
                behavior="success", usage=backup_usage, receipt="backup-ok",
            )
            gateway = ModelGateway(ledger, model_mode="fixture", allow_paid_llm=False)
            result = await gateway.invoke(
                ctx,
                ModelCallRequest(
                    run_id=run_id, input_token_limit=16000, output_token_limit=4096,
                    total_timeout_sec=2.0, primary_timeout_sec=0.05, backup_timeout_sec=1.0,
                ),
                primary=primary, backup=backup, max_attempts=2,
            )
            assert [a.state for a in result.attempts] == ["UNKNOWN", "SETTLED"]
            assert result.selected.provider_name == "fixture-backup"
            assert result.selected.settled_minor == 2  # ceil((1000*1500 + 100*5000)/1e6)
            assert primary.calls == 1 and backup.calls == 1
            primary_attempt = result.attempts[0].attempt_id
            assert result.attempts[0].reserved_minor == 57
            assert result.attempts[0].confirmed_stopped is True
            summary = await ledger.budget_summary(ctx, run_id=run_id)
            assert summary["settled_minor"] == 2 and summary["reserved_minor"] == 57
            assert summary["available_minor"] == 61
            # Upstream late usage arrives twice: settle unknown once, second zero.
            late_usage = TokenUsage(input_tokens=500, cached_read_tokens=0, output_tokens=100)
            first = await ledger.settle_usage(ctx, primary_attempt, late_usage, provider_receipt_id="late-1")
            second = await ledger.settle_usage(ctx, primary_attempt, late_usage, provider_receipt_id="late-1")
            assert first.duplicate is False and first.delta_settled_minor == 2
            assert first.state == "SETTLED"
            assert second.duplicate is True and second.delta_settled_minor == 0
            final = await ledger.budget_summary(ctx, run_id=run_id)
            assert final["settled_minor"] == 4 and final["reserved_minor"] == 0
            assert final["available_minor"] == 116
            attempts = await _admin_query(
                data["env"], data["db_name"],
                "SELECT attempt_id, state, provider, settled_minor FROM model.reservations ORDER BY provider",
            )
            assert len(attempts) == 2
            assert {r[0] for r in attempts} == {a.attempt_id for a in result.attempts}
            assert [r[1] for r in attempts] == ["SETTLED", "SETTLED"]
        finally:
            await engine.dispose()
    _run(scenario())


def test_f01_primary_429_releases_reservation_and_backup_succeeds(model_env):
    data = model_env
    async def scenario():
        engine, ledger = await _open_ledger(data)
        ctx = _ctx_user(data, "operator_a")
        run_id = uuid4()
        try:
            await ledger.open_run_budget(ctx, run_id=run_id, limit_minor=120)
            primary = FakeProvider(behavior="reject429")
            backup_usage = TokenUsage(input_tokens=1000, output_tokens=10)
            backup = FakeProvider(
                provider_name="fixture-backup", model="cm-backup-v1",
                behavior="success", usage=backup_usage, receipt="backup-1",
            )
            gateway = ModelGateway(ledger, model_mode="fixture", allow_paid_llm=False)
            result = await gateway.invoke(
                ctx,
                ModelCallRequest(run_id=run_id, input_token_limit=1000, output_token_limit=100,
                                 total_timeout_sec=2.0, primary_timeout_sec=1.0),
                primary=primary, backup=backup, max_attempts=2,
            )
            assert [a.state for a in result.attempts] == ["RELEASED", "SETTLED"]
            assert result.attempts[0].settled_minor == 0
            assert result.attempts[1].provider_name == "fixture-backup"
            summary = await ledger.budget_summary(ctx, run_id=run_id)
            assert summary["reserved_minor"] == 0
            assert summary["settled_minor"] == result.selected.settled_minor
            assert primary.calls == 1 and backup.calls == 1
            # "Recovery": primary succeeds on a fresh call; no persistent open breaker.
            primary.behavior = "success"
            primary.usage = TokenUsage(input_tokens=100, output_tokens=0)
            repaired = await gateway.invoke(
                ctx,
                ModelCallRequest(run_id=run_id, input_token_limit=100, output_token_limit=10,
                                 total_timeout_sec=2.0),
                primary=primary, max_attempts=1,
            )
            assert repaired.selected.provider_name == "fixture-primary"
            assert repaired.selected.state == "SETTLED"
        finally:
            await engine.dispose()
    _run(scenario())


def test_a22_unconfirmed_stop_keeps_slot_and_blocks_backup(model_env):
    data = model_env
    async def scenario():
        engine, ledger = await _open_ledger(data)
        ctx = _ctx_user(data, "operator_a")
        run_id = uuid4()
        try:
            await ledger.open_run_budget(ctx, run_id=run_id, limit_minor=100)
            primary = FakeProvider(behavior="timeout", confirm_stop=False)
            backup = FakeProvider(provider_name="fixture-backup", model="cm-backup-v1",
                                  usage=TokenUsage(100, 0, 10))
            gate = LocalConcurrencyGate()
            gateway = ModelGateway(ledger, gate=gate, model_mode="fixture", allow_paid_llm=False)
            with pytest.raises(ProviderStopUnconfirmedError):
                await gateway.invoke(
                    ctx,
                    ModelCallRequest(run_id=run_id, input_token_limit=1000, output_token_limit=100,
                                     total_timeout_sec=2.0, primary_timeout_sec=0.05),
                    primary=primary, backup=backup, max_attempts=2,
                )
            assert backup.calls == 0
            assert gate.occupied(ctx) == 1
            summary = await ledger.budget_summary(ctx, run_id=run_id)
            assert summary["reserved_minor"] == 3 and summary["settled_minor"] == 0
        finally:
            await engine.dispose()
    _run(scenario())


def test_a22_insufficient_budget_after_unknown_blocks_backup(model_env):
    data = model_env
    async def scenario():
        engine, ledger = await _open_ledger(data)
        ctx = _ctx_user(data, "operator_a")
        run_id = uuid4()
        try:
            # Primary worst 25, backup worst 45; limit 50 leaves only 25 after unknown.
            await ledger.open_run_budget(ctx, run_id=run_id, limit_minor=80)
            primary = FakeProvider(behavior="timeout", confirm_stop=True)
            backup = FakeProvider(provider_name="fixture-backup", model="cm-backup-v1",
                                  usage=TokenUsage(1000, 0, 100))
            gateway = ModelGateway(ledger, model_mode="fixture", allow_paid_llm=False)
            with pytest.raises(BudgetExceededError):
                await gateway.invoke(
                    ctx,
                    ModelCallRequest(run_id=run_id, input_token_limit=16000, output_token_limit=4096,
                                     total_timeout_sec=2.0, primary_timeout_sec=0.05),
                    primary=primary, backup=backup, max_attempts=2,
                )
            assert primary.calls == 1 and backup.calls == 0
            summary = await ledger.budget_summary(ctx, run_id=run_id)
            assert summary["reserved_minor"] == 57 and summary["settled_minor"] == 0
            assert summary["available_minor"] == 23
            rows = await _admin_query(
                data["env"], data["db_name"],
                "SELECT provider, state FROM model.reservations",
            )
            assert rows == [("fixture-primary", "UNKNOWN")]
        finally:
            await engine.dispose()
    _run(scenario())


def test_f25_concurrent_reservations_exhaust_balance_and_receipt_replay_no_double_charge(model_env):
    data = model_env
    async def scenario():
        engine, ledger = await _open_ledger(data)
        ctx = _ctx_user(data, "operator_a")
        run_id = uuid4()
        try:
            # Worst per primary attempt is 57; only one of two concurrent API
            # processes can reserve from this 60-minor balance.
            await ledger.open_run_budget(ctx, run_id=run_id, limit_minor=60)
            first = FakeProvider(behavior="wait", usage=TokenUsage(1000, 0, 100), receipt="once")
            second = FakeProvider(behavior="wait", usage=TokenUsage(1000, 0, 100), receipt="once")
            # Separate gateways simulate two API processes; local gate would hide
            # the cross-process reservation race.
            gw1 = ModelGateway(ledger, gate=LocalConcurrencyGate(), model_mode="fixture")
            gw2 = ModelGateway(ledger, gate=LocalConcurrencyGate(), model_mode="fixture")
            request = ModelCallRequest(
                run_id=run_id, input_token_limit=16000, output_token_limit=4096,
                total_timeout_sec=2.0, primary_timeout_sec=1.0,
            )
            task1 = asyncio.create_task(gw1.invoke(ctx, request, primary=first, max_attempts=1))
            await asyncio.wait_for(first.started.wait(), timeout=2)
            with pytest.raises(BudgetExceededError):
                await gw2.invoke(ctx, request, primary=second, max_attempts=1)
            assert second.calls == 0
            first.release.set()
            result = await asyncio.wait_for(task1, timeout=2)
            assert result.selected.state == "SETTLED"
            # Replayed provider receipt reports same usage again: no new charge.
            replay = await ledger.settle_usage(
                ctx, result.selected.attempt_id, TokenUsage(1000, 0, 100), provider_receipt_id="once"
            )
            assert replay.duplicate is True and replay.delta_settled_minor == 0
            summary = await ledger.budget_summary(ctx, run_id=run_id)
            assert summary["reserved_minor"] == 0
            assert summary["settled_minor"] == result.selected.settled_minor
            assert summary["settled_minor"] == 3  # ceil((1000*2000 + 100*6000)/1e6)
            rows = await _admin_query(
                data["env"], data["db_name"],
                "SELECT count(*), sum(settled_minor) FROM model.reservations",
            )
            assert rows == [(1, 3)]
        finally:
            await engine.dispose()
    _run(scenario())
