"""Authentication HTTP endpoints: login, refresh, store switch, logout, session."""
from __future__ import annotations

import hmac
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.api.errors import error_response
from app.core.config import Settings
from app.iam import (
    AccessTokenExpiredError,
    AccessTokenRevokedError,
    AuthError,
    AuthService,
    AuthenticatedSession,
    CsrfTokenService,
    InvalidAccessTokenError,
    IssuedTokens,
    MembershipUnavailableError,
    TenantMembership,
    TokenError,
    UserCredential,
    permissions_for,
)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

REFRESH_COOKIE = "cm_refresh"
CSRF_COOKIE = "cm_csrf"
CSRF_HEADER = "X-CSRF-Token"
REFRESH_COOKIE_PATH = "/api/v1/auth"


class LoginRequest(BaseModel):
    email: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=256)
    tenant_id: UUID | None = None


class SwitchRequest(BaseModel):
    tenant_id: UUID


def _components(request: Request) -> tuple[AuthService, CsrfTokenService] | None:
    auth_service = getattr(request.app.state, "auth_service", None)
    csrf_service = getattr(request.app.state, "csrf_service", None)
    if auth_service is None or csrf_service is None:
        return None
    return auth_service, csrf_service


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _not_configured(request: Request) -> JSONResponse:
    return error_response(
        request,
        status_code=503,
        code="AUTH_NOT_CONFIGURED",
        message="认证服务尚未配置",
        retryable=False,
    )


def _user_payload(user: UserCredential) -> dict[str, str]:
    return {
        "id": str(user.user_id),
        "email": user.email,
        "display_name": user.display_name,
    }


def _store_payload(membership: TenantMembership) -> dict[str, str]:
    return {
        "tenant_id": str(membership.tenant_id),
        "slug": membership.tenant_slug,
        "name": membership.tenant_name,
        "role": membership.role.value,
    }


def _is_active_membership(membership: TenantMembership) -> bool:
    return (
        membership.user_status == "active"
        and membership.tenant_status == "active"
    )


def _login_payload(
    *,
    user: UserCredential,
    stores: list[TenantMembership],
    active: TenantMembership,
    tokens: IssuedTokens,
    csrf_token: str,
) -> dict[str, Any]:
    return {
        "token_type": "bearer",
        "access_token": tokens.access_token,
        "expires_in": tokens.expires_in,
        "session_version": tokens.session_version,
        "csrf_token": csrf_token,
        "user": _user_payload(user),
        "active_tenant": _store_payload(active),
        "stores": [_store_payload(item) for item in stores],
    }


def _tokens_payload(
    *,
    user_id: UUID,
    stores: list[TenantMembership],
    active: TenantMembership,
    tokens: IssuedTokens,
    csrf_token: str,
) -> dict[str, Any]:
    return {
        "token_type": "bearer",
        "access_token": tokens.access_token,
        "expires_in": tokens.expires_in,
        "session_version": tokens.session_version,
        "csrf_token": csrf_token,
        "user_id": str(user_id),
        "active_tenant": _store_payload(active),
        "stores": [_store_payload(item) for item in stores],
    }


def _samesite(settings: Settings) -> str:
    value = settings.auth_cookie_samesite.strip().lower()
    return value if value in ("lax", "strict", "none") else "lax"


def _set_auth_cookies(
    response: JSONResponse,
    *,
    settings: Settings,
    refresh_token: str,
    csrf_token: str,
) -> None:
    samesite = _samesite(settings)
    response.set_cookie(
        key=REFRESH_COOKIE,
        value=refresh_token,
        max_age=settings.refresh_token_ttl_sec,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite=samesite,
        path=REFRESH_COOKIE_PATH,
    )
    response.set_cookie(
        key=CSRF_COOKIE,
        value=csrf_token,
        max_age=settings.refresh_token_ttl_sec,
        httponly=False,
        secure=settings.auth_cookie_secure,
        samesite=samesite,
        path="/",
    )


