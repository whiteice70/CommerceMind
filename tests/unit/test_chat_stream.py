from __future__ import annotations

import json

from app.services import (
    RequestConflictError,
    TurnExecutionError,
    format_sse,
    turn_error_message,
)
from app.services.chat_stream import safe_error_code


def test_format_sse_encodes_utf8_incremental_frames():
    frame = format_sse(
        event_id=3,
        event="products",
        data={"batch_id": "b-1", "items": [{"title": "甲店 P02 32GB"}]},
    )
    assert frame.endswith(b"\n\n")
    text = frame.decode("utf-8")
    lines = [line for line in text.splitlines() if line]
    assert lines[0] == "id: 3"
    assert lines[1] == "event: products"
    assert lines[2].startswith("data: ")
    payload = json.loads(lines[2][len("data: "):])
    assert payload["batch_id"] == "b-1"
    assert payload["items"][0]["title"] == "甲店 P02 32GB"
    # JSON newline escaping keeps a single data line per frame.
    multi = format_sse(event_id=4, event="message", data={"text": "第一行\n第二行"})
    multi_lines = [line for line in multi.decode("utf-8").splitlines() if line]
    assert len(multi_lines) == 3
    assert json.loads(multi_lines[2][6:])["text"] == "第一行\n第二行"


def test_turn_error_messages_hide_internal_details():
    assert turn_error_message("CLIENT_MESSAGE_CONFLICT") == "消息号已用于不同内容"
    assert turn_error_message("CONVERSATION_BUSY") == "当前会话正在处理中，请稍后重试"
    assert turn_error_message("TURN_EXECUTION_FAILED") == "导购执行暂时失败，请稍后重试"
    assert turn_error_message("UNKNOWN_CUSTOM") == "请求未完成"
    assert turn_error_message("TURN_SOMETHING") == "导购执行暂时失败，请稍后重试"


def test_safe_error_code_filters_untrusted_codes():
    assert safe_error_code(RequestConflictError("x")) == "CLIENT_MESSAGE_CONFLICT"
    assert safe_error_code(TurnExecutionError("x")) == "TURN_EXECUTION_FAILED"
    arbitrary = RuntimeError("secret")
    arbitrary.code = "bad code with </script>"  # type: ignore[attr-defined]
    assert safe_error_code(arbitrary) == "TURN_EXECUTION_FAILED"
    missing = RuntimeError("secret")
    assert safe_error_code(missing) == "TURN_EXECUTION_FAILED"
