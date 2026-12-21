"""FastAPI application factory for CommerceMind V2.6.1."""
from __future__ import annotations

import re
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.auth import router as auth_router
from app.api.errors import install_error_handlers
from app.core.config import Settings, get_settings
from app.iam import (
    AuthService,
    CsrfTokenService,
    JwtTokenService,
    TokenConfigurationError,
)
from app.infrastructure.db import (
    check_database_ready,
    create_db_engine,
    create_session_factory,
)

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the API application without connecting to external services."""
    active_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine = create_db_engine(active_settings)
        session_factory = create_session_factory(engine)
        app.state.db_engine = engine
        app.state.db_session_factory = session_factory
        app.state.settings = active_settings
        app.state.auth_service = None
        app.state.csrf_service = None
        app.state.token_service = None
        try:
            token_service = JwtTokenService.from_settings(active_settings)
            csrf_service = CsrfTokenService(active_settings.jwt_signing_key)
            app.state.token_service = token_service
            app.state.csrf_service = csrf_service
            app.state.auth_service = AuthService(
                session_factory=session_factory,
                token_service=token_service,
                refresh_ttl_seconds=active_settings.refresh_token_ttl_sec,
                password_rounds=active_settings.bcrypt_rounds,
            )
        except TokenConfigurationError:
            # Health/live stays available; auth endpoints return 503 until configured.
            app.state.auth_service = None
            app.state.csrf_service = None
            app.state.token_service = None
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(
        title=active_settings.app_name,
        version=active_settings.app_version,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        request_id = (
            incoming if _REQUEST_ID_PATTERN.fullmatch(incoming) else uuid4().hex
        )
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        if request.url.path == "/api/v1/auth" or request.url.path.startswith(
            "/api/v1/auth/"
        ):
            response.headers["Cache-Control"] = "no-store"
        return response

    install_error_handlers(app)
    app.include_router(auth_router)

    @app.get("/health/live", tags=["health"])
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready", tags=["health"])
    async def ready(request: Request) -> JSONResponse:
        engine = getattr(request.app.state, "db_engine", None)
        if engine is not None and await check_database_ready(
            engine, active_settings.db_health_timeout_sec
        ):
            return JSONResponse(status_code=200, content={"status": "ready"})
        return JSONResponse(status_code=503, content={"status": "not_ready"})

    return app
