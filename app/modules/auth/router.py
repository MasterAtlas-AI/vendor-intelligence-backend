import uuid
from typing import Annotated

from fastapi import APIRouter, Header, Request, Response, status
from pydantic import BaseModel

from app.api.deps import AuthServiceDep, ContainerDep, PrincipalDep
from app.core.config import Settings
from app.core.exceptions import Forbidden, Unauthenticated
from app.domain.permissions import P
from app.modules.auth.schemas import (
    AcceptInviteRequest,
    AppRefreshRequest,
    AppTokenResponse,
    CurrentUser,
    LoginRequest,
    PasswordChangeRequest,
    PasswordForgotRequest,
    PasswordResetRequest,
    TokenResponse,
)
from app.modules.auth.service import IssuedTokens

router = APIRouter(prefix="/auth", tags=["auth"])


def _set_refresh_cookie(response: Response, settings: Settings, token: str) -> None:
    response.set_cookie(
        settings.refresh_cookie_name,
        token,
        max_age=settings.refresh_token_ttl_days * 86400,
        httponly=True,
        secure=settings.refresh_cookie_secure,
        samesite=settings.refresh_cookie_samesite,
        path=settings.refresh_cookie_path,
        domain=settings.refresh_cookie_domain,
    )


def _clear_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        settings.refresh_cookie_name,
        path=settings.refresh_cookie_path,
        domain=settings.refresh_cookie_domain,
        secure=settings.refresh_cookie_secure,
        httponly=True,
        samesite=settings.refresh_cookie_samesite,
    )


def _token_response(response: Response, settings: Settings, issued: IssuedTokens) -> TokenResponse:
    _set_refresh_cookie(response, settings, issued.refresh_token)
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(access_token=issued.access_token, expires_in=issued.expires_in, user=issued.user)


def _client(request: Request) -> tuple[str | None, str | None]:
    return (request.client.host if request.client else None), request.headers.get("user-agent")


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest, request: Request, response: Response, auth: AuthServiceDep, c: ContainerDep
) -> TokenResponse:
    ip, ua = _client(request)
    issued = await auth.login(body.email, body.password, ip=ip, user_agent=ua)
    return _token_response(response, c.settings, issued)


# ------------------------------------------------------------------ sign-in through an app (SPE-Valvesheet)
# The app identifies itself with its API key; each of its users then signs in with their own email and password, and
# the app calls with that user's bearer token, so the user's own roles apply. Tokens travel in the body (the app is on
# another site: this server's refresh cookie would not reach it).

AppKey = Annotated[str | None, Header(alias="X-API-Key")]


async def _app_tenant(auth: AuthServiceDep, request: Request, key: str | None) -> uuid.UUID:
    if not key:
        raise Unauthenticated("This sign-in is for apps: send the app's X-API-Key")
    principal = await auth.resolve_api_key(key, request.client.host if request.client else None)
    if principal.tenant_id is None:
        raise Forbidden("This API key belongs to no organization")
    return principal.tenant_id


def _app_tokens(response: Response, issued: IssuedTokens) -> AppTokenResponse:
    response.headers["Cache-Control"] = "no-store"
    return AppTokenResponse(
        access_token=issued.access_token, expires_in=issued.expires_in, user=issued.user,
        refresh_token=issued.refresh_token,
    )  # fmt: skip


@router.post("/app/login", response_model=AppTokenResponse)
async def app_login(
    body: LoginRequest, request: Request, response: Response, auth: AuthServiceDep, key: AppKey = None
) -> AppTokenResponse:
    """An app's user signs in; they must belong to the app's organization."""
    tenant_id = await _app_tenant(auth, request, key)
    ip, ua = _client(request)
    issued = await auth.login(body.email, body.password, ip=ip, user_agent=ua)
    if issued.user.tenant is None or issued.user.tenant.id != tenant_id:
        await auth.logout(issued.refresh_token)
        raise Forbidden("This account is not a user of this organization", code="wrong_organization")
    return _app_tokens(response, issued)