def _clear_auth_cookies(response: JSONResponse, *, settings: Settings) -> None:
    samesite = _samesite(settings)
    response.delete_cookie(
        key=REFRESH_COOKIE,
        path=REFRESH_COOKIE_PATH,
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite=samesite,
    )
    response.delete_cookie(
        key=CSRF_COOKIE,
        path="/",
        secure=settings.auth_cookie_secure,
        httponly=False,
        samesite=samesite,
    )


def _origin_allowed(request: Request, settings: Settings) -> bool:
    allowed = settings.allowed_origins()
    origin = request.headers.get("origin")
    if origin:
        return origin.rstrip("/") in allowed
    referer = request.headers.get("referer")
    if referer:
        parts = urlsplit(referer)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}" in allowed
    return False


def _csrf_ok(
    request: Request, csrf_service: CsrfTokenService, refresh_token: str
) -> bool:
    header = request.headers.get(CSRF_HEADER)
    cookie = request.cookies.get(CSRF_COOKIE)
    if not header or not cookie or not hmac.compare_digest(header, cookie):
        return False
    return csrf_service.verify(refresh_token, header)


def _bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


_AUTH_ERROR_STATUS: dict[str, int] = {
    "INVALID_CREDENTIALS": 401,
    "INVALID_ACCESS_TOKEN": 401,
    "ACCESS_TOKEN_EXPIRED": 401,
    "ACCESS_TOKEN_REVOKED": 401,
    "INVALID_REFRESH_TOKEN": 401,
    "REFRESH_TOKEN_EXPIRED": 401,
    "REFRESH_TOKEN_REPLAY": 401,
    "MEMBERSHIP_UNAVAILABLE": 403,
}

_AUTH_ERROR_MESSAGES: dict[str, str] = {
    "INVALID_CREDENTIALS": "邮箱或密码不正确",
    "INVALID_ACCESS_TOKEN": "访问凭证无效，请重新登录",
    "ACCESS_TOKEN_EXPIRED": "访问凭证已过期，请刷新后重试",
    "ACCESS_TOKEN_REVOKED": "登录状态已失效，请重新登录",
    "INVALID_REFRESH_TOKEN": "登录状态已失效，请重新登录",
    "REFRESH_TOKEN_EXPIRED": "登录已过期，请重新登录",
    "REFRESH_TOKEN_REPLAY": "刷新凭证已失效，请重新登录",
    "MEMBERSHIP_UNAVAILABLE": "当前店铺不可用",
}


def _auth_error(
    request: Request,
    exc: AuthError | TokenError,
    *,
    clear_cookies: bool = False,
) -> JSONResponse:
    code = getattr(exc, "code", "AUTHENTICATION_FAILED")
    status_code = _AUTH_ERROR_STATUS.get(code, 401)
    message = _AUTH_ERROR_MESSAGES.get(code, "认证失败，请重新登录")
    response = error_response(
        request,
        status_code=status_code,
        code=code,
        message=message,
        retryable=False,
    )
    if clear_cookies:
        _clear_auth_cookies(response, settings=_settings(request))
    return response


async def _active_store_context(
    auth_service: AuthService, *, user_id: UUID, tenant_id: UUID
) -> tuple[TenantMembership | None, list[TenantMembership]]:
    memberships = await auth_service.list_memberships(user_id)
    active_stores = [
        item for item in memberships if _is_active_membership(item)
    ]
    active = next(
        (item for item in active_stores if item.tenant_id == tenant_id), None
    )
    return active, active_stores


