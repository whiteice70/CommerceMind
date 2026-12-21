from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_live_without_external_dependencies(monkeypatch):
    monkeypatch.setenv("MODEL_MODE", "fixture")
    monkeypatch.setenv("ALLOW_PAID_LLM", "0")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_FALLBACK_API_KEY", raising=False)

    with TestClient(create_app()) as client:
        result = client.get("/health/live")

    assert result.status_code == 200
    assert result.json()["status"] == "ok"
    assert result.json() == {"status": "ok"}


def test_live_response_does_not_expose_environment_values(monkeypatch):
    sentinel = "unit-sentinel-value-must-not-leak-7f3a"
    monkeypatch.setenv("PG_ADMIN_PASSWORD", sentinel)
    monkeypatch.setenv("JWT_SIGNING_KEY", sentinel)
    monkeypatch.setenv("LLM_API_KEY", sentinel)

    with TestClient(create_app()) as client:
        result = client.get("/health/live")

    body = result.text
    assert result.status_code == 200
    assert sentinel not in body
    assert "password" not in body.lower()
    assert "secret" not in body.lower()
