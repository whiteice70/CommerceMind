"""Transactional model budget reservations and settlement ledger.

All balance changes happen in PostgreSQL transactions scoped by tenant RLS.
Worst-case cost is reserved atomically per attempt before a provider call;
settlement applies actual usage once per attempt, keeping unknown attempts
reserved until late usage or an explicit reconciliation resolves them.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.iam.tenant import TenantContext, apply_tenant_context
from app.model_gateway.rates import (
    RateCard,
    TokenUsage,
    UsageValidationError,
    calculate_cost_minor,
    worst_case_reservation_minor,
)

MAX_INPUT_TOKEN_LIMIT = 1_000_000
MAX_OUTPUT_TOKEN_LIMIT = 100_000


class LedgerError(Exception):
    code = "MODEL_LEDGER_ERROR"
    http_status = 400


class BudgetNotFoundError(LedgerError):
    code = "MODEL_BUDGET_NOT_FOUND"
    http_status = 404


class BudgetExceededError(LedgerError):
    code = "MODEL_BUDGET_EXCEEDED"
    http_status = 402

    def __init__(self, message: str, *, required_minor: int, available_minor: int) -> None:
        super().__init__(message)
        self.required_minor = required_minor
        self.available_minor = available_minor


class RateUnavailableError(LedgerError):
    code = "MODEL_RATE_UNAVAILABLE"
    http_status = 503


class AttemptNotFoundError(LedgerError):
    code = "MODEL_ATTEMPT_NOT_FOUND"
    http_status = 404


class SettlementConflictError(LedgerError):
    code = "MODEL_SETTLEMENT_CONFLICT"
    http_status = 409


class BudgetConflictError(LedgerError):
    code = "MODEL_BUDGET_CONFLICT"
    http_status = 409


@dataclass(frozen=True)
class Reservation:
    attempt_id: UUID
    tenant_id: UUID
    run_id: UUID
    user_id: UUID
    provider: str
    model: str
    currency: str
    input_token_limit: int
    output_token_limit: int
    reserved_minor: int
    settled_minor: int
    state: str
    simulated: bool
    provider_request_id: str | None
    usage: dict[str, Any] | None


@dataclass(frozen=True)
class SettlementResult:
    attempt_id: UUID
    state: str
    duplicate: bool
    delta_settled_minor: int
    reservation: Reservation


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ModelLedger:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = session_factory

    @staticmethod
    def _actor(context: TenantContext) -> tuple[UUID, UUID]:
        if not isinstance(context, TenantContext) or not isinstance(context.tenant_id, UUID):
            raise LedgerError("tenant context is required")
        if not isinstance(context.user_id, UUID):
            raise LedgerError("user context is required")
        return context.tenant_id, context.user_id

    @staticmethod
    async def _authorize(session: AsyncSession, context: TenantContext) -> None:
        tenant_id, user_id = ModelLedger._actor(context)
        row = (
            await session.execute(
                text(
                    "SELECT 1 FROM iam.memberships m "
                    "JOIN iam.tenants t ON t.id = m.tenant_id AND t.status = 'active' "
                    "JOIN iam.users u ON u.id = m.user_id AND u.status = 'active' "
                    "WHERE m.tenant_id = :tenant_id AND m.user_id = :user_id"
                ),
                {"tenant_id": tenant_id, "user_id": user_id},
            )
        ).first()
        if row is None:
            raise LedgerError("active membership is required")

    @staticmethod
    def _reservation_from_row(row: Mapping[str, Any]) -> Reservation:
        usage = row["usage"]
        if isinstance(usage, str):
            usage = json.loads(usage)
        return Reservation(
            attempt_id=row["attempt_id"],
            tenant_id=row["tenant_id"],
            run_id=row["run_id"],
            user_id=row["user_id"],
            provider=row["provider"],
            model=row["model"],
            currency=row["currency"],
            input_token_limit=int(row["input_token_limit"]),
            output_token_limit=int(row["output_token_limit"]),
            reserved_minor=int(row["reserved_minor"]),
            settled_minor=int(row["settled_minor"]),
            state=row["state"],
            simulated=bool(row["simulated"]),
            provider_request_id=row["provider_request_id"],
            usage=usage,
        )

    async def open_run_budget(
        self,
        context: TenantContext,
        *,
        run_id: UUID,
        limit_minor: int,
        currency: str = "CNY",
    ) -> dict[str, Any]:
        tenant_id, user_id = self._actor(context)
        if isinstance(limit_minor, bool) or not isinstance(limit_minor, int) or limit_minor < 0:
            raise BudgetConflictError("limit_minor must be a non-negative integer")
        async with self._factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                await self._authorize(session, context)
                await session.execute(
                    text(
                        "INSERT INTO model.run_budgets "
                        "(tenant_id, run_id, user_id, currency, limit_minor) "
                        "VALUES (:tenant_id, :run_id, :user_id, :currency, :limit) "
                        "ON CONFLICT (tenant_id, run_id) DO NOTHING"
                    ),
                    {"tenant_id": tenant_id, "run_id": run_id, "user_id": user_id,
                     "currency": currency, "limit": limit_minor},
                )
                row = (
                    await session.execute(
                        text(
                            "SELECT user_id, currency, limit_minor, settled_minor, "
                            "reserved_minor, version FROM model.run_budgets "
                            "WHERE tenant_id = :tenant_id AND run_id = :run_id FOR UPDATE"
                        ),
                        {"tenant_id": tenant_id, "run_id": run_id},
                    )
                ).mappings().one()
        if (
            row["user_id"] != user_id
            or row["currency"] != currency
            or int(row["limit_minor"]) != limit_minor
        ):
            raise BudgetConflictError("run budget already exists with different owner/limit")
        return {
            "run_id": str(run_id),
            "currency": currency,
            "limit_minor": int(row["limit_minor"]),
            "settled_minor": int(row["settled_minor"]),
            "reserved_minor": int(row["reserved_minor"]),
            "available_minor": int(row["limit_minor"])
            - int(row["settled_minor"])
            - int(row["reserved_minor"]),
        }

    async def budget_summary(self, context: TenantContext, *, run_id: UUID) -> dict[str, Any]:
        tenant_id, _ = self._actor(context)
        async with self._factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                await self._authorize(session, context)
                row = (
                    await session.execute(
                        text(
                            "SELECT currency, limit_minor, settled_minor, reserved_minor, version "
                            "FROM model.run_budgets WHERE tenant_id = :tenant_id AND run_id = :run_id"
                        ),
                        {"tenant_id": tenant_id, "run_id": run_id},
                    )
                ).mappings().first()
        if row is None:
            raise BudgetNotFoundError("run budget not found")
        return {
            "run_id": str(run_id),
            "currency": row["currency"],
            "limit_minor": int(row["limit_minor"]),
            "settled_minor": int(row["settled_minor"]),
            "reserved_minor": int(row["reserved_minor"]),
            "available_minor": int(row["limit_minor"])
            - int(row["settled_minor"])
            - int(row["reserved_minor"]),
            "version": int(row["version"]),
        }

    async def _rate(
        self,
        session: AsyncSession,
        *,
        provider: str,
        model: str,
        currency: str,
        at: datetime,
    ) -> RateCard:
        row = (
            await session.execute(
                text(
                    "SELECT id, provider, model, currency, input_per_million_minor, "
                    "cached_read_per_million_minor, output_per_million_minor, simulated "
                    "FROM model.rate_cards WHERE provider = :provider AND model = :model "
                    "AND currency = :currency AND effective_from <= :at "
                    "AND (effective_until IS NULL OR effective_until > :at) "
                    "ORDER BY effective_from DESC LIMIT 1"
                ),
                {"provider": provider, "model": model, "currency": currency, "at": at},
            )
        ).mappings().first()
        if row is None:
            raise RateUnavailableError("no active rate card for provider/model")
        return RateCard(
            id=str(row["id"]), provider=row["provider"], model=row["model"],
            currency=row["currency"],
            input_per_million_minor=int(row["input_per_million_minor"]),
            cached_read_per_million_minor=int(row["cached_read_per_million_minor"]),
            output_per_million_minor=int(row["output_per_million_minor"]),
            simulated=bool(row["simulated"]),
        )

    async def reserve(
        self,
        context: TenantContext,
        *,
        run_id: UUID,
        provider: str,
        model: str,
        input_token_limit: int,
        output_token_limit: int,
        simulated: bool,
        currency: str = "CNY",
        lease_version: int = 1,
        attempt_id: UUID | None = None,
        now: datetime | None = None,
    ) -> Reservation:
        tenant_id, user_id = self._actor(context)
        for value, upper in (
            (input_token_limit, MAX_INPUT_TOKEN_LIMIT),
            (output_token_limit, MAX_OUTPUT_TOKEN_LIMIT),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper:
                raise LedgerError("token limits are out of range")
        attempt = attempt_id or uuid4()
        when = now or _now()
        async with self._factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                await self._authorize(session, context)
                rate = await self._rate(session, provider=provider, model=model, currency=currency, at=when)
                if rate.simulated != simulated:
                    raise RateUnavailableError("rate card simulation mode does not match provider")
                worst = worst_case_reservation_minor(
                    rate, input_token_limit=input_token_limit,
                    output_token_limit=output_token_limit,
                )
                if worst <= 0:
                    raise RateUnavailableError("rate card produces a non-positive reservation")
                budget = (
                    await session.execute(
                        text(
                            "SELECT limit_minor, settled_minor, reserved_minor "
                            "FROM model.run_budgets WHERE tenant_id = :tenant_id "
                            "AND user_id = :user_id AND run_id = :run_id FOR UPDATE"
                        ),
                        {"tenant_id": tenant_id, "user_id": user_id, "run_id": run_id},
                    )
                ).mappings().first()
                if budget is None:
                    raise BudgetNotFoundError("run budget not found")
                available = int(budget["limit_minor"]) - int(budget["settled_minor"]) - int(budget["reserved_minor"])
                if worst > available:
                    raise BudgetExceededError(
                        "model budget cannot cover worst-case attempt cost",
                        required_minor=worst, available_minor=available,
                    )
                await session.execute(
                    text(
                        "INSERT INTO model.reservations "
                        "(attempt_id, tenant_id, run_id, user_id, provider, model, currency, "
                        "rate_card_id, input_rate_per_million, cached_rate_per_million, "
                        "output_rate_per_million, input_token_limit, output_token_limit, "
                        "reserved_minor, simulated, lease_version) "
                        "VALUES (:attempt_id, :tenant_id, :run_id, :user_id, :provider, :model, "
                        ":currency, CAST(:rate_id AS uuid), :ir, :cr, :orr, :in_limit, :out_limit, "
                        ":reserved, :simulated, :lease)"
                    ),
                    {
                        "attempt_id": attempt, "tenant_id": tenant_id, "run_id": run_id,
                        "user_id": user_id, "provider": provider, "model": model,
                        "currency": currency, "rate_id": rate.id,
                        "ir": rate.input_per_million_minor,
                        "cr": rate.cached_read_per_million_minor,
                        "orr": rate.output_per_million_minor,
                        "in_limit": input_token_limit, "out_limit": output_token_limit,
                        "reserved": worst, "simulated": simulated, "lease": lease_version,
                    },
                )
                await session.execute(
                    text(
                        "UPDATE model.run_budgets SET reserved_minor = reserved_minor + :worst, "
                        "version = version + 1, updated_at = now() "
                        "WHERE tenant_id = :tenant_id AND run_id = :run_id"
                    ),
                    {"worst": worst, "tenant_id": tenant_id, "run_id": run_id},
                )
                row = (
                    await session.execute(
                        text("SELECT * FROM model.reservations WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id"),
                        {"tenant_id": tenant_id, "attempt_id": attempt},
                    )
                ).mappings().one()
        return self._reservation_from_row(row)

    async def get_attempt(self, context: TenantContext, attempt_id: UUID) -> Reservation:
        tenant_id, _ = self._actor(context)
        async with self._factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                await self._authorize(session, context)
                row = (
                    await session.execute(
                        text("SELECT * FROM model.reservations WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id"),
                        {"tenant_id": tenant_id, "attempt_id": attempt_id},
                    )
                ).mappings().first()
        if row is None:
            raise AttemptNotFoundError("attempt not found")
        return self._reservation_from_row(row)

    async def mark_unknown(self, context: TenantContext, attempt_id: UUID, reason: str) -> Reservation:
        tenant_id, _ = self._actor(context)
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 128:
            raise LedgerError("unknown reason is invalid")
        async with self._factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                await self._authorize(session, context)
                row = (
                    await session.execute(
                        text("SELECT * FROM model.reservations WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id FOR UPDATE"),
                        {"tenant_id": tenant_id, "attempt_id": attempt_id},
                    )
                ).mappings().first()
                if row is None:
                    raise AttemptNotFoundError("attempt not found")
                if row["state"] == "RESERVED":
                    await session.execute(
                        text(
                            "UPDATE model.reservations SET state = 'UNKNOWN', unknown_reason = :reason, "
                            "last_error = :reason, updated_at = now(), lease_version = lease_version + 1 "
                            "WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id"
                        ),
                        {"reason": reason.strip()[:128], "tenant_id": tenant_id, "attempt_id": attempt_id},
                    )
                elif row["state"] not in {"UNKNOWN"}:
                    raise SettlementConflictError(f"cannot mark {row['state']} attempt unknown")
                updated = (
                    await session.execute(
                        text("SELECT * FROM model.reservations WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id"),
                        {"tenant_id": tenant_id, "attempt_id": attempt_id},
                    )
                ).mappings().one()
        return self._reservation_from_row(updated)

    async def release(
        self, context: TenantContext, attempt_id: UUID, *, evidence: str
    ) -> SettlementResult:
        tenant_id, _ = self._actor(context)
        if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 200:
            raise LedgerError("release evidence is required")
        async with self._factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                await self._authorize(session, context)
                res = (
                    await session.execute(
                        text("SELECT * FROM model.reservations WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id FOR UPDATE"),
                        {"tenant_id": tenant_id, "attempt_id": attempt_id},
                    )
                ).mappings().first()
                if res is None:
                    raise AttemptNotFoundError("attempt not found")
                if res["state"] == "RELEASED":
                    return SettlementResult(attempt_id, "RELEASED", True, 0, self._reservation_from_row(res))
                if res["state"] != "RESERVED":
                    raise SettlementConflictError(f"cannot release {res['state']} attempt")
                budget = (
                    await session.execute(
                        text(
                            "SELECT reserved_minor FROM model.run_budgets "
                            "WHERE tenant_id = :tenant_id AND run_id = :run_id FOR UPDATE"
                        ),
                        {"tenant_id": tenant_id, "run_id": res["run_id"]},
                    )
                ).mappings().one()
                if int(budget["reserved_minor"]) < int(res["reserved_minor"]):
                    raise SettlementConflictError("budget reserved balance is inconsistent")
                await session.execute(
                    text(
                        "UPDATE model.run_budgets SET reserved_minor = reserved_minor - :amount, "
                        "version = version + 1, updated_at = now() "
                        "WHERE tenant_id = :tenant_id AND run_id = :run_id"
                    ),
                    {"amount": int(res["reserved_minor"]), "tenant_id": tenant_id, "run_id": res["run_id"]},
                )
                await session.execute(
                    text(
                        "UPDATE model.reservations SET state = 'RELEASED', released_at = now(), "
                        "release_evidence = :evidence, updated_at = now(), lease_version = lease_version + 1 "
                        "WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id"
                    ),
                    {"evidence": evidence.strip()[:200], "tenant_id": tenant_id, "attempt_id": attempt_id},
                )
                updated = (
                    await session.execute(
                        text("SELECT * FROM model.reservations WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id"),
                        {"tenant_id": tenant_id, "attempt_id": attempt_id},
                    )
                ).mappings().one()
        return SettlementResult(attempt_id, "RELEASED", False, 0, self._reservation_from_row(updated))

    async def settle_usage(
        self,
        context: TenantContext,
        attempt_id: UUID,
        usage: TokenUsage,
        *,
        provider_receipt_id: str | None = None,
    ) -> SettlementResult:
        tenant_id, _ = self._actor(context)
        pending_error: LedgerError | UsageValidationError | None = None
        result: SettlementResult | None = None
        async with self._factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                await self._authorize(session, context)
                res = (
                    await session.execute(
                        text("SELECT * FROM model.reservations WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id FOR UPDATE"),
                        {"tenant_id": tenant_id, "attempt_id": attempt_id},
                    )
                ).mappings().first()
                if res is None:
                    raise AttemptNotFoundError("attempt not found")
                budget = (
                    await session.execute(
                        text(
                            "SELECT * FROM model.run_budgets WHERE tenant_id = :tenant_id AND run_id = :run_id FOR UPDATE"
                        ),
                        {"tenant_id": tenant_id, "run_id": res["run_id"]},
                    )
                ).mappings().one()
                usage_record = usage.to_record()

                async def conflict(kind: str) -> None:
                    await session.execute(
                        text(
                            "INSERT INTO model.reconciliation_conflicts "
                            "(tenant_id, attempt_id, kind, detail) "
                            "VALUES (:tenant_id, :attempt_id, :kind, CAST(:detail AS jsonb))"
                        ),
                        {
                            "tenant_id": tenant_id, "attempt_id": attempt_id, "kind": kind,
                            "detail": json.dumps({"usage": usage_record, "state": res["state"]}),
                        },
                    )

                if res["state"] == "SETTLED":
                    existing = res["usage"] if isinstance(res["usage"], dict) else json.loads(res["usage"])
                    if (
                        int(existing.get("input_tokens", -1)) == usage.input_tokens
                        and int(existing.get("cached_read_tokens", -1)) == usage.cached_read_tokens
                        and int(existing.get("output_tokens", -1)) == usage.output_tokens
                    ):
                        result = SettlementResult(
                            attempt_id, "SETTLED", True, 0, self._reservation_from_row(res)
                        )
                    else:
                        await conflict("usage_conflict")
                        pending_error = SettlementConflictError(
                            "attempt already settled with different usage"
                        )
                elif res["state"] == "RELEASED":
                    await conflict("late_after_release")
                    pending_error = SettlementConflictError(
                        "usage arrived after reservation was released"
                    )
                elif (
                    usage.input_tokens > int(res["input_token_limit"])
                    or usage.output_tokens > int(res["output_token_limit"])
                ):
                    await conflict("over_limit")
                    if res["state"] == "RESERVED":
                        await session.execute(
                            text(
                                "UPDATE model.reservations SET state = 'UNKNOWN', "
                                "unknown_reason = 'UsageOverLimit', updated_at = now() "
                                "WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id "
                                "AND state = 'RESERVED'"
                            ),
                            {"tenant_id": tenant_id, "attempt_id": attempt_id},
                        )
                    pending_error = UsageValidationError("usage exceeds reserved token limits")
                else:
                    rate = RateCard(
                        id=str(res["rate_card_id"]), provider=res["provider"],
                        model=res["model"], currency=res["currency"],
                        input_per_million_minor=int(res["input_rate_per_million"]),
                        cached_read_per_million_minor=int(res["cached_rate_per_million"]),
                        output_per_million_minor=int(res["output_rate_per_million"]),
                        simulated=bool(res["simulated"]),
                    )
                    actual = calculate_cost_minor(rate, usage)
                    reserved_amount = int(res["reserved_minor"])
                    if actual > reserved_amount:
                        await conflict("over_limit")
                        pending_error = UsageValidationError(
                            "settled cost exceeds reserved amount"
                        )
                    elif int(budget["reserved_minor"]) < reserved_amount:
                        pending_error = SettlementConflictError(
                            "budget reserved balance is inconsistent"
                        )
                    else:
                        await session.execute(
                            text(
                                "UPDATE model.run_budgets SET reserved_minor = reserved_minor - :reserved, "
                                "settled_minor = settled_minor + :actual, version = version + 1, "
                                "updated_at = now() WHERE tenant_id = :tenant_id AND run_id = :run_id"
                            ),
                            {"reserved": reserved_amount, "actual": actual,
                             "tenant_id": tenant_id, "run_id": res["run_id"]},
                        )
                        await session.execute(
                            text(
                                "UPDATE model.reservations SET state = 'SETTLED', settled_minor = :actual, "
                                "usage = CAST(:usage AS jsonb), unknown_reason = NULL, last_error = NULL, "
                                "provider_request_id = COALESCE(provider_request_id, :receipt), "
                                "settled_at = now(), updated_at = now(), lease_version = lease_version + 1 "
                                "WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id"
                            ),
                            {
                                "actual": actual, "usage": json.dumps(usage_record),
                                "receipt": provider_receipt_id, "tenant_id": tenant_id,
                                "attempt_id": attempt_id,
                            },
                        )
                        import hashlib

                        digest = hashlib.sha256(
                            json.dumps(usage_record, sort_keys=True, separators=(",", ":")).encode()
                        ).hexdigest()
                        await session.execute(
                            text(
                                "INSERT INTO model.settlement_receipts "
                                "(tenant_id, attempt_id, digest, input_tokens, cached_read_tokens, "
                                "output_tokens, amount_minor, provider_receipt_id) "
                                "VALUES (:tenant_id, :attempt_id, :digest, :inp, :cached, :out, "
                                ":amount, :receipt) "
                                "ON CONFLICT (tenant_id, attempt_id, digest) DO NOTHING"
                            ),
                            {
                                "tenant_id": tenant_id, "attempt_id": attempt_id, "digest": digest,
                                "inp": usage.input_tokens, "cached": usage.cached_read_tokens,
                                "out": usage.output_tokens, "amount": actual,
                                "receipt": provider_receipt_id,
                            },
                        )
                        updated = (
                            await session.execute(
                                text("SELECT * FROM model.reservations WHERE tenant_id = :tenant_id AND attempt_id = :attempt_id"),
                                {"tenant_id": tenant_id, "attempt_id": attempt_id},
                            )
                        ).mappings().one()
                        result = SettlementResult(
                            attempt_id, "SETTLED", False, actual,
                            self._reservation_from_row(updated),
                        )
        if pending_error is not None:
            raise pending_error
        assert result is not None
        return result