@router.post("/login")
async def login(payload: LoginRequest, request: Request) -> JSONResponse:
    components = _components(request)
    if components is None:
        return _not_configured(request)
    auth_service, csrf_service = components
    settings = _settings(request)

    credential = await auth_service.authenticate(
        email=payload.email, password=payload.password
    )
    if credential is None:
        return error_response(
            request,
            status_code=401,
            code="INVALID_CREDENTIALS",
            message="邮箱或密码不正确",
            retryable=False,
        )

    memberships = await auth_service.list_memberships(credential.user_id)
    active_stores = [
        item for item in memberships if _is_active_membership(item)
    ]
    if not active_stores:
        return error_response(
            request,
            status_code=403,
            code="MEMBERSHIP_UNAVAILABLE",
            message="当前没有可用店铺",
            retryable=False,
        )

    selected: TenantMembership | None = None
    if payload.tenant_id is not None:
        selected = next(
            (item for item in active_stores if item.tenant_id == payload.tenant_id),
            None,
        )
        if selected is None:
            return error_response(
                request,
                status_code=403,
                code="MEMBERSHIP_UNAVAILABLE",
                message="当前店铺不可用",
                retryable=False,
            )
    elif len(active_stores) == 1:
        selected = active_stores[0]
    else:
        return JSONResponse(
            status_code=200,
            content={
                "requires_store_selection": True,
                "user": _user_payload(credential),
                "stores": [_store_payload(item) for item in active_stores],
            },
        )

    try:
        tokens = await auth_service.create_session(
            user_id=credential.user_id, tenant_id=selected.tenant_id
        )
    except AuthError as exc:
        return _auth_error(request, exc)

    csrf_token = csrf_service.issue_for_refresh_token(tokens.refresh_token)
    response = JSONResponse(
        status_code=200,
        content=_login_payload(
            user=credential,
            stores=active_stores,
            active=selected,
            tokens=tokens,
            csrf_token=csrf_token,
        ),
    )
    _set_auth_cookies(
        response,
        settings=settings,
        refresh_token=tokens.refresh_token,
        csrf_token=csrf_token,
    )
    return response


@router.post("/refresh")
async def refresh(request: Request) -> JSONResponse:
    components = _components(request)
    if components is None:
        return _not_configured(request)
    auth_service, csrf_service = components
    settings = _settings(request)

    refresh_token = request.cookies.get(REFRESH_COOKIE)
    if not refresh_token:
        return error_response(
            request,
            status_code=401,
            code="INVALID_REFRESH_TOKEN",
            message="登录状态已失效，请重新登录",
            retryable=False,
        )
    if not _origin_allowed(request, settings):
        return error_response(
            request,
            status_code=403,
            code="ORIGIN_NOT_ALLOWED",
            message="请求来源不被允许",
            retryable=False,
        )
    if not _csrf_ok(request, csrf_service, refresh_token):
        return error_response(
            request,
            status_code=403,
            code="CSRF_INVALID",
            message="CSRF 校验失败",
            retryable=False,
        )

    try:
        tokens = await auth_service.refresh(refresh_token)
    except AuthError as exc:
        return _auth_error(request, exc, clear_cookies=True)

    active, stores = await _active_store_context(
        auth_service, user_id=tokens.user_id, tenant_id=tokens.tenant_id
    )
    if active is None:
        response = error_response(
            request,
            status_code=403,
            code="MEMBERSHIP_UNAVAILABLE",
            message="当前店铺不可用",
            retryable=False,
        )
        _clear_auth_cookies(response, settings=settings)
        return response

    csrf_token = csrf_service.issue_for_refresh_token(tokens.refresh_token)
    response = JSONResponse(
        status_code=200,
        content=_tokens_payload(
            user_id=tokens.user_id,
            stores=stores,
            active=active,
            tokens=tokens,
            csrf_token=csrf_token,
        ),
    )
    _set_auth_cookies(
        response,
        settings=settings,
        refresh_token=tokens.refresh_token,
        csrf_token=csrf_token,
    )
    return response


