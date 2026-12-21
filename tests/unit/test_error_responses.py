from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.errors import install_error_handlers
from app.core.config import get_settings
from app.main import create_app


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_unknown_route_uses_uniform_envelope_and_preserves_request_id():
    with TestClient(create_app()) as client:
        response = client.get(
            "/api/v1/does-not-exist",
            headers={"X-Request-ID": "req-client-404"},
        )
    assert response.status_code == 404
    assert response.headers["x-request-id"] == "req-client-404"
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "error": {
            "code": "NOT_FOUND",
            "message": "请求的资源不存在",
            "request_id": "req-client-404",
            "retryable": False,
        }
    }
    assert "detail" not in response.json()


def test_method_not_allowed_keeps_allow_header_and_uniform_envelope():
    with TestClient(create_app()) as client:
        response = client.get("/api/v1/auth/login")
    assert response.status_code == 405
    assert "POST" in response.headers.get("allow", "")
    body = response.json()
    assert body["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert body["error"]["message"] == "请求方法不被允许"
    assert body["error"]["retryable"] is False
    assert body["error"]["request_id"] == response.headers["x-request-id"]
    assert response.headers["cache-control"] == "no-store"


def test_invalid_request_id_is_not_echoed_and_validation_error_is_safe():
    with TestClient(create_app()) as client:
        response = client.post(
            "/api/v1/auth/login",
            json={"email": ["not-a-string"], "password": "unit-secret-value"},
            headers={"X-Request-ID": "bad/request id"},
        )
    assert response.status_code == 422
    request_id = response.json()["error"]["request_id"]
    assert request_id == response.headers["x-request-id"]
    assert re.fullmatch(r"[0-9a-f]{32}", request_id)
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "unit-secret-value" not in response.text
    assert "bad/request id" not in response.text


def _error_probe_app() -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/probe/boom")
    async def boom():
        raise RuntimeError("internal path /srv/secret.py token=unit-sentinel-91")

    @app.get("/probe/teapot")
    async def teapot():
        from fastapi import HTTPException

        raise HTTPException(status_code=418, detail="private detail must not leak")

    return app


def test_unhandled_exception_returns_sanitized_500_with_request_id():
    app = _error_probe_app()
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(
            "/probe/boom", headers={"X-Request-ID": "req-boom-500"}
        )
    assert response.status_code == 500
    assert response.headers["x-request-id"] == "req-boom-500"
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "error": {
            "code": "INTERNAL_ERROR",
            "message": "服务暂时不可用，请稍后重试",
            "request_id": "req-boom-500",
            "retryable": True,
        }
    }
    assert "unit-sentinel" not in response.text
    assert "/srv/secret" not in response.text


def test_other_http_exception_detail_is_not_forwarded():
    app = _error_probe_app()
    with TestClient(app) as client:
        response = client.get("/probe/teapot")
    assert response.status_code == 418
    body = response.json()
    assert body["error"]["code"] == "HTTP_418"
    assert body["error"]["message"] == "请求未完成"
    assert body["error"]["retryable"] is False
    assert "private detail" not in response.text
