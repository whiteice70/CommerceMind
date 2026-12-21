"""Consumer chat API: conversations, POST SSE chat, run status and history."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.api.errors import error_response
from app.commerce.batches import ProductBatchService, ReferencedBatch
from app.iam import AuthError, AuthService, AuthenticatedSession, TokenError
from app.iam.tenant import TenantContext
from app.services import (
    ChatStreamManager,
    ConversationAccessDeniedError,
    TurnError,
    TurnService,
    turn_error_message,
)

router = APIRouter(prefix="/api/v1", tags=["chat"])

_AUTH_STATUS: dict[str, int] = {
    "AUTHENTICATION_REQUIRED": 401,
    "INVALID_ACCESS_TOKEN": 401,
    "ACCESS_TOKEN_EXPIRED": 401,
    "ACCESS_TOKEN_REVOKED": 401,
    "INVALID_REFRESH_TOKEN": 401,
    "MEMBERSHIP_UNAVAILABLE": 403,
}
_AUTH_MESSAGES: dict[str, str] = {
    "AUTHENTICATION_REQUIRED": "请先登录",
    "INVALID_ACCESS_TOKEN": "访问凭证无效，请重新登录",
    "ACCESS_TOKEN_EXPIRED": "访问凭证已过期，请刷新后重试",
    "ACCESS_TOKEN_REVOKED": "登录状态已失效，请重新登录",
    "MEMBERSHIP_UNAVAILABLE": "当前店铺不可用",
}
_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-store",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}
_JSON_HEADERS = {"Cache-Control": "no-store"}


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: UUID
    client_message_id: str = Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"
    )
    text: str = Field(min_length=1, max_length=8000)
    reference_batch_id: UUID | None = None


def _bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _auth_error(request: Request, code: str) -> JSONResponse:
    return error_response(
        request,
        status_code=_AUTH_STATUS.get(code, 401),
        code=code,
        message=_AUTH_MESSAGES.get(code, "登录状态无效"),
        retryable=False,
    )


async def _authenticate(
    request: Request,
) -> tuple[AuthService, AuthenticatedSession] | JSONResponse:
    auth_service = getattr(request.app.state, "auth_service", None)
    if auth_service is None:
        return error_response(
            request,
            status_code=503,
            code="AUTH_NOT_CONFIGURED",
            message="认证服务尚未配置",
            retryable=False,
        )
    token = _bearer_token(request)
    if token is None:
        return _auth_error(request, "AUTHENTICATION_REQUIRED")
    try:
        session = await auth_service.validate_access_token(token)
    except (AuthError, TokenError) as exc:
        code = getattr(exc, "code", "INVALID_ACCESS_TOKEN")
        return _auth_error(request, str(code))
    return auth_service, session


def _context(session: AuthenticatedSession, request: Request) -> TenantContext:
    return TenantContext(
        tenant_id=session.tenant_id,
        user_id=session.user_id,
        request_id=request.state.request_id,
    )


def _components(
    request: Request,
) -> tuple[TurnService, ChatStreamManager, ProductBatchService] | None:
    turn_service = getattr(request.app.state, "turn_service", None)
    chat_manager = getattr(request.app.state, "chat_stream_manager", None)
    batch_service = getattr(request.app.state, "batch_service", None)
    if turn_service is None or chat_manager is None or batch_service is None:
        return None
    return turn_service, chat_manager, batch_service


def _chat_not_configured(request: Request) -> JSONResponse:
    return error_response(
        request,
        status_code=503,
        code="CHAT_NOT_CONFIGURED",
        message="聊天服务尚未就绪",
        retryable=True,
    )


def _turn_error(request: Request, exc: TurnError) -> JSONResponse:
    code = str(getattr(exc, "code", "TURN_ERROR"))
    return error_response(
        request,
        status_code=int(getattr(exc, "http_status", 400)),
        code=code,
        message=turn_error_message(code),
        retryable=int(getattr(exc, "http_status", 400)) >= 500,
    )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _public_item(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "position": int(item.get("position", 0)),
        "sku_id": str(item.get("sku_id", "")),
        "title": str(item.get("title", "")),
        "price_minor": int(item.get("price_minor", 0)),
        "currency": str(item.get("currency", "")),
        "memory_gb": (
            int(item["memory_gb"]) if item.get("memory_gb") is not None else None
        ),
        "source": str(item.get("source", "catalog")),
    }


def _public_batch_snapshot(batch: ReferencedBatch) -> dict[str, Any]:
    return {
        "batch_id": str(batch.id),
        "items": [_public_item(item) for item in batch.items],
        "goal_id": str(batch.goal_id) if batch.goal_id is not None else None,
        "degraded": bool(batch.degraded),
        "message_id": str(batch.message_id),
        "message_seq": int(batch.message_seq),
        "run_id": str(batch.run_id),
        "historical": True,
    }


def public_completion_snapshot(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Expose the committed T2 snapshot without internal checkpoint details."""
    if not isinstance(raw, Mapping):
        return None
    batch_id = raw.get("batch_id")
    items = raw.get("batch_items") if batch_id else []
    if not isinstance(items, list):
        items = []
    return {
        "reply_text": str(raw.get("reply_text") or ""),
        "batch_id": str(batch_id) if batch_id else None,
        "items": [_public_item(item) for item in items if isinstance(item, Mapping)],
        "goal_id": str(raw["goal_id"]) if raw.get("goal_id") else None,
        "degraded": bool(raw.get("degraded", False)),
        "message_id": str(raw["message_id"]) if raw.get("message_id") else None,
        "message_seq": (
            int(raw["message_seq"]) if raw.get("message_seq") is not None else None
        ),
        "user_message_id": (
            str(raw["user_message_id"]) if raw.get("user_message_id") else None
        ),
        "user_message_seq": (
            int(raw["user_message_seq"])
            if raw.get("user_message_seq") is not None
            else None
        ),
        "run_id": str(raw["run_id"]) if raw.get("run_id") else None,
        "conversation_id": (
            str(raw["conversation_id"]) if raw.get("conversation_id") else None
        ),
        "execution_version": (
            int(raw["execution_version"])
            if raw.get("execution_version") is not None
            else None
        ),
        "historical": True,
    }


