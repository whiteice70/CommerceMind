"""Strict, tenant-scoped read-only tools for the bounded guide tool loop.

Only three public tools are exposed to the model: ``search_products``,
``check_compatibility`` and ``search_knowledge``. Arguments use Pydantic models
with ``extra="forbid"``; model arguments can only keep or narrow the current
shopping goal's hard conditions and can never widen them. Every returned
candidate/citation is rechecked for tenant ownership; a foreign record triggers
a sanitized security event and immediate termination.
"""
from __future__ import annotations

import inspect
import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.agent.state import ShoppingContext
from app.commerce.catalog import CatalogService, ProductRecord
from app.commerce.money import minor_to_yuan_text
from app.iam.tenant import TenantContext
from app.knowledge.retrieval import KnowledgeRetrievalService, KnowledgeSearchRequest
from app.knowledge.service import KnowledgeCitation
from app.rag.retrieval import HybridSearchRequest

ALLOWED_TOOLS = ("search_products", "check_compatibility", "search_knowledge")
RETRIEVAL_TOOLS = frozenset(ALLOWED_TOOLS)
_CATEGORY_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_SKU_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REF_PATTERN = re.compile(r"^(?:std:[a-z0-9][a-z0-9_-]{0,31}|[A-Za-z0-9][A-Za-z0-9._-]{0,63})$")
_SCOPE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_PRICE_MINOR = 2_000_000_000
MAX_MEMORY_GB = 1_000_000


