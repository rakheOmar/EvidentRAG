from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration
ORIGIN = "http://localhost:5173"


@pytest.fixture
def auth_client(client, monkeypatch):
    from app.api.routes import threads

    async def title_without_provider(_request, _content):
        return "Private conversation"

    monkeypatch.setattr(threads, "_generate_thread_title", title_without_provider)
    monkeypatch.setattr(
        client.app.state,
        "outbox_dispatch",
        SimpleNamespace(available=True, wake=lambda: None),
    )
    settings = client.app.state.settings
    client.app.state.settings = replace(
        settings, auth=replace(settings.auth, signup_enabled=True)
    )
    client.headers.update({"Origin": ORIGIN})
    return client


def _register(client, username: str, password: str) -> None:
    response = client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": password},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 201, response.text


def test_registration_is_closed_without_operator_enablement(client) -> None:
    response = client.post(
        "/api/v1/auth/register",
        json={"username": "closed", "password": "long-password-for-test"},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 404


def test_login_requires_configured_browser_origin(client) -> None:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "nobody", "password": "wrong-password"},
        headers={"Origin": "https://untrusted.example"},
    )
    assert response.status_code == 403


def test_cors_preflight_uses_configured_origin(client) -> None:
    response = client.options(
        "/api/v1/auth/login",
        headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"},
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"


def test_cookie_mutation_requires_origin(auth_client) -> None:
    client = auth_client
    _register(client, "origincheck", "origin-check-password-long")
    response = client.post(
        "/api/v1/threads", json={"content": "no origin"}, headers={"Origin": ""}
    )
    assert response.status_code == 403


def test_login_is_rate_limited_by_redis(auth_client) -> None:
    client = auth_client
    for _ in range(client.app.state.settings.auth.login_attempt_limit):
        response = client.post(
            "/api/v1/auth/login",
            json={"username": "missing-user", "password": "not-the-password"},
        )
        assert response.status_code == 401
    blocked = client.post(
        "/api/v1/auth/login",
        json={"username": "missing-user", "password": "not-the-password"},
    )
    assert blocked.status_code == 429


def test_local_accounts_authenticate_and_isolate_private_api(auth_client) -> None:
    client = auth_client
    assert client.get("/api/v1/threads").status_code == 401
    private_document_id = uuid4()
    asset_path = f"/api/v1/documents/{private_document_id}/assets/page.png"
    assert client.get(asset_path).status_code == 401

    _register(client, "alice", "alice-password-long-enough")
    alice = client.post(
        "/api/v1/auth/login",
        json={"username": "alice", "password": "alice-password-long-enough"},
    )
    assert alice.status_code == 200
    assert alice.json() == {"username": "alice"}
    assert "httponly" in alice.headers["set-cookie"].lower()
    assert client.get("/api/v1/threads").status_code == 200
    thread = client.post("/api/v1/threads", json={"content": "private"})
    assert thread.status_code == 201
    alice_thread_id = thread.json()["thread"]["id"]

    logout = client.post("/api/v1/auth/logout")
    assert logout.status_code == 204
    assert client.get("/api/v1/threads").status_code == 401
    _register(client, "bob", "bob-password-long-enough")
    bob = client.post(
        "/api/v1/auth/login",
        json={"username": "bob", "password": "bob-password-long-enough"},
    )
    assert bob.status_code == 200
    assert client.get("/api/v1/threads").json() == []
    assert client.get(f"/api/v1/threads/{alice_thread_id}").status_code == 404
    assert client.get(asset_path).status_code == 404
    assert (
        client.get(
            f"/api/v1/threads/{alice_thread_id}/messages/00000000-0000-0000-0000-000000000000/events"
        ).status_code
        == 404
    )


def test_auth_rejects_bad_credentials_and_repeated_username(auth_client) -> None:
    client = auth_client
    _register(client, "charlie", "charlie-password-long-enough")
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"username": "charlie", "password": "wrong-password"},
        ).status_code
        == 401
    )
    duplicate = client.post(
        "/api/v1/auth/register",
        json={"username": "charlie", "password": "another-password-long"},
    )
    assert duplicate.status_code == 409
