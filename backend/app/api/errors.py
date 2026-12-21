"""Uniform redacted API error envelope with request_id."""
from __future__ import annotations

import logging
import re
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)
REQUEST_ID_HEADER = "X-Request-ID"
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_HTTP_ERRORS: dict[int, tuple[str, str]] = {
    400: ("BAD_REQUEST", "请求不合法"),
    401: ("AUTHENTICATION_REQUIRED", "请先登录"),
    403: ("FORBIDDEN", "没有权限执行该操作"),
    404: ("NOT_FOUND", "请求的资源不存在"),
    405: ("METHOD_NOT_ALLOWED", "请求方法不被允许"),
    409: ("CONFLICT", "操作冲突，请刷新后重试"),
    410: ("GONE", "资源已过期"),
    413: ("PAYLOAD_TOO_LARGE", "请求内容过大"),
    415: ("UNSUPPORTED_MEDIA_TYPE", "不支持的请求格式"),
    422: ("VALIDATION_ERROR", "请求内容不合法"),
    429: ("RATE_LIMITED", "请求过于频繁，请稍后重试"),
    500: ("INTERNAL_ERROR", "服务暂时不可用，请稍后重试"),
    502: ("BAD_GATEWAY", "服务暂时不可用，请稍后重试"),
    503: ("DEPENDENCY_UNAVAILABLE", "服务暂时不可用，请稍后重试"),
    504: ("GATEWAY_TIMEOUT", "请求超时，请稍后重试"),
}
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})


def ensure_request_id(request: Request) -> str:
    existing = getattr(request.state, "request_id", None)
    if isinstance(existing, str) and existing:
        return existing
    incoming = request.headers.get("x-request-id", "")
    request_id = incoming if _REQUEST_ID_PATTERN.fullmatch(incoming) else uuid4().hex
    request.state.request_id = request_id
    return request_id


def error_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    message: str,
    retryable: bool = False,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    request_id = ensure_request_id(request)
    response_headers: dict[str, str] = {
        "X-Request-ID": request_id,
        "Cache-Control": "no-store",
    }
    if status_code == 401:
        response_headers["WWW-Authenticate"] = "Bearer"
    if headers:
        response_headers.update(headers)
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "request_id": request_id,
                "retryable": retryable,
            }
        },
        headers=response_headers,
    )


def _safe_http_headers(exc: StarletteHTTPException) -> dict[str, str]:
    allowed: dict[str, str] = {}
    for key, value in (exc.headers or {}).items():
        if str(key).lower() in {"allow", "www-authenticate", "retry-after"}:
            allowed[str(key)] = str(value)
    return allowed


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return error_response(
            request,
            status_code=422,
            code="VALIDATION_ERROR",
            message="请求内容不合法",
            retryable=False,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        status = int(exc.status_code)
        code, message = _HTTP_ERRORS.get(
            status, (f"HTTP_{status}", "请求未完成")
        )
        return error_response(
            request,
            status_code=status,
            code=code,
            message=message,
            retryable=status in _RETRYABLE_STATUSES,
            headers=_safe_http_headers(exc),
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        request_id = ensure_request_id(request)
        # Log only the request id and exception type; never payloads or secret values.
        logger.error(
            "unhandled API error request_id=%s error_type=%s",
            request_id,
            type(exc).__name__,
        )
        return error_response(
            request,
            status_code=500,
            code="INTERNAL_ERROR",
            message="服务暂时不可用，请稍后重试",
            retryable=True,
        )
