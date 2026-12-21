from __future__ import annotations

import socket

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_live_200_and_ready_503_when_database_unreachable(monkeypatch):
    closed_port = _free_port()
    monkeypatch.setenv(
        "DATABASE_URL",
        f"postgresql+asyncpg://cm_app:unit-test-password@127.0.0.1:{closed_port}/commercemind",
    )
    monkeypatch.delenv("ALEMBIC_DATABASE_URL", raising=False)
    get_settings.cache_clear()

    with TestClient(create_app()) as client:
        live = client.get("/health/live")
        ready = client.get("/health/ready")

    assert live.status_code == 200
    assert live.json() == {"status": "ok"}
    assert ready.status_code == 503
    assert ready.json() == {"status": "not_ready"}
