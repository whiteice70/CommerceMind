"""Model client abstraction for the bounded guide tool loop.

``GatewayGuideModelClient`` routes every model call through the M4-01
``ModelGateway``/durable ledger (reservation before dispatch, settlement after
usage) and never makes paid calls unless the gateway configuration allows it.
``FixtureGuideProvider`` is a deterministic simulated provider for
``MODEL_MODE=fixture`` so the full tool loop can be exercised without a paid
provider; tests can also inject scripted providers/clients.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from app.model_gateway import (
    BudgetConflictError,
    GatewayError,
    LedgerError,
    ModelCallRequest,
    ModelGateway,
    ModelLedger,
    ProviderResponse,
    TokenUsage,
)


@dataclass(frozen=True)
class ModelTurnResponse:
    ok: bool
    text: str | None = None
    error_code: str | None = None
    input_tokens: int = 0
    cached_read_tokens: int = 0
    output_tokens: int = 0
    settled_minor: int = 0
    provider: str | None = None
    model: str | None = None


@runtime_checkable
class GuideModelClient(Protocol):
    async def invoke(
        self,
        context: Any,
        run_id: UUID,
        *,
        prompt: str,
        input_token_limit: int,
        output_token_limit: int,
        timeout_sec: float,
    ) -> ModelTurnResponse: ...


class GatewayGuideModelClient:
    def __init__(
        self,
        ledger: ModelLedger,
        gateway: ModelGateway,
        primary: Any,
        backup: Any | None = None,
        *,
        budget_minor: int = 120,
        ensure_budget: bool = True,
    ) -> None:
        if isinstance(budget_minor, bool) or not isinstance(budget_minor, int) or budget_minor < 0:
            raise ValueError("budget_minor must be a non-negative integer")
        self._ledger = ledger
        self._gateway = gateway
        self._primary = primary
        self._backup = backup
        self._budget = budget_minor
        self._ensure = ensure_budget

    async def invoke(
        self,
        context: Any,
        run_id: UUID,
        *,
        prompt: str,
        input_token_limit: int,
        output_token_limit: int,
        timeout_sec: float,
    ) -> ModelTurnResponse:
        if timeout_sec <= 0:
            return ModelTurnResponse(ok=False, error_code="TURN_DEADLINE_EXCEEDED")
        if self._ensure:
            try:
                await self._ledger.open_run_budget(
                    context, run_id=run_id, limit_minor=self._budget
                )
            except BudgetConflictError:
                # A budget already opened for this run (possibly lower) is
                # authoritative; the gateway enforces its real remaining balance.
                pass
            except LedgerError as exc:
                return ModelTurnResponse(
                    ok=False, error_code=getattr(exc, "code", "MODEL_LEDGER_ERROR")
                )
        primary_timeout = max(0.05, min(15.0, float(timeout_sec)))
        backup_timeout = max(0.05, min(10.0, float(timeout_sec)))
        request = ModelCallRequest(
            run_id=run_id,
            input_token_limit=input_token_limit,
            output_token_limit=output_token_limit,
            total_timeout_sec=float(timeout_sec),
            primary_timeout_sec=primary_timeout,
            backup_timeout_sec=backup_timeout,
            prompt=prompt,
        )
        max_attempts = 2 if self._backup is not None else 1
        try:
            result = await self._gateway.invoke(
                context,
                request,
                primary=self._primary,
                backup=self._backup,
                max_attempts=max_attempts,
            )
        except (GatewayError, LedgerError) as exc:
            return ModelTurnResponse(
                ok=False, error_code=str(getattr(exc, "code", "MODEL_UNAVAILABLE"))
            )
        except Exception as exc:  # noqa: BLE001 - model failures degrade to templates
            return ModelTurnResponse(
                ok=False, error_code=f"MODEL_{type(exc).__name__.upper()}"
            )
        usage = result.selected.usage or {}
        return ModelTurnResponse(
            ok=True,
            text=result.text,
            input_tokens=int(usage.get("input_tokens", 0)),
            cached_read_tokens=int(usage.get("cached_read_tokens", 0)),
            output_tokens=int(usage.get("output_tokens", 0)),
            settled_minor=int(result.total_settled_minor),
            provider=result.selected.provider_name,
            model=result.selected.model,
        )


class FixtureGuideProvider:
    """Deterministic simulated provider for the single guide tool loop."""

    provider_name = "fixture-primary"
    model = "cm-primary-v1"
    simulated = True

    def __init__(self) -> None:
        self.calls = 0

    async def confirm_stopped(self, attempt_id: UUID) -> bool:
        return True

    async def invoke(self, request: ModelCallRequest, attempt_id: UUID) -> ProviderResponse:
        self.calls += 1
        text_payload = request.prompt or ""
        try:
            payload = json.loads(text_payload)
            if not isinstance(payload, dict):
                raise ValueError("prompt must be object")
        except (TypeError, ValueError):
            payload = {}
        user_text = str(payload.get("user_text") or "")
        context = payload.get("shopping_context") or {}
        if not isinstance(context, dict):
            context = {}
        observations = payload.get("observations") or []
        if not isinstance(observations, list):
            observations = []
        action: dict[str, Any]
        if observations and isinstance(observations[-1], dict):
            last = observations[-1]
            tool = last.get("tool")
            result = last.get("result") if isinstance(last.get("result"), dict) else {}
            if tool == "search_products":
                items = result.get("items") if isinstance(result.get("items"), list) else []
                ids = [
                    item.get("sku_id")
                    for item in items[:3]
                    if isinstance(item, dict) and isinstance(item.get("sku_id"), str)
                ]
                action = {
                    "action": "final",
                    "message": "",
                    "candidate_ids": ids,
                    "citations": [],
                    "reasons": {sku: "符合当前条件的已核验候选" for sku in ids},
                }
            elif tool == "search_knowledge":
                citations = (
                    result.get("citations")
                    if isinstance(result.get("citations"), list)
                    else []
                )
                ids = [
                    item.get("chunk_id")
                    for item in citations[:2]
                    if isinstance(item, dict) and isinstance(item.get("chunk_id"), str)
                ]
                action = {
                    "action": "final",
                    "message": "",
                    "candidate_ids": [],
                    "citations": ids,
                    "reasons": {},
                }
            elif tool == "check_compatibility":
                action = {
                    "action": "final",
                    "message": "",
                    "candidate_ids": [],
                    "citations": [],
                    "reasons": {},
                }
            else:
                action = {
                    "action": "clarify",
                    "message": "请补充你想购买的品类、预算或用途？",
                }
        elif any(keyword in user_text for keyword in ("政策", "退货", "保修", "价保")):
            action = {
                "action": "call_tool",
                "tool": "search_knowledge",
                "arguments": {
                    "query": user_text[:200],
                    "category": context.get("category"),
                    "limit": 3,
                },
            }
        elif "兼容" in user_text:
            action = {
                "action": "clarify",
                "message": "请提供需要核验兼容性的两个商品 SKU 或标准引用？",
            }
        elif payload.get("tools"):
            arguments: dict[str, Any] = {"query": user_text[:200], "limit": 5}
            if isinstance(context.get("category"), str):
                arguments["category"] = context["category"]
            if isinstance(context.get("budget_max_minor"), int):
                arguments["max_price_minor"] = context["budget_max_minor"]
            if isinstance(context.get("memory_min_gb"), int):
                arguments["memory_min_gb"] = context["memory_min_gb"]
            action = {
                "action": "call_tool",
                "tool": "search_products",
                "arguments": arguments,
            }
        else:
            action = {
                "action": "clarify",
                "message": "请补充商品品类、预算或用途等条件？",
            }
        response_text = json.dumps(action, ensure_ascii=False, separators=(",", ":"))
        input_tokens = min(
            request.input_token_limit,
            max(1, len(text_payload.encode("utf-8")) // 4),
        )
        output_tokens = min(
            request.output_token_limit,
            max(1, len(response_text.encode("utf-8")) // 4),
        )
        return ProviderResponse(
            text=response_text,
            usage=TokenUsage(
                input_tokens=input_tokens,
                cached_read_tokens=0,
                output_tokens=output_tokens,
            ),
            provider_request_id=f"fixture-guide-{attempt_id}",
        )