def _run_payload(run: Any, *, duplicate: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "run_id": str(run.id),
        "conversation_id": str(run.conversation_id),
        "status": run.status,
        "execution_version": int(run.execution_version),
        "duplicate": duplicate,
        "snapshot": None,
        "created_at": _iso(run.created_at),
        "updated_at": _iso(run.updated_at),
        "completed_at": _iso(run.completed_at),
    }
    if run.status == "completed":
        payload["snapshot"] = public_completion_snapshot(run.completion_snapshot)
    elif run.error_code:
        payload["error"] = {
            "code": run.error_code,
            "retryable": run.status == "running",
        }
    return payload


@router.post("/conversations")
async def create_conversation(request: Request) -> JSONResponse:
    auth = await _authenticate(request)
    if isinstance(auth, JSONResponse):
        return auth
    components = _components(request)
    if components is None:
        return _chat_not_configured(request)
    turn_service, _manager, _batch_service = components
    context = _context(auth[1], request)
    try:
        conversation = await turn_service.create_conversation(context)
    except ConversationAccessDeniedError as exc:
        return _turn_error(request, exc)
    except TurnError as exc:
        return _turn_error(request, exc)
    return JSONResponse(
        status_code=201,
        content={
            "conversation_id": str(conversation.id),
            "created_at": _iso(conversation.created_at),
        },
        headers=_JSON_HEADERS,
    )