@router.post("/switch")
async def switch_tenant(payload: SwitchRequest, request: Request) -> JSONResponse:
    components = _components(request)
    if components is None:
        return _not_configured(request)
    auth_service, csrf_service = components
    settings = _settings(request)

    token = _bearer_token(request)
    if token is None:
        return error_response(
            request,
            status_code=401,
            code="AUTHENTICATION_REQUIRED",
            message="请先登录",
            retryable=False,
        )
    try:
        current = await auth_service.validate_access_token(token)
    except (AuthError, TokenError) as exc:
        return _auth_error(request, exc)

    if not _origin_allowed(request, settings):
        return error_response(
            request,
            status_code=403,
            code="ORIGIN_NOT_ALLOWED",
            message="请求来源不被允许",
            retryable=False,
        )
    refresh_token = request.cookies.get(REFRESH_COOKIE)
    if not refresh_token:
        return error_response(
            request,
            status_code=401,
            code="INVALID_REFRESH_TOKEN",
            message="登录状态已失效，请重新登录",
            retryable=False,
        )
    if not _csrf_ok(request, csrf_service, refresh_token):
        return error_response(
            request,
            status_code=403,
            code="CSRF_INVALID",
            message="CSRF 校验失败",
            retryable=False,
        )

    try:
        tokens = await auth_service.switch_tenant(
            session_id=current.session_id,
            user_id=current.user_id,
            tenant_id=payload.tenant_id,
            current_session_version=current.session_version,
        )
    except (AuthError, TokenError) as exc:
        return _auth_error(request, exc)

    active, stores = await _active_store_context(
        auth_service, user_id=tokens.user_id, tenant_id=tokens.tenant_id
    )
    if active is None:
        return error_response(
            request,
            status_code=403,
            code="MEMBERSHIP_UNAVAILABLE",
            message="当前店铺不可用",
            retryable=False,
        )

    csrf_token = csrf_service.issue_for_refresh_token(tokens.refresh_token)
    response = JSONResponse(
        status_code=200,
        content=_tokens_payload(
            user_id=tokens.user_id,
            stores=stores,
            active=active,
            tokens=tokens,
            csrf_token=csrf_token,
        ),
    )
    _set_auth_cookies(
        response,
        settings=settings,
        refresh_token=tokens.refresh_token,
        csrf_token=csrf_token,
    )
    return response


@router.post("/logout")
async def logout(request: Request) -> JSONResponse:
    components = _components(request)
    if components is None:
        return _not_configured(request)
    auth_service, csrf_service = components
    settings = _settings(request)

    refresh_token = request.cookies.get(REFRESH_COOKIE)
    if not refresh_token:
        response = JSONResponse(status_code=200, content={"logged_out": False})
        _clear_auth_cookies(response, settings=settings)
        return response
    if not _origin_allowed(request, settings):
        return error_response(
            request,
            status_code=403,
            code="ORIGIN_NOT_ALLOWED",
            message="请求来源不被允许",
            retryable=False,
        )
    if not _csrf_ok(request, csrf_service, refresh_token):
        return error_response(
            request,
            status_code=403,
            code="CSRF_INVALID",
            message="CSRF 校验失败",
            retryable=False,
        )
    revoked = await auth_service.logout(refresh_token)
    response = JSONResponse(status_code=200, content={"logged_out": revoked})
    _clear_auth_cookies(response, settings=settings)
    return response


@router.get("/session")
async def get_session(request: Request) -> JSONResponse:
    components = _components(request)
    if components is None:
        return _not_configured(request)
    auth_service, _csrf_service = components

    token = _bearer_token(request)
    if token is None:
        return error_response(
            request,
            status_code=401,
            code="AUTHENTICATION_REQUIRED",
            message="请先登录",
            retryable=False,
        )
    try:
        current: AuthenticatedSession = await auth_service.validate_access_token(token)
    except (AuthError, TokenError) as exc:
        return _auth_error(request, exc)

    active, stores = await _active_store_context(
        auth_service, user_id=current.user_id, tenant_id=current.tenant_id
    )
    if active is None:
        return error_response(
            request,
            status_code=401,
            code="ACCESS_TOKEN_REVOKED",
            message="登录状态已失效，请重新登录",
            retryable=False,
        )
    return JSONResponse(
        status_code=200,
        content={
            "user_id": str(current.user_id),
            "session_id": str(current.session_id),
            "session_version": current.session_version,
            "role": current.role.value,
            "active_tenant": _store_payload(active),
            "stores": [_store_payload(item) for item in stores],
            "permissions": sorted(
                permission.value for permission in permissions_for(current.role)
            ),
            "expires_at": current.expires_at.isoformat(),
            "request_id": request.state.request_id,
        },
    )
