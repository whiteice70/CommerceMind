"""Environment-driven settings for the backend.

Secret values use :class:`SecretStr` so repr/logging never exposes them.
Only non-sensitive switches are modeled in health responses.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url


class Settings(BaseSettings):
    app_name: str = "CommerceMind API"
    app_version: str = "2.6.1"
    app_env: str = "development"
    model_mode: str = "fixture"
    allow_paid_llm: bool = False

    jwt_signing_key: SecretStr = SecretStr("")
    jwt_issuer: str = "commercemind-api"
    jwt_audience: str = "commercemind-web"
    access_token_ttl_sec: int = 900
    refresh_token_ttl_sec: int = 2_592_000
    bcrypt_rounds: int = 12
    auth_allowed_origins: str = "http://127.0.0.1:8080,http://localhost:8080"
    auth_cookie_secure: bool = True
    auth_cookie_samesite: str = "lax"

    pg_host: str = "postgres"
    pg_port: int = 5432
    postgres_db: str = "commercemind"
    pg_user: str = "cm_app"
    pg_app_password: SecretStr = SecretStr("")
    pg_migrator_user: str = "cm_migrator"
    pg_migrator_password: SecretStr = SecretStr("")

    database_url: SecretStr | None = None
    alembic_database_url: SecretStr | None = None

    db_pool_size: int = 10
    db_max_overflow: int = 2
    db_pool_timeout_sec: float = 5.0
    db_health_timeout_sec: float = 2.0

    model_config = SettingsConfigDict(
        env_file=None,
        case_sensitive=False,
        extra="ignore",
    )

    def sqlalchemy_url(self) -> URL:
        """Runtime application connection URL (cm_app by default)."""
        if self.database_url is not None and self.database_url.get_secret_value():
            return make_url(self.database_url.get_secret_value())
        return URL.create(
            "postgresql+asyncpg",
            username=self.pg_user,
            password=self.pg_app_password.get_secret_value() or None,
            host=self.pg_host,
            port=self.pg_port,
            database=self.postgres_db,
        )

    def migration_url(self) -> URL:
        """Migration connection URL (cm_migrator by default)."""
        if self.alembic_database_url is not None and self.alembic_database_url.get_secret_value():
            return make_url(self.alembic_database_url.get_secret_value())
        return URL.create(
            "postgresql+asyncpg",
            username=self.pg_migrator_user,
            password=self.pg_migrator_password.get_secret_value() or None,
            host=self.pg_host,
            port=self.pg_port,
            database=self.postgres_db,
        )

    def allowed_origins(self) -> frozenset[str]:
        """Trusted browser origins for cookie-authenticated auth endpoints."""
        return frozenset(
            part.strip().rstrip("/")
            for part in self.auth_allowed_origins.split(",")
            if part.strip()
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
