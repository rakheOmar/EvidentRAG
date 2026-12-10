from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pwdlib import PasswordHash
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.api.dependencies import (
    RedisDep,
    SessionFactoryDep,
    SettingsDep,
    get_owner_id,
    require_allowed_origin,
    session_token_hash,
)
from app.core.config import AuthSettings
from app.infrastructure.db.models import LocalSession, LocalUser

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
password_hash = PasswordHash.recommended()
DUMMY_PASSWORD_HASH = password_hash.hash(secrets.token_urlsafe(32))
COOKIE_NAME = "evidentrag_session"
LOGIN_LIMIT_SCRIPT = """
local a = redis.call('INCR', KEYS[1])
if a == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
local b = redis.call('INCR', KEYS[2])
if b == 1 then redis.call('EXPIRE', KEYS[2], ARGV[1]) end
if a > tonumber(ARGV[2]) or b > tonumber(ARGV[3]) then return 0 end
return 1
"""


def _client_ip(request: Request) -> str:
    # Do not trust X-Forwarded-For; configure trusted proxy handling at the edge.
    host = request.client.host if request.client else "unknown"
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return "unknown"


async def _check_login_rate_limit(
    request: Request, redis: RedisDep, username: str, settings: SettingsDep, scope: str
) -> None:
    ip = _client_ip(request)
    secret = settings.auth.session_secret.encode()
    ip_hash = hmac.new(secret, ip.encode(), hashlib.sha256).hexdigest()
    user_ip_hash = hmac.new(
        secret, f"{username.lower()}\0{ip}".encode(), hashlib.sha256
    ).hexdigest()
    allowed = await cast(Any, redis).eval(
        LOGIN_LIMIT_SCRIPT,
        2,
        f"auth:{scope}:ip:{ip_hash}",
        f"auth:{scope}:principal-ip:{user_ip_hash}",
        settings.auth.login_window_seconds,
        settings.auth.login_attempt_limit * 6,
        settings.auth.login_attempt_limit,
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts; try again later",
            headers={"Retry-After": str(settings.auth.login_window_seconds)},
        )


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    password: str = Field(min_length=1, max_length=1024)


class RegistrationCredentials(Credentials):
    password: str = Field(min_length=12, max_length=1024)


class UserResponse(BaseModel):
    username: str


def _set_cookie(response: Response, token: str, auth: AuthSettings) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=auth.session_ttl_seconds,
        httponly=True,
        secure=auth.cookie_secure,
        samesite="lax",
        path="/",
    )


async def _create_session(
    *, user: LocalUser, session_factory: SessionFactoryDep, auth: AuthSettings
) -> str:
    token = secrets.token_urlsafe(32)
    async with session_factory() as session:
        session.add(
            LocalSession(
                user_id=user.id,
                token_hash=session_token_hash(token, auth.session_secret),
                expires_at=datetime.now(UTC)
                + timedelta(seconds=auth.session_ttl_seconds),
            )
        )
        await session.commit()
    return token


@router.post(
    "/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED
)
async def register(
    request: Request,
    credentials: RegistrationCredentials,
    response: Response,
    session_factory: SessionFactoryDep,
    settings: SettingsDep,
    redis: RedisDep,
) -> UserResponse:
    require_allowed_origin(request, settings)
    if not settings.auth.signup_enabled:
        raise HTTPException(status_code=404, detail="Registration is disabled")
    await _check_login_rate_limit(
        request, redis, credentials.username, settings, "signup"
    )
    username = credentials.username.lower()
    encoded_password = await run_in_threadpool(password_hash.hash, credentials.password)
    user = LocalUser(username=username, password_hash=encoded_password)
    try:
        async with session_factory() as session:
            session.add(user)
            await session.commit()
            await session.refresh(user)
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Username is unavailable") from exc
    _set_cookie(
        response,
        await _create_session(
            user=user, session_factory=session_factory, auth=settings.auth
        ),
        settings.auth,
    )
    return UserResponse(username=user.username)


@router.post("/login", response_model=UserResponse)
async def login(
    request: Request,
    credentials: Credentials,
    response: Response,
    session_factory: SessionFactoryDep,
    settings: SettingsDep,
    redis: RedisDep,
) -> UserResponse:
    require_allowed_origin(request, settings)
    await _check_login_rate_limit(
        request, redis, credentials.username, settings, "login"
    )
    async with session_factory() as session:
        user = await session.scalar(
            select(LocalUser).where(LocalUser.username == credentials.username.lower())
        )
    stored_hash = user.password_hash if user is not None else DUMMY_PASSWORD_HASH
    password_matches = await run_in_threadpool(
        password_hash.verify, credentials.password, stored_hash
    )
    if user is None or not password_matches:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    _set_cookie(
        response,
        await _create_session(
            user=user, session_factory=session_factory, auth=settings.auth
        ),
        settings.auth,
    )
    return UserResponse(username=user.username)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    response: Response,
    session_factory: SessionFactoryDep,
    settings: SettingsDep,
) -> None:
    require_allowed_origin(request, settings)
    token = request.cookies.get(COOKIE_NAME)
    if token:
        async with session_factory() as session:
            local_session = await session.scalar(
                select(LocalSession).where(
                    LocalSession.token_hash
                    == session_token_hash(token, settings.auth.session_secret)
                )
            )
            if local_session:
                await session.delete(local_session)
                await session.commit()
    response.delete_cookie(
        COOKIE_NAME,
        path="/",
        httponly=True,
        secure=settings.auth.cookie_secure,
        samesite="lax",
    )


@router.get("/me", response_model=UserResponse)
async def me(
    session_factory: SessionFactoryDep,
    owner_id: str = Depends(get_owner_id),
) -> UserResponse:
    async with session_factory() as session:
        user = await session.get(LocalUser, UUID(owner_id))
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return UserResponse(username=user.username)
