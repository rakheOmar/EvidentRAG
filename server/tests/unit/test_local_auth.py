from __future__ import annotations

from typing import cast
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException, Response
from pwdlib import PasswordHash
from pydantic import ValidationError
from starlette.requests import Request

from app.api.dependencies import SessionFactoryDep, get_owner_id, session_token_hash
from app.api.routes.auth import Credentials, RegistrationCredentials, _set_cookie
from app.core.config import AuthSettings, get_settings


def test_password_hash_is_not_reversible_and_verifies_password() -> None:
    hasher = PasswordHash.recommended()
    encoded = hasher.hash("correct horse battery staple")
    assert encoded != "correct horse battery staple"
    assert hasher.verify("correct horse battery staple", encoded)
    assert not hasher.verify("wrong password", encoded)


def test_registration_rejects_short_password_and_credentials_are_bounded() -> None:
    with pytest.raises(ValidationError):
        RegistrationCredentials(username="alice", password="too-short")
    with pytest.raises(ValidationError):
        Credentials(username="../bad", password="password")


def test_session_hash_is_secret_bound_and_cookie_is_http_only() -> None:
    token = "opaque-session-token"
    assert session_token_hash(token, "first secret") != session_token_hash(
        token, "second secret"
    )
    settings = AuthSettings("x" * 32, True, 60)
    response = Response()
    _set_cookie(response, token, settings)
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie


def test_production_requires_configured_session_secret(monkeypatch) -> None:
    monkeypatch.setattr("app.core.config._ENV_LOADED", True)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_ALLOWED_ORIGINS", "https://example.test")
    monkeypatch.delenv("AUTH_SESSION_SECRET", raising=False)
    with pytest.raises(ValueError, match="AUTH_SESSION_SECRET"):
        get_settings()


def test_production_rejects_insecure_session_cookie(monkeypatch) -> None:
    monkeypatch.setattr("app.core.config._ENV_LOADED", True)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_SESSION_SECRET", "s" * 32)
    monkeypatch.setenv("AUTH_ALLOWED_ORIGINS", "https://example.test")
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    with pytest.raises(ValueError, match="AUTH_COOKIE_SECURE"):
        get_settings()


def test_origin_allowlist_rejects_paths_and_non_http_schemes(monkeypatch) -> None:
    monkeypatch.setattr("app.core.config._ENV_LOADED", True)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("AUTH_ALLOWED_ORIGINS", "https://example.test/path")
    with pytest.raises(ValueError, match=r"exact HTTP\(S\) origins"):
        get_settings()


def test_development_origins_allow_compose_frontend(monkeypatch) -> None:
    monkeypatch.setattr("app.core.config._ENV_LOADED", True)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.delenv("AUTH_ALLOWED_ORIGINS", raising=False)
    assert "http://localhost:13000" in get_settings().auth.allowed_origins


@pytest.mark.asyncio
async def test_owner_identity_requires_live_session_and_uses_its_user_id() -> None:
    app = FastAPI()
    app.state.settings = type(
        "SettingsStub", (), {"auth": AuthSettings("session secret", False, 60)}
    )()

    def request(cookie: bytes | None) -> Request:
        headers = [] if cookie is None else [(b"cookie", cookie)]
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/private",
                "headers": headers,
                "app": app,
                "server": ("test", 80),
                "client": ("test", 1),
                "scheme": "http",
                "query_string": b"",
            }
        )

    class Session:
        async def scalar(self, _query):
            return type("SessionRecord", (), {"user_id": UUID(int=42)})()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class Factory:
        def __call__(self):
            return Session()

    factory = cast(SessionFactoryDep, Factory())
    assert await get_owner_id(request(b"evidentrag_session=token"), factory) == str(
        UUID(int=42)
    )
    with pytest.raises(HTTPException) as error:
        await get_owner_id(request(None), factory)
    assert error.value.status_code == 401
