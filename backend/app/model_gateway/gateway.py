"""Model gateway with failover, local concurrency slots and durable budgets.

Every attempt reserves worst-case cost before dispatch and settles actual
usage once. Unknown attempts keep their reservation; failover is allowed only
after the previous upstream call is proven stopped and released its local
user concurrency slot, and only if remaining budget still covers the backup.
Real billable providers are refused unless paid calls are explicitly enabled.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from app.iam.tenant import TenantContext
from app.model_gateway.ledger import (
    BudgetExceededError,
    LedgerError,
    ModelLedger,
    SettlementConflictError,
)
from app.model_gateway.rates import TokenUsage, UsageValidationError


class ProviderRequest(Protocol):
    run_id: UUID
    input_token_limit: int
    output_token_limit: int


@dataclass(frozen=True)
class ModelCallRequest:
    run_id: UUID
    input_token_limit: int
    output_token_limit: int
    total_timeout_sec: float = 35.0
    primary_timeout_sec: float = 15.0
    backup_timeout_sec: float = 10.0
    prompt: str | None = None


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    usage: TokenUsage | None
    provider_request_id: str | None = None


class ModelProvider(Protocol):
    provider_name: str
    model: str
    simulated: bool

    async def invoke(self, request: ModelCallRequest, attempt_id: UUID) -> ProviderResponse: ...

    async def confirm_stopped(self, attempt_id: UUID) -> bool: ...


class ProviderError(Exception):
    """Provider call failed; ``dispatched`` says whether billing may exist."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        dispatched: bool = True,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.dispatched = dispatched
        self.retryable = retryable


class GatewayError(Exception):
    code = "MODEL_GATEWAY_ERROR"
    http_status = 503

    def __init__(self, message: str, *, attempts: tuple["AttemptRecord", ...] = ()) -> None:
        super().__init__(message)
        self.attempts = attempts


class PaidModelDisabledError(GatewayError):
    code = "PAID_MODEL_DISABLED"
    http_status = 403


class ConcurrencyLimitError(GatewayError):
    code = "MODEL_CONCURRENCY_LIMIT"
    http_status = 429


class ProviderStopUnconfirmedError(GatewayError):
    code = "PROVIDER_STOP_UNCONFIRMED"
    http_status = 503


class ModelUnavailableError(GatewayError):
    code = "MODEL_UNAVAILABLE"
    http_status = 503


@dataclass(frozen=True)
class AttemptRecord:
    attempt_id: UUID
    provider_name: str
    model: str
    state: str
    reserved_minor: int
    settled_minor: int
    usage: dict[str, int] | None
    confirmed_stopped: bool | None
    error_type: str | None


@dataclass(frozen=True)
class GatewayResult:
    text: str
    provider_request_id: str | None
    selected: AttemptRecord
    attempts: tuple[AttemptRecord, ...]
    total_settled_minor: int


class LocalConcurrencyGate:
    """Per-process user/tenant/global slot guard (cross-process quota is M5-03)."""

    def __init__(self, *, global_limit: int = 4, tenant_limit: int = 2, user_limit: int = 1) -> None:
        if min(global_limit, tenant_limit, user_limit) < 1:
            raise ValueError("concurrency limits must be positive")
        self._limits = {
            ("global", "all"): global_limit,
        }
        self._tenant_limit = tenant_limit
        self._user_limit = user_limit
        self._active: dict[tuple[str, str], int] = {}
        self._tokens: dict[object, tuple[tuple[str, str], ...]] = {}

    def try_acquire(self, context: TenantContext) -> object | None:
        if not isinstance(context, TenantContext) or context.user_id is None:
            raise GatewayError("user context is required for model concurrency")
        keys = (
            ("global", "all"),
            ("tenant", str(context.tenant_id)),
            ("user", f"{context.tenant_id}:{context.user_id}"),
        )
        limits = (self._limits[keys[0]], self._tenant_limit, self._user_limit)
        for key, limit in zip(keys, limits):
            if self._active.get(key, 0) >= limit:
                return None
        token = object()
        for key in keys:
            self._active[key] = self._active.get(key, 0) + 1
        self._tokens[token] = keys
        return token

    def release(self, token: object) -> None:
        keys = self._tokens.pop(token, None)
        if keys is None:
            return
        for key in keys:
            count = self._active.get(key, 0) - 1
            if count <= 0:
                self._active.pop(key, None)
            else:
                self._active[key] = count

    def occupied(self, context: TenantContext) -> int:
        return self._active.get(("user", f"{context.tenant_id}:{context.user_id}"), 0)


