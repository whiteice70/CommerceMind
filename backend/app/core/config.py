"""Minimal environment-driven settings for the backend.

Only non-sensitive switches are modeled here. Secret environment variables
remain outside the settings object and are never included in health output.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "CommerceMind API"
    app_version: str = "2.6.1"
    app_env: str = "development"
    model_mode: str = "fixture"
    allow_paid_llm: bool = False

    model_config = SettingsConfigDict(
        env_file=None,
        case_sensitive=False,
        extra="ignore",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
