"""FastAPI application factory for CommerceMind V2.6.1."""
from __future__ import annotations

from fastapi import FastAPI

from app.core.config import get_settings


def create_app() -> FastAPI:
    """Build the API application without opening external connections."""
    settings = get_settings()
    app = FastAPI(title=settings.app_name, version=settings.app_version)

    @app.get("/health/live", tags=["health"])
    def live() -> dict[str, str]:
        return {"status": "ok"}

    return app