class ModelGateway:
    def __init__(
        self,
        ledger: ModelLedger,
        *,
        gate: LocalConcurrencyGate | None = None,
        model_mode: str = "fixture",
        allow_paid_llm: bool = False,
        confirm_timeout_sec: float = 1.0,
    ) -> None:
        if model_mode not in {"fixture", "live"}:
            raise ValueError("model_mode must be fixture or live")
        if confirm_timeout_sec <= 0:
            raise ValueError("confirm_timeout_sec must be positive")
        self._ledger = ledger
        self._gate = gate or LocalConcurrencyGate()
        self._model_mode = model_mode
        self._allow_paid_llm = allow_paid_llm
        self._confirm_timeout = confirm_timeout_sec

    def _assert_allowed(self, provider: ModelProvider) -> None:
        if not isinstance(provider.provider_name, str) or not isinstance(provider.model, str):
            raise GatewayError("provider identity is invalid")
        if provider.simulated:
            return
        if not (self._allow_paid_llm and self._model_mode == "live"):
            raise PaidModelDisabledError(
                "real billable model calls are disabled (MODEL_MODE=fixture/ALLOW_PAID_LLM=0)"
            )

    async def _confirm_stopped(self, provider: ModelProvider, attempt_id: UUID) -> bool:
        try:
            result = await asyncio.wait_for(
                provider.confirm_stopped(attempt_id), timeout=self._confirm_timeout
            )
            return result is True
        except Exception:  # noqa: BLE001 - unproven stop stays conservative
            return False

    async def invoke(
        self,
        context: TenantContext,
        request: ModelCallRequest,
        *,
        primary: ModelProvider,
        backup: ModelProvider | None = None,
        max_attempts: int = 2,
    ) -> GatewayResult:
        if not isinstance(request.run_id, UUID):
            raise GatewayError("run_id is required")
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not 1 <= max_attempts <= 4:
            raise GatewayError("max_attempts must be in [1, 4]")
        if request.total_timeout_sec <= 0:
            raise GatewayError("total timeout must be positive")
        if max_attempts > 1 and backup is None:
            # Repeating the same primary is allowed only when explicitly passed.
            backup = primary
        providers = [primary] + ([backup] if backup is not None else [])
        attempts: list[AttemptRecord] = []
        last_error: Exception | None = None
        deadline = time.monotonic() + request.total_timeout_sec

        for index in range(max_attempts):
            provider = providers[min(index, len(providers) - 1)]
            self._assert_allowed(provider)
            token = self._gate.try_acquire(context)
            if token is None:
                last_error = ConcurrencyLimitError(
                    "model concurrency limit reached", attempts=tuple(attempts)
                )
                break
            try:
                reservation = await self._ledger.reserve(
                    context,
                    run_id=request.run_id,
                    provider=provider.provider_name,
                    model=provider.model,
                    input_token_limit=request.input_token_limit,
                    output_token_limit=request.output_token_limit,
                    simulated=provider.simulated,
                )
            except Exception:
                self._gate.release(token)
                raise
            attempt_id = reservation.attempt_id
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await self._ledger.release(
                    context, attempt_id, evidence="deadline elapsed before dispatch"
                )
                self._gate.release(token)
                attempts.append(
                    AttemptRecord(
                        attempt_id, provider.provider_name, provider.model, "RELEASED",
                        reservation.reserved_minor, 0, None, None, "DeadlineBeforeDispatch",
                    )
                )
                last_error = ModelUnavailableError("total model timeout elapsed", attempts=tuple(attempts))
                break
            per_call = (
                request.primary_timeout_sec if index == 0 else request.backup_timeout_sec
            )
            timeout = min(remaining, per_call if per_call > 0 else remaining)

            try:
                response = await asyncio.wait_for(
                    provider.invoke(request, attempt_id), timeout=timeout
                )
            except asyncio.TimeoutError:
                unknown = await self._ledger.mark_unknown(
                    context, attempt_id, "ProviderTimeout"
                )
                confirmed = await self._confirm_stopped(provider, attempt_id)
                attempts.append(
                    AttemptRecord(
                        attempt_id, provider.provider_name, provider.model, unknown.state,
                        unknown.reserved_minor, 0, None, confirmed, "ProviderTimeout",
                    )
                )
                if not confirmed:
                    raise ProviderStopUnconfirmedError(
                        "provider stop could not be confirmed after timeout",
                        attempts=tuple(attempts),
                    ) from None
                self._gate.release(token)
                last_error = ModelUnavailableError("provider timed out", attempts=tuple(attempts))
                continue
            except ProviderError as exc:
                last_error = exc
                if not exc.dispatched:
                    released = await self._ledger.release(
                        context,
                        attempt_id,
                        evidence=f"provider rejected status={exc.status_code or 'error'}",
                    )
                    self._gate.release(token)
                    attempts.append(
                        AttemptRecord(
                            attempt_id, provider.provider_name, provider.model, released.state,
                            released.reservation.reserved_minor, 0, None, True,
                            type(exc).__name__,
                        )
                    )
                    if exc.retryable:
                        continue
                    break
                unknown = await self._ledger.mark_unknown(
                    context, attempt_id, type(exc).__name__
                )
                confirmed = await self._confirm_stopped(provider, attempt_id)
                attempts.append(
                    AttemptRecord(
                        attempt_id, provider.provider_name, provider.model, unknown.state,
                        unknown.reserved_minor, 0, None, confirmed,
                        type(exc).__name__,
                    )
                )
                if not confirmed:
                    raise ProviderStopUnconfirmedError(
                        "provider stop could not be confirmed after error",
                        attempts=tuple(attempts),
                    ) from None
                self._gate.release(token)
                continue
            except Exception as exc:  # noqa: BLE001 - unknown provider failure
                last_error = exc
                unknown = await self._ledger.mark_unknown(
                    context, attempt_id, type(exc).__name__
                )
                confirmed = await self._confirm_stopped(provider, attempt_id)
                attempts.append(
                    AttemptRecord(
                        attempt_id, provider.provider_name, provider.model, unknown.state,
                        unknown.reserved_minor, 0, None, confirmed,
                        type(exc).__name__,
                    )
                )
                if not confirmed:
                    raise ProviderStopUnconfirmedError(
                        "provider stop could not be confirmed after unexpected error",
                        attempts=tuple(attempts),
                    ) from None
                self._gate.release(token)
                continue

            # Check upstream execution state before reporting or releasing slot.
            stopped = await self._confirm_stopped(provider, attempt_id)
            if not stopped:
                # The call returned but provider cannot confirm no background
                # execution; be conservative and do not release the slot.
                if response.usage is not None:
                    try:
                        settled = await self._ledger.settle_usage(
                            context, attempt_id, response.usage,
                            provider_receipt_id=response.provider_request_id,
                        )
                    except (UsageValidationError, SettlementConflictError):
                        raise
                    attempts.append(
                        AttemptRecord(
                            attempt_id, provider.provider_name, provider.model, "SETTLED",
                            reservation.reserved_minor, settled.delta_settled_minor,
                            response.usage.to_record(), False, None,
                        )
                    )
                    # Returned usage is accounted, but concurrency stays held
                    # because background billing/execution was not disproven.
                    raise ProviderStopUnconfirmedError(
                        "provider returned but stop state is unconfirmed",
                        attempts=tuple(attempts),
                    ) from None
            if response.usage is None:
                unknown = await self._ledger.mark_unknown(
                    context, attempt_id, "MissingUsage"
                )
                attempts.append(
                    AttemptRecord(
                        attempt_id, provider.provider_name, provider.model, unknown.state,
                        unknown.reserved_minor, 0, None, stopped, "MissingUsage",
                    )
                )
                self._gate.release(token)
                last_error = ModelUnavailableError(
                    "provider response omitted usage", attempts=tuple(attempts)
                )
                continue
            try:
                settled = await self._ledger.settle_usage(
                    context, attempt_id, response.usage,
                    provider_receipt_id=response.provider_request_id,
                )
            except (UsageValidationError, SettlementConflictError):
                self._gate.release(token)
                raise
            self._gate.release(token)
            attempts.append(
                AttemptRecord(
                    attempt_id, provider.provider_name, provider.model, "SETTLED",
                    reservation.reserved_minor, settled.delta_settled_minor,
                    response.usage.to_record(), stopped, None,
                )
            )
            return GatewayResult(
                text=response.text,
                provider_request_id=response.provider_request_id,
                selected=attempts[-1],
                attempts=tuple(attempts),
                total_settled_minor=sum(a.settled_minor for a in attempts),
            )

        if isinstance(last_error, ConcurrencyLimitError):
            raise last_error
        if isinstance(last_error, GatewayError):
            raise last_error
        raise ModelUnavailableError(
            "all model attempts failed", attempts=tuple(attempts)
        ) from last_error
