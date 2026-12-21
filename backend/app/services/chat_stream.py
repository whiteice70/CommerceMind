"""Background turn execution and Server-Sent Events framing for chat.

A client disconnect must not corrupt or duplicate a turn: after T1 commits the
run, the graph/T2 work runs in an independent asyncio task. The HTTP response
is only a subscriber queue; dropping it leaves the task running so a refresh or
same-message-id resend observes the committed result.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from typing import Any

from app.iam.tenant import TenantContext
from app.services.turns import (
    CheckpointStateInvalidError,
    ConversationBusyError,
    ConversationNotFoundError,
    ExecutorNotStoppedError,
    LeaseNotExpiredError,
    ReconciliationRequiredError,
    RequestConflictError,
    TurnClaim,
    TurnError,
    TurnExecutionError,
    TurnInputError,
    TurnNotFoundError,
    TurnService,
    TurnVersionConflictError,
)

_TERMINAL_SENTINEL = object()

TURN_ERROR_MESSAGES: dict[str, str] = {
    "TURN_INPUT_INVALID": "请求内容不合法",
    "CONVERSATION_NOT_FOUND": "会话不存在或不可见",
    "RUN_NOT_FOUND": "运行记录不存在或不可见",
    "CLIENT_MESSAGE_CONFLICT": "消息号已用于不同内容",
    "CONVERSATION_BUSY": "当前会话正在处理中，请稍后重试",
    "LEASE_NOT_EXPIRED": "当前执行租约尚未过期",
    "EXECUTOR_STILL_ACTIVE": "原执行者尚未停止",
    "TURN_VERSION_CONFLICT": "执行版本已变化，请刷新后查看最新状态",
    "RECONCILIATION_REQUIRED": "运行状态待对账，请稍后查看",
    "CHECKPOINT_STATE_INVALID": "运行状态校验失败",
    "TURN_EXECUTION_FAILED": "导购执行暂时失败，请稍后重试",
}

_TERMINAL_CODE_PATTERN = re.compile(r"^[A-Z0-9_]{1,64}$")


def turn_error_message(code: str) -> str:
    return TURN_ERROR_MESSAGES.get(code, "请求未完成" if not code.startswith("TURN_") else "导购执行暂时失败，请稍后重试")


def safe_error_code(error: BaseException) -> str:
    code = getattr(error, "code", "TURN_EXECUTION_FAILED")
    if isinstance(code, str) and _TERMINAL_CODE_PATTERN.fullmatch(code):
        return code
    return "TURN_EXECUTION_FAILED"


def format_sse(*, event_id: int, event: str, data: dict[str, Any]) -> bytes:
    """Encode one SSE event. JSON escapes newlines so data stays one line."""
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    frame = f"id: {event_id}\nevent: {event}\ndata: {payload}\n\n"
    return frame.encode("utf-8")


class ChatTurnStream:
    """One accepted turn: background execution plus an ordered event queue."""

    def __init__(
        self,
        *,
        context: TenantContext,
        claim: TurnClaim,
        service: TurnService,
    ) -> None:
        self.context = context
        self.claim = claim
        self.run_id = claim.run_id
        self.conversation_id = claim.conversation_id
        self._service = service
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._next_event_id = 0
        self._closed = False
        self.task = asyncio.create_task(
            self._run(), name=f"cm-chat-{claim.run_id}"
        )

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        if self._closed:
            return
        self._next_event_id += 1
        self._queue.put_nowait((self._next_event_id, event, data))

    async def _run(self) -> None:
        request_id = self.context.request_id or ""
        run_id = str(self.claim.run_id)
        conversation_id = str(self.claim.conversation_id)
        try:
            self._emit(
                "start",
                {"run_id": run_id, "conversation_id": conversation_id},
            )
            self._emit("status", {"stage": "checking_products"})

            checkpoint = await self._service.advance_graph(self.context, self.claim)
            result = await self._service.complete_turn(
                self.context, self.claim, checkpoint
            )
            reply = result.reply or {}
            message_id = reply.get("message_id")
            message_seq = reply.get("message_seq")
            reply_text = str(reply.get("reply_text") or "")
            batch_id = reply.get("batch_id")
            degraded = bool(reply.get("degraded", False))

            if degraded:
                self._emit("status", {"stage": "degraded"})

            text_event = "question"
            if batch_id or not (
                reply_text.endswith(("？", "?")) or "请" in reply_text
            ):
                text_event = "message"
            self._emit(
                text_event,
                {
                    "run_id": run_id,
                    "conversation_id": conversation_id,
                    "message_id": message_id,
                    "message_seq": message_seq,
                    "text": reply_text,
                    "degraded": degraded,
                },
            )
            if batch_id:
                self._emit(
                    "products",
                    {
                        "run_id": run_id,
                        "conversation_id": conversation_id,
                        "message_id": message_id,
                        "message_seq": message_seq,
                        "batch_id": batch_id,
                        "goal_id": reply.get("goal_id"),
                        "items": list(reply.get("batch_items") or []),
                        "degraded": degraded,
                    },
                )
            self._emit(
                "done",
                {
                    "run_id": run_id,
                    "conversation_id": conversation_id,
                    "status": "completed",
                    "message_id": message_id,
                    "message_seq": message_seq,
                    "batch_id": batch_id,
                    "degraded": degraded,
                },
            )
        except asyncio.CancelledError:
            raise
        except TurnError as exc:
            code = safe_error_code(exc)
            self._emit(
                "error",
                {
                    "code": code,
                    "message": turn_error_message(code),
                    "request_id": request_id,
                    "retryable": int(getattr(exc, "http_status", 503)) >= 500,
                },
            )
        except Exception:  # noqa: BLE001 - never expose internal exception text
            self._emit(
                "error",
                {
                    "code": "TURN_EXECUTION_FAILED",
                    "message": turn_error_message("TURN_EXECUTION_FAILED"),
                    "request_id": request_id,
                    "retryable": True,
                },
            )
        finally:
            self._closed = True
            self._queue.put_nowait(_TERMINAL_SENTINEL)

    async def iter_sse(self) -> AsyncIterator[bytes]:
        """Yield encoded frames. Closing this iterator never cancels the task."""
        try:
            while True:
                item = await self._queue.get()
                if item is _TERMINAL_SENTINEL:
                    break
                event_id, event, data = item
                yield format_sse(event_id=event_id, event=event, data=data)
        finally:
            # Detach only the subscriber; _run continues independently.
            pass

    async def aclose(self) -> None:
        self._closed = True
        if not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass


class ChatStreamManager:
    """Track detached chat tasks so shutdown can cancel them cleanly."""

    def __init__(self, service: TurnService) -> None:
        self.service = service
        self._streams: set[ChatTurnStream] = set()

    def start(self, context: TenantContext, claim: TurnClaim) -> ChatTurnStream:
        stream = ChatTurnStream(context=context, claim=claim, service=self.service)
        self._streams.add(stream)
        stream.task.add_done_callback(lambda _task: self._streams.discard(stream))
        return stream

    async def aclose(self) -> None:
        streams = list(self._streams)
        self._streams.clear()
        for stream in streams:
            await stream.aclose()