@router.get("/conversations/{conversation_id}/messages")
async def list_conversation_messages(
    conversation_id: str,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
) -> JSONResponse:
    auth = await _authenticate(request)
    if isinstance(auth, JSONResponse):
        return auth
    components = _components(request)
    if components is None:
        return _chat_not_configured(request)
    turn_service, _manager, batch_service = components
    context = _context(auth[1], request)
    fetch_limit = limit + 1 if limit < 100 else 100
    try:
        rows = await turn_service.list_messages(
            context, conversation_id, after_seq=after_seq, limit=fetch_limit
        )
    except TurnError as exc:
        return _turn_error(request, exc)

    has_more = len(rows) > limit
    rows = rows[:limit]
    messages: list[dict[str, Any]] = []
    for message in rows:
        payload = message.payload
        body: dict[str, Any] = {
            "id": str(message.id),
            "seq": int(message.seq),
            "role": message.role,
            "content": message.content,
            "run_id": str(message.run_id),
            "created_at": _iso(message.created_at),
            "snapshot": None,
        }
        if message.role == "user":
            body["client_message_id"] = payload.get("client_message_id")
            body["reference_batch_id"] = payload.get("reference_batch_id")
        elif message.role == "assistant":
            raw_batch_id = payload.get("batch_id")
            if raw_batch_id:
                try:
                    batch = await batch_service.get_referenced_batch(
                        context,
                        str(raw_batch_id),
                        conversation_id=conversation_id,
                    )
                except Exception:  # noqa: BLE001 - never expose foreign/invalid batch
                    batch = None
                if batch is not None:
                    body["snapshot"] = _public_batch_snapshot(batch)
        messages.append(body)

    next_after_seq = int(rows[-1].seq) if rows else after_seq
    return JSONResponse(
        status_code=200,
        content={
            "conversation_id": str(rows[0].conversation_id) if rows else conversation_id,
            "messages": messages,
            "has_more": has_more,
            "next_after_seq": next_after_seq,
        },
        headers=_JSON_HEADERS,
    )


@router.post("/chat/stream")
async def chat_stream(payload: ChatRequest, request: Request):
    auth = await _authenticate(request)
    if isinstance(auth, JSONResponse):
        return auth
    components = _components(request)
    if components is None:
        return _chat_not_configured(request)
    turn_service, chat_manager, _batch_service = components
    context = _context(auth[1], request)

    try:
        claim = await turn_service.claim_turn(
            context,
            payload.conversation_id,
            client_message_id=payload.client_message_id,
            text=payload.text,
            reference_batch_id=payload.reference_batch_id,
        )
    except TurnError as exc:
        return _turn_error(request, exc)

    if claim.duplicate:
        if claim.status == "completed":
            content = {
                "conversation_id": str(claim.conversation_id),
                "run_id": str(claim.run_id),
                "status": "completed",
                "execution_version": int(claim.execution_version),
                "duplicate": True,
                "snapshot": public_completion_snapshot(claim.completion_snapshot),
            }
            return JSONResponse(
                status_code=200, content=content, headers=_JSON_HEADERS
            )
        if claim.status == "running":
            return JSONResponse(
                status_code=202,
                content={
                    "conversation_id": str(claim.conversation_id),
                    "run_id": str(claim.run_id),
                    "status": "running",
                    "duplicate": True,
                },
                headers={
                    **_JSON_HEADERS,
                    "Location": f"/api/v1/runs/{claim.run_id}",
                },
            )
        code = claim.error_code or (
            "RECONCILIATION_REQUIRED"
            if claim.status == "reconciling"
            else "TURN_EXECUTION_FAILED"
        )
        return error_response(
            request,
            status_code=409,
            code=code,
            message=turn_error_message(code),
            retryable=False,
        )

    stream = chat_manager.start(context, claim)
    return StreamingResponse(
        stream.iter_sse(),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.get("/runs/{run_id}")
async def get_run(run_id: str, request: Request) -> JSONResponse:
    auth = await _authenticate(request)
    if isinstance(auth, JSONResponse):
        return auth
    components = _components(request)
    if components is None:
        return _chat_not_configured(request)
    turn_service, _manager, _batch_service = components
    context = _context(auth[1], request)
    try:
        run = await turn_service.get_run(context, run_id)
    except TurnError as exc:
        return _turn_error(request, exc)
    return JSONResponse(
        status_code=200, content=_run_payload(run), headers=_JSON_HEADERS
    )