@router.post("/app/refresh", response_model=AppTokenResponse)
async def app_refresh(
    body: AppRefreshRequest, request: Request, response: Response, auth: AuthServiceDep, key: AppKey = None
) -> AppTokenResponse:
    """A new access token (and a rotated refresh token) for an app's signed-in user."""
    tenant_id = await _app_tenant(auth, request, key)
    ip, ua = _client(request)
    issued = await auth.refresh(body.refresh_token, ip=ip, user_agent=ua)
    if issued.user.tenant is None or issued.user.tenant.id != tenant_id:
        await auth.logout(issued.refresh_token)
        raise Forbidden("This account is not a user of this organization", code="wrong_organization")
    return _app_tokens(response, issued)


@router.post("/app/logout", status_code=status.HTTP_204_NO_CONTENT)
async def app_logout(body: AppRefreshRequest, auth: AuthServiceDep) -> None:
    await auth.logout(body.refresh_token)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    request: Request, response: Response, auth: AuthServiceDep, c: ContainerDep
) -> TokenResponse:
    ip, ua = _client(request)
    issued = await auth.refresh(request.cookies.get(c.settings.refresh_cookie_name), ip=ip, user_agent=ua)
    return _token_response(response, c.settings, issued)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request, response: Response, auth: AuthServiceDep, c: ContainerDep) -> None:
    await auth.logout(request.cookies.get(c.settings.refresh_cookie_name))
    _clear_refresh_cookie(response, c.settings)


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_all(
    principal: PrincipalDep, response: Response, auth: AuthServiceDep, c: ContainerDep
) -> None:
    await auth.logout_all(principal)
    _clear_refresh_cookie(response, c.settings)


class ActingUser(BaseModel):
    email: str | None  # the app user named in X-On-Behalf-Of
    known: bool  # a user of this organization: their roles decide what they may see
    commercial: bool  # may see PO amounts, quotations and prices


@router.get("/acting-user", response_model=ActingUser)
async def acting_user(principal: PrincipalDep, auth: AuthServiceDep) -> ActingUser:
    """For an app calling with an API key on behalf of its user (X-On-Behalf-Of): whether that person may see
    commercial values, so the app can hide amount columns the server leaves empty for them."""
    known = bool(
        principal.kind == "api_key"
        and principal.email
        and principal.tenant_id
        and await auth.acting_user_permissions(principal.tenant_id, principal.email) is not None
    )
    return ActingUser(email=principal.email, known=known, commercial=principal.has(P.COMMERCIAL_READ))


@router.get("/me", response_model=CurrentUser)
async def me(principal: PrincipalDep, auth: AuthServiceDep) -> CurrentUser:
    return await auth.current_user(principal)


@router.post("/password/forgot", status_code=status.HTTP_202_ACCEPTED)
async def forgot_password(body: PasswordForgotRequest, auth: AuthServiceDep) -> dict[str, str]:
    await auth.forgot_password(body.email)
    return {"detail": "If the account exists, a reset link has been sent."}


@router.post("/password/reset", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(body: PasswordResetRequest, auth: AuthServiceDep) -> None:
    await auth.reset_password(body.token, body.new_password)


@router.post("/password/change", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(body: PasswordChangeRequest, principal: PrincipalDep, auth: AuthServiceDep) -> None:
    await auth.change_password(principal, body.current_password, body.new_password)


@router.post("/invitations/accept", response_model=TokenResponse)
async def accept_invitation(
    body: AcceptInviteRequest, request: Request, response: Response, auth: AuthServiceDep, c: ContainerDep
) -> TokenResponse:
    ip, ua = _client(request)
    issued = await auth.accept_invite(body.token, body.full_name, body.password, ip=ip, user_agent=ua)
    return _token_response(response, c.settings, issued)
