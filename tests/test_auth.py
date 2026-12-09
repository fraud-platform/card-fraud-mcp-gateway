"""Tests for authentication and rate limiting paths."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import jwt
import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from app.main import create_app
from app.security import auth
from app.security.auth import (
    CallerIdentity,
    InvalidTokenError,
    JwksUnavailableError,
    authenticate_request,
    validate_token,
)


def test_mcp_requires_bearer_token(monkeypatch):
    monkeypatch.setattr("app.config.settings.skip_jwt_validation", False)
    client = TestClient(create_app(), raise_server_exceptions=False)

    resp = client.get("/mcp")

    assert resp.status_code == 401
    assert resp.json()["error"] == "unauthorized"


def test_rate_limited_request_returns_429(monkeypatch):
    caller = CallerIdentity(sub="rate-limited-user", client_id="rate-limit-client")
    client = TestClient(create_app(), raise_server_exceptions=False)

    with (
        patch("app.main.authenticate_request", AsyncMock(return_value=caller)),
        patch("app.main.check_rate_limit", return_value=(False, 0)),
    ):
        resp = client.get("/mcp", headers={"Authorization": "Bearer test-token"})

    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "60"
    assert resp.json()["error"] == "rate_limited"


def test_invalid_token_is_sanitized_401():
    client = TestClient(create_app(), raise_server_exceptions=False)
    with patch("app.main.authenticate_request", AsyncMock(side_effect=InvalidTokenError("secret"))):
        resp = client.get("/mcp", headers={"Authorization": "Bearer invalid"})
    assert resp.status_code == 401
    assert resp.json() == {"error": "unauthorized", "detail": "Invalid or missing credentials."}
    assert "secret" not in resp.text


def test_jwks_failure_is_sanitized_503():
    client = TestClient(create_app(), raise_server_exceptions=False)
    with patch(
        "app.main.authenticate_request",
        AsyncMock(side_effect=JwksUnavailableError("provider-url-and-secret")),
    ):
        resp = client.get("/mcp", headers={"Authorization": "Bearer token"})
    assert resp.status_code == 503
    assert resp.json() == {
        "error": "authentication_unavailable",
        "detail": "Authentication service unavailable.",
    }
    assert "provider-url" not in resp.text


@pytest.mark.asyncio
async def test_authenticate_request_requires_bearer_when_enabled(monkeypatch):
    monkeypatch.setattr("app.config.settings.skip_jwt_validation", False)
    request = Request({"type": "http", "headers": []})

    with pytest.raises(PermissionError, match="Authorization"):
        await authenticate_request(request)


@pytest.mark.asyncio
async def test_validate_token_parses_claims(monkeypatch):
    monkeypatch.setattr(
        auth,
        "_fetch_jwks",
        AsyncMock(return_value={"keys": [{"kid": "kid-1", "kty": "RSA", "n": "n", "e": "e"}]}),
    )
    monkeypatch.setattr(auth.jwt, "get_unverified_header", lambda _token: {"kid": "kid-1"})
    monkeypatch.setattr(auth.jwt.algorithms.RSAAlgorithm, "from_jwk", lambda _jwk: "public-key")
    monkeypatch.setattr(
        auth.jwt,
        "decode",
        lambda *_args, **_kwargs: {
            "sub": "user-123",
            "scope": "fraud.db.read fraud.redis.read",
            "azp": "client-123",
            "email": "user@example.com",
        },
    )

    caller = await validate_token("token")

    assert caller.sub == "user-123"
    assert caller.client_id == "client-123"
    assert caller.email == "user@example.com"
    assert caller.scopes == frozenset({"fraud.db.read", "fraud.redis.read"})


@pytest.mark.asyncio
async def test_validate_token_rejects_unknown_kid(monkeypatch):
    monkeypatch.setattr(auth, "_fetch_jwks", AsyncMock(return_value={"keys": []}))
    monkeypatch.setattr(auth.jwt, "get_unverified_header", lambda _token: {"kid": "missing"})
    with pytest.raises(InvalidTokenError):
        await validate_token("token")


@pytest.mark.asyncio
async def test_validate_token_normalizes_jwt_claim_errors(monkeypatch):
    monkeypatch.setattr(
        auth,
        "_fetch_jwks",
        AsyncMock(return_value={"keys": [{"kid": "kid-1", "kty": "RSA", "n": "n", "e": "e"}]}),
    )
    monkeypatch.setattr(auth.jwt, "get_unverified_header", lambda _token: {"kid": "kid-1"})
    monkeypatch.setattr(auth.jwt.algorithms.RSAAlgorithm, "from_jwk", lambda _jwk: "public-key")
    monkeypatch.setattr(
        auth.jwt,
        "decode",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(jwt.ExpiredSignatureError()),
    )
    with pytest.raises(InvalidTokenError):
        await validate_token("token")


@pytest.mark.asyncio
async def test_fetch_jwks_translates_transport_failure(monkeypatch):
    class FailingClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, _url):
            raise auth.httpx2.ConnectError("secret provider detail")

    monkeypatch.setattr(auth.httpx2, "AsyncClient", lambda timeout: FailingClient())
    monkeypatch.setattr(auth.settings, "auth0_domain", "example.auth0.com")
    auth._jwks_cache = None
    auth._jwks_cached_at = 0.0
    with pytest.raises(JwksUnavailableError):
        await auth._fetch_jwks()


@pytest.mark.asyncio
async def test_fetch_jwks_uses_cache(monkeypatch):
    calls = 0

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"keys": [{"kid": "kid-1"}]}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, _url: str) -> FakeResponse:
            nonlocal calls
            calls += 1
            return FakeResponse()

    monkeypatch.setattr(auth.httpx2, "AsyncClient", lambda timeout: FakeClient())
    monkeypatch.setattr(auth.settings, "auth0_domain", "example.auth0.com")
    auth._jwks_cache = None
    auth._jwks_cached_at = 0.0

    first = await auth._fetch_jwks()
    second = await auth._fetch_jwks()

    assert first == second == {"keys": [{"kid": "kid-1"}]}
    assert calls == 1

    auth._jwks_cache = None
    auth._jwks_cached_at = 0.0