class ToolError(Exception):
    code = "TOOL_ERROR"
    http_status = 422

    def __init__(self, message: str | None = None, *, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        super().__init__(message or self.code)


class ToolInputError(ToolError):
    code = "INVALID_TOOL_ARGUMENTS"


class ToolNotAllowedError(ToolError):
    code = "TOOL_NOT_ALLOWED"


class ToolContextError(ToolError):
    code = "TENANT_CONTEXT_MISSING"


class ToolSecurityError(ToolError):
    code = "TOOL_SECURITY_VIOLATION"


class ToolUnavailableError(ToolError):
    code = "TOOL_UNAVAILABLE"


SecuritySink = Callable[..., Awaitable[None] | None]


class SearchProductsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=200)
    category: str | None = Field(default=None, max_length=32)
    max_price_minor: int | None = Field(default=None, ge=1, le=MAX_PRICE_MINOR)
    memory_min_gb: int | None = Field(default=None, ge=0, le=MAX_MEMORY_GB)
    in_stock_only: bool = True
    exact_model: str | None = Field(default=None, max_length=80)
    limit: int = Field(default=5, ge=1, le=5)

    @field_validator("query")
    @classmethod
    def _query(cls, value: str) -> str:
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("query is invalid")
        return value

    @field_validator("category")
    @classmethod
    def _category(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().lower()
        if not _CATEGORY_PATTERN.fullmatch(value):
            raise ValueError("category is invalid")
        return value

    @field_validator("exact_model")
    @classmethod
    def _exact_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("exact_model is invalid")
        return value


class CheckCompatibilityArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    left: str = Field(min_length=1, max_length=80)
    right: str = Field(min_length=1, max_length=80)

    @field_validator("left", "right")
    @classmethod
    def _ref(cls, value: str) -> str:
        value = value.strip()
        if not _REF_PATTERN.fullmatch(value):
            raise ValueError("reference is invalid")
        return value


class SearchKnowledgeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=200)
    category: str | None = Field(default=None, max_length=32)
    sku_id: str | None = Field(default=None, max_length=64)
    region: str | None = Field(default=None, max_length=32)
    channel: str | None = Field(default=None, max_length=32)
    limit: int = Field(default=3, ge=1, le=5)

    @field_validator("query")
    @classmethod
    def _query(cls, value: str) -> str:
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("query is invalid")
        return value

    @field_validator("category")
    @classmethod
    def _category(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().lower()
        if not _CATEGORY_PATTERN.fullmatch(value):
            raise ValueError("category is invalid")
        return value

    @field_validator("sku_id")
    @classmethod
    def _sku(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not _SKU_PATTERN.fullmatch(value):
            raise ValueError("sku_id is invalid")
        return value

    @field_validator("region", "channel")
    @classmethod
    def _scope(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().lower()
        if not _SCOPE_PATTERN.fullmatch(value):
            raise ValueError("scope is invalid")
        return value


_TOOL_MODELS: dict[str, type[BaseModel]] = {
    "search_products": SearchProductsArgs,
    "check_compatibility": CheckCompatibilityArgs,
    "search_knowledge": SearchKnowledgeArgs,
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "search_products",
        "description": "按语义查询和结构化硬条件检索当前店铺已核验商品；只能保持或收窄当前硬条件。",
        "arguments": {
            "query": "string",
            "category": "string?",
            "max_price_minor": "integer?",
            "memory_min_gb": "integer?",
            "in_stock_only": "boolean=true",
            "exact_model": "string?",
            "limit": "integer 1-5",
        },
    },
    {
        "name": "check_compatibility",
        "description": "核验两个明确商品 SKU 或标准引用(std:)的兼容性；证据不足只返回 unknown。",
        "arguments": {"left": "ref", "right": "ref"},
    },
    {
        "name": "search_knowledge",
        "description": "检索当前店铺已审核且生效的政策片段与引用。",
        "arguments": {
            "query": "string",
            "category": "string?",
            "sku_id": "string?",
            "region": "string?",
            "channel": "string?",
            "limit": "integer 1-5",
        },
    },
]


@dataclass(frozen=True)
class PreparedToolCall:
    tool: str
    arguments: dict[str, Any]
    signature: str


@dataclass(frozen=True)
class ToolExecutionResult:
    tool: str
    result: dict[str, Any]
    data_version: str
    candidate_skus: tuple[str, ...] = ()
    citation_ids: tuple[str, ...] = ()
    citation_scope: dict[str, str | None] | None = None


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class GuideToolRegistry:
    def __init__(
        self,
        *,
        catalog: CatalogService,
        hybrid_search: Any | None = None,
        knowledge_retrieval: KnowledgeRetrievalService | None = None,
        knowledge_service: Any | None = None,
        security_sink: SecuritySink | None = None,
    ) -> None:
        self._catalog = catalog
        self._hybrid = hybrid_search
        self._knowledge = knowledge_retrieval
        self._knowledge_service = knowledge_service
        self._security_sink = security_sink

    @property
    def allowed_tools(self) -> tuple[str, ...]:
        return ALLOWED_TOOLS

    async def record_security(
        self,
        *,
        event_type: str,
        reason: str,
        context: TenantContext | None = None,
        tenant_id: Any = None,
        user_id: Any = None,
        request_id: str | None = None,
    ) -> None:
        if self._security_sink is None:
            return
        result = self._security_sink(
            event_type=event_type,
            reason=reason,
            tenant_id=tenant_id if tenant_id is not None else getattr(context, "tenant_id", None),
            user_id=user_id if user_id is not None else getattr(context, "user_id", None),
            request_id=request_id if request_id is not None else getattr(context, "request_id", None),
        )
        if inspect.isawaitable(result):
            await result

    def _require_context(self, context: TenantContext) -> None:
        if not isinstance(context, TenantContext) or context.tenant_id is None or context.user_id is None:
            raise ToolContextError("tenant context is required")

    def prepare(
        self,
        tool: Any,
        raw_arguments: Any,
        shopping_context: ShoppingContext | None = None,
    ) -> PreparedToolCall:
        if not isinstance(tool, str) or tool not in ALLOWED_TOOLS:
            raise ToolNotAllowedError("tool is not allowed")
        if raw_arguments is None:
            raw_arguments = {}
        if not isinstance(raw_arguments, Mapping):
            raise ToolInputError("tool arguments must be an object")
        model = _TOOL_MODELS[tool]
        try:
            parsed = model.model_validate(dict(raw_arguments))
        except ValidationError:
            raise ToolInputError("tool arguments are invalid") from None

        if tool == "search_products":
            args = self._prepare_search(parsed, shopping_context)
        elif tool == "check_compatibility":
            args = {"left": parsed.left, "right": parsed.right}
        else:
            args = self._prepare_knowledge(parsed, shopping_context)
        signature = _canonical_json({"tool": tool, "arguments": args})
        return PreparedToolCall(tool=tool, arguments=args, signature=signature)

    @staticmethod
    def _prepare_search(
        args: SearchProductsArgs, shopping: ShoppingContext | None
    ) -> dict[str, Any]:
        category = args.category
        budget = args.max_price_minor
        memory = args.memory_min_gb
        if shopping is not None:
            if shopping.storage_min_gb is not None:
                raise ToolInputError(
                    "storage condition cannot be verified", code="UNVERIFIABLE_CONDITION"
                )
            if shopping.category is not None:
                if category is not None and category != shopping.category:
                    raise ToolInputError(
                        "model cannot widen or change category", code="HARD_CONDITION_WIDENED"
                    )
                category = shopping.category
            if shopping.budget_unlimited:
                budget = args.max_price_minor
            elif shopping.budget_max_minor is not None:
                budget = (
                    min(budget, shopping.budget_max_minor)
                    if budget is not None
                    else shopping.budget_max_minor
                )
            if shopping.memory_min_gb is not None:
                memory = (
                    max(memory, shopping.memory_min_gb)
                    if memory is not None
                    else shopping.memory_min_gb
                )
        if args.in_stock_only is not True:
            raise ToolInputError(
                "model cannot disable in-stock constraint", code="HARD_CONDITION_WIDENED"
            )
        return {
            "query": args.query,
            "category": category,
            "max_price_minor": budget,
            "memory_min_gb": memory,
            "in_stock_only": True,
            "exact_model": args.exact_model,
            "limit": args.limit,
        }

    @staticmethod
    def _prepare_knowledge(
        args: SearchKnowledgeArgs, shopping: ShoppingContext | None
    ) -> dict[str, Any]:
        category = args.category
        if shopping is not None and shopping.category is not None:
            if category is not None and category != shopping.category:
                raise ToolInputError(
                    "model cannot widen or change policy category",
                    code="HARD_CONDITION_WIDENED",
                )
            category = shopping.category
        return {
            "query": args.query,
            "category": category,
            "sku_id": args.sku_id,
            "region": args.region,
            "channel": args.channel,
            "limit": args.limit,
        }

    @staticmethod
    def _product_payload(record: ProductRecord) -> dict[str, Any]:
        return {
            "sku_id": record.sku_id,
            "title": record.title,
            "category": record.category,
            "price_minor": record.price_minor,
            "price_text": minor_to_yuan_text(record.price_minor),
            "currency": record.currency,
            "memory_gb": record.memory_gb,
            "in_stock": bool(record.in_stock),
            "version": int(record.version),
        }

    async def _assert_tenant_records(
        self, context: TenantContext, records: list[ProductRecord]
    ) -> None:
        for record in records:
            if record.tenant_id != context.tenant_id:
                await self.record_security(
                    event_type="foreign_candidate_detected",
                    reason="tool_result_tenant_mismatch",
                    context=context,
                )
                raise ToolSecurityError("foreign candidate detected")

    async def _execute_search(
        self, context: TenantContext, args: dict[str, Any], *, session_id: str | None
    ) -> ToolExecutionResult:
        records: list[ProductRecord]
        source = "catalog"
        degraded = False
        exhaustive = True
        coverage_complete = True
        catalog_version = 0
        if self._hybrid is not None:
            try:
                request = HybridSearchRequest(
                    query=args["query"],
                    category=args["category"],
                    max_price_minor=args["max_price_minor"],
                    memory_min_gb=args["memory_min_gb"],
                    in_stock_only=True,
                    exact_model=args["exact_model"],
                    limit=args["limit"],
                    session_id=session_id,
                )
                outcome = await self._hybrid.search(context, request)
                records = list(outcome.items)
                source = outcome.source
                degraded = bool(outcome.degraded)
                exhaustive = bool(outcome.exhaustive)
                coverage_complete = bool(getattr(outcome, "coverage_complete", True))
                catalog_version = int(getattr(outcome, "catalog_version", 0))
            except Exception as exc:  # noqa: BLE001 - degrade to bounded SQL template
                if getattr(exc, "code", "") in {"MEMBERSHIP_UNAVAILABLE", "USER_CONTEXT_REQUIRED"}:
                    raise ToolError("membership is unavailable") from None
                records = []
                degraded = True
                exhaustive = False
                coverage_complete = False
        else:
            try:
                records = await self._catalog.search_products(
                    context,
                    query=None if args["exact_model"] else args["query"],
                    exact_model=args["exact_model"],
                    category=args["category"],
                    max_price_minor=args["max_price_minor"],
                    memory_min_gb=args["memory_min_gb"],
                    in_stock_only=True,
                    limit=args["limit"],
                )
            except Exception as exc:  # noqa: BLE001 - typed tool failure
                if getattr(exc, "code", "") == "MEMBERSHIP_UNAVAILABLE":
                    raise ToolError("membership is unavailable") from None
                raise ToolUnavailableError("catalog is unavailable") from None
        if len(records) > args["limit"]:
            records = records[: args["limit"]]
        await self._assert_tenant_records(context, records)
        items = [self._product_payload(record) for record in records]
        result = {
            "items": items,
            "source": source,
            "degraded": degraded,
            "exhaustive": exhaustive,
            "coverage_complete": coverage_complete,
            "count": len(items),
        }
        data_version = _canonical_json(
            {
                "source": source,
                "catalog_version": catalog_version,
                "items": [[item["sku_id"], item["version"]] for item in items],
            }
        )
        return ToolExecutionResult(
            tool="search_products",
            result=result,
            data_version=data_version,
            candidate_skus=tuple(item["sku_id"] for item in items),
        )

    async def _execute_compatibility(
        self, context: TenantContext, args: dict[str, Any]
    ) -> ToolExecutionResult:
        left, right = args["left"], args["right"]
        product_refs = [ref for ref in (left, right) if not ref.startswith("std:")]
        visible: dict[str, ProductRecord] = {}
        if product_refs:
            try:
                visible = await self.fetch_authoritative(context, product_refs)
            except ToolSecurityError:
                raise
            except Exception:  # noqa: BLE001
                visible = {}
            if any(ref not in visible for ref in product_refs):
                result = {
                    "status": "unknown",
                    "promises_compatible": False,
                    "degraded": False,
                    "reason": "reference_not_visible",
                    "evidence": [],
                }
                return ToolExecutionResult(
                    tool="check_compatibility",
                    result=result,
                    data_version=_canonical_json(result),
                )
        if self._hybrid is None:
            result = {
                "status": "unknown",
                "promises_compatible": False,
                "degraded": True,
                "reason": "graph_unavailable",
                "evidence": [],
            }
            return ToolExecutionResult(
                tool="check_compatibility",
                result=result,
                data_version=_canonical_json(result),
            )
        try:
            outcome = await self._hybrid.search(
                context,
                HybridSearchRequest(
                    query="兼容性核验",
                    compatibility_pair=(left, right),
                    limit=1,
                ),
            )
            compatibility = outcome.compatibility
        except Exception:  # noqa: BLE001 - never promise compatibility on failure
            compatibility = None
        if compatibility is None:
            result = {
                "status": "unknown",
                "promises_compatible": False,
                "degraded": True,
                "reason": "graph_unavailable",
                "evidence": [],
            }
        else:
            result = {
                "status": compatibility.status,
                "promises_compatible": bool(compatibility.promises_compatible),
                "degraded": bool(compatibility.degraded),
                "reason": compatibility.reason,
                "evidence": list(compatibility.evidence)[:5],
            }
        return ToolExecutionResult(
            tool="check_compatibility",
            result=result,
            data_version=_canonical_json(result),
        )

    async def _execute_knowledge(
        self, context: TenantContext, args: dict[str, Any]
    ) -> ToolExecutionResult:
        scope = {
            "category": args["category"],
            "sku_id": args["sku_id"],
            "region": args["region"],
            "channel": args["channel"],
        }
        if self._knowledge is None:
            result = {
                "citations": [],
                "handoff": True,
                "handoff_reason": "knowledge_unavailable",
                "source": "unavailable",
                "degraded": True,
            }
            return ToolExecutionResult(
                tool="search_knowledge",
                result=result,
                data_version=_canonical_json(result),
                citation_scope=scope,
            )
        try:
            outcome = await self._knowledge.search(
                context,
                KnowledgeSearchRequest(
                    query=args["query"],
                    category=args["category"],
                    sku_id=args["sku_id"],
                    region=args["region"],
                    channel=args["channel"],
                    limit=args["limit"],
                ),
            )
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "code", "") in {"MEMBERSHIP_UNAVAILABLE", "USER_CONTEXT_REQUIRED"}:
                raise ToolError("membership is unavailable") from None
            result = {
                "citations": [],
                "handoff": True,
                "handoff_reason": "knowledge_unavailable",
                "source": "unavailable",
                "degraded": True,
            }
            return ToolExecutionResult(
                tool="search_knowledge",
                result=result,
                data_version=_canonical_json(result),
                citation_scope=scope,
            )
        citations = []
        for citation in outcome.citations:
            if citation.tenant_id != context.tenant_id:
                await self.record_security(
                    event_type="foreign_candidate_detected",
                    reason="knowledge_citation_tenant_mismatch",
                    context=context,
                )
                raise ToolSecurityError("foreign citation detected")
            citations.append(
                {
                    "chunk_id": citation.chunk_id,
                    "document_id": citation.document_id,
                    "version": int(citation.version),
                    "title": citation.title,
                    "page": int(citation.page),
                    "content": citation.content[:600],
                    "visibility": citation.visibility,
                }
            )
        result = {
            "citations": citations,
            "handoff": bool(outcome.handoff),
            "handoff_reason": outcome.handoff_reason,
            "source": outcome.source,
            "degraded": bool(outcome.degraded),
            "allowed_visibilities": list(outcome.allowed_visibilities),
        }
        data_version = _canonical_json(
            [
                [citation.chunk_id, int(citation.version)]
                for citation in outcome.citations
            ]
        )
        return ToolExecutionResult(
            tool="search_knowledge",
            result=result,
            data_version=data_version,
            citation_ids=tuple(citation.chunk_id for citation in outcome.citations),
            citation_scope=scope,
        )

    async def execute_prepared(
        self,
        context: TenantContext,
        prepared: PreparedToolCall,
        *,
        session_id: str | None = None,
    ) -> ToolExecutionResult:
        self._require_context(context)
        if prepared.tool == "search_products":
            return await self._execute_search(
                context, prepared.arguments, session_id=session_id
            )
        if prepared.tool == "check_compatibility":
            return await self._execute_compatibility(context, prepared.arguments)
        if prepared.tool == "search_knowledge":
            return await self._execute_knowledge(context, prepared.arguments)
        raise ToolNotAllowedError("tool is not allowed")

    async def fetch_authoritative(
        self, context: TenantContext, sku_ids: list[str] | tuple[str, ...]
    ) -> dict[str, ProductRecord]:
        self._require_context(context)
        try:
            records = await self._catalog.fetch_search_candidates(context, list(sku_ids))
        except Exception:  # noqa: BLE001
            raise ToolUnavailableError("catalog is unavailable") from None
        for sku, record in records.items():
            if record.tenant_id != context.tenant_id:
                await self.record_security(
                    event_type="foreign_candidate_detected",
                    reason="verification_tenant_mismatch",
                    context=context,
                )
                raise ToolSecurityError("foreign candidate detected")
        return records

    async def verify_citation(
        self,
        context: TenantContext,
        chunk_id: str,
        scope: Mapping[str, str | None] | None,
    ) -> KnowledgeCitation | None:
        if self._knowledge is None:
            return None
        scope_map = dict(scope or {})
        try:
            citation = await self._knowledge.verify_citation(
                context,
                chunk_id,
                category=scope_map.get("category"),
                sku_id=scope_map.get("sku_id"),
                region=scope_map.get("region"),
                channel=scope_map.get("channel"),
            )
        except Exception:  # noqa: BLE001 - unverifiable citation is rejected
            return None
        if citation is None:
            return None
        if citation.tenant_id != context.tenant_id:
            await self.record_security(
                event_type="foreign_candidate_detected",
                reason="citation_verification_tenant_mismatch",
                context=context,
            )
            raise ToolSecurityError("foreign citation detected")
        return citation
