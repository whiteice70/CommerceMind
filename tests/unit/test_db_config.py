from __future__ import annotations

import pytest

from app.core.config import Settings

_ENV_KEYS = [
    "DATABASE_URL",
    "ALEMBIC_DATABASE_URL",
    "PG_HOST",
    "PG_PORT",
    "POSTGRES_DB",
    "PG_USER",
    "PG_APP_PASSWORD",
    "PG_MIGRATOR_USER",
    "PG_MIGRATOR_PASSWORD",
]


@pytest.fixture(autouse=True)
def _clean_db_env(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_runtime_url_from_pg_components_and_secret_masked(monkeypatch):
    monkeypatch.setenv("PG_HOST", "db.test.invalid")
    monkeypatch.setenv("PG_PORT", "5433")
    monkeypatch.setenv("POSTGRES_DB", "cm_unit")
    monkeypatch.setenv("PG_USER", "cm_app")
    monkeypatch.setenv("PG_APP_PASSWORD", "unit-secret-value-123456")

    settings = Settings()
    url = settings.sqlalchemy_url()

    assert url.drivername == "postgresql+asyncpg"
    assert url.host == "db.test.invalid"
    assert url.port == 5433
    assert url.database == "cm_unit"
    assert url.username == "cm_app"
    assert url.password == "unit-secret-value-123456"
    assert "unit-secret-value-123456" not in repr(settings)
    assert "unit-secret-value-123456" not in str(settings)


def test_database_url_override_takes_precedence(monkeypatch):
    monkeypatch.setenv("PG_HOST", "ignored-host")
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://cm_app:override-secret@127.0.0.1:15432/override_db",
    )

    url = Settings().sqlalchemy_url()

    assert url.host == "127.0.0.1"
    assert url.port == 15432
    assert url.database == "override_db"
    assert url.username == "cm_app"


def test_migration_url_uses_migrator_role_and_alembic_override(monkeypatch):
    monkeypatch.setenv("PG_HOST", "127.0.0.1")
    monkeypatch.setenv("PG_PORT", "15432")
    monkeypatch.setenv("POSTGRES_DB", "cm_mig")
    monkeypatch.setenv("PG_MIGRATOR_USER", "cm_migrator_custom")
    monkeypatch.setenv("PG_MIGRATOR_PASSWORD", "migration-secret-123456")

    settings = Settings()
    url = settings.migration_url()
    assert url.username == "cm_migrator_custom"
    assert url.database == "cm_mig"
    assert url.password == "migration-secret-123456"

    monkeypatch.setenv(
        "ALEMBIC_DATABASE_URL",
        "postgresql+asyncpg://mig:migpw@127.0.0.1:15433/alembic_db",
    )
    override_url = Settings().migration_url()
    assert override_url.host == "127.0.0.1"
    assert override_url.port == 15433
    assert override_url.database == "alembic_db"
    assert override_url.username == "mig"
