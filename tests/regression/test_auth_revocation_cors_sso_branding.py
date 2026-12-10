# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for auth_state revocation, CORS/security headers, SSO, branding, and WebSocket origin."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.middleware.marketing_cors import MarketingCORSMiddleware
from api.middleware.security_headers import SecurityHeadersMiddleware
from auth.csrf_middleware import CSRFMiddleware
from auth.grantex_middleware import GrantexAuthMiddleware
from core import auth_state


@pytest.mark.asyncio
async def test_auth_state_get_redis_does_not_latch_failed_client_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed ping() must close the candidate client, leave _redis=None, and allow recovery."""
    auth_state._redis = None
    monkeypatch.setattr(auth_state, "_strict", lambda: True)

    failed_client = MagicMock()
    failed_client.ping = AsyncMock(side_effect=ConnectionError("redis temporarily down"))
    failed_client.aclose = AsyncMock()

    healthy_client = MagicMock()
    healthy_client.ping = AsyncMock(return_value=True)

    calls = iter([failed_client, healthy_client])
    monkeypatch.setattr(auth_state.aioredis, "from_url", lambda *_a, **_kw: next(calls))

    with pytest.raises(ConnectionError):
        await auth_state._get_redis()
    assert auth_state._redis is None
    failed_client.aclose.assert_awaited_once()

    recovered = await auth_state._get_redis()
    assert recovered is healthy_client
    assert auth_state._redis is healthy_client
    auth_state._redis = None


@pytest.mark.asyncio
async def test_auth_state_strict_mode_bypasses_process_local_user_state_for_immediate_revocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In strict multi-replica mode, revoking in Redis on replica A takes effect immediately on replica B."""
    auth_state._mem_user_state.clear()
    monkeypatch.setattr(auth_state, "_strict", lambda: True)

    redis_store: dict[str, str] = {}

    class _FakeRedis:
        async def get(self, key: str) -> str | None:
            return redis_store.get(key)

        async def setex(self, key: str, _ttl: int, value: str) -> None:
            redis_store[key] = value

        async def delete(self, *keys: str) -> None:
            for k in keys:
                redis_store.pop(k, None)

    monkeypatch.setattr(auth_state, "_get_redis", AsyncMock(return_value=_FakeRedis()))
    db_state = {"status": "active"}

    async def _db_loader(_tid: str, _email: str) -> auth_state.UserSessionState:
        return auth_state.UserSessionState(found=True, status=db_state["status"])

    monkeypatch.setattr(auth_state, "_load_user_state_from_db", _db_loader)
    tid = str(uuid.uuid4())

    first = await auth_state.get_user_session_state(tid, "user@example.com")
    assert first.status == "active"
    assert auth_state._mem_user_state == {}

    # Replica A deactivates the user and invalidates the Redis key.
    db_state["status"] = "inactive"
    await auth_state.invalidate_user_session_state(tid, "user@example.com")

    # Replica B immediately sees inactive with zero 30s local-cache lag.
    second = await auth_state.get_user_session_state(tid, "user@example.com")
    assert second.status == "inactive"


@pytest.mark.asyncio
async def test_auth_state_atomic_incr_uses_lua_script() -> None:
    """Rate-limit counters must increment and set TTL atomically via Lua eval."""
    fake_redis = MagicMock()
    fake_redis.eval = AsyncMock(return_value=1)
    fake_redis.incr = AsyncMock()
    fake_redis.expire = AsyncMock()

    count = await auth_state._atomic_incr_with_expire(fake_redis, "auth:failures:1.2.3.4", 60)
    assert count == 1
    fake_redis.eval.assert_awaited_once()
    fake_redis.incr.assert_not_awaited()
    fake_redis.expire.assert_not_awaited()


def test_cors_headers_and_security_headers_are_present_on_auth_refusals() -> None:
    """401/403 middleware rejections must still carry CORS and baseline security headers."""
    app = FastAPI()
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(GrantexAuthMiddleware)
    app.add_middleware(
        MarketingCORSMiddleware,
        allow_origins=["https://app.example.com"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(SecurityHeadersMiddleware, enable_hsts=True)

    @app.get("/api/v1/protected")
    async def _protected() -> dict[str, bool]:
        return {"ok": True}

    client = TestClient(app)
    resp = client.get("/api/v1/protected", headers={"Origin": "https://app.example.com"})
    assert resp.status_code == 401
    assert resp.headers.get("access-control-allow-origin") == "https://app.example.com"
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert "max-age=31536000" in (resp.headers.get("strict-transport-security") or "")


def test_grantex_middleware_maps_strict_redis_failure_to_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strict auth-state Redis outage must yield HTTP 503 rather than an unhandled 500."""
    app = FastAPI()
    app.add_middleware(GrantexAuthMiddleware)

    @app.get("/api/v1/protected")
    async def _protected() -> dict[str, bool]:
        return {"ok": True}

    monkeypatch.setattr(
        "auth.grantex_middleware.validate_token",
        AsyncMock(side_effect=RuntimeError("auth_state: is_token_blacklisted requires Redis")),
    )
    client = TestClient(app)
    resp = client.get("/api/v1/protected", headers={"Authorization": "Bearer some.jwt.token"})
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_logout_rejects_grantex_and_buyer_tokens() -> None:
    """POST /auth/logout must refuse Grantex and commerce_buyer credentials with 400."""
    from api.v1.auth import logout

    for mode, tok in (("grantex", "eyJ.grantex.tok"), ("commerce_buyer", "ao_buyer_abc123")):
        req = MagicMock()
        req.state = SimpleNamespace(auth_token=tok, auth_mode=mode, tenant_id=str(uuid.uuid4()))
        with pytest.raises(HTTPException) as exc:
            await logout(req, Response())
        assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_accept_invite_sets_httponly_cookie_and_user_id_claim() -> None:
    """accept_invite must mint agenticorg:user_id in the JWT and set HttpOnly session/CSRF cookies."""
    import jwt as pyjwt

    from api.v1.org import AcceptInviteRequest, accept_invite

    uid = uuid.uuid4()
    tid = uuid.uuid4()
    user = SimpleNamespace(
        id=uid,
        email="invitee@example.com",
        name="Invitee",
        role="analyst",
        domain="finance",
        status="pending",
        tenant_id=tid,
    )
    session = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = user
    session.execute = AsyncMock(return_value=result)
    session.commit = AsyncMock()
    session.refresh = AsyncMock()

    @asynccontextmanager
    async def _fake_session(_tid: object):
        yield session

    resp = Response()
    with (
        patch(
            "api.v1.org._decode_invite_claims",
            return_value={
                "agenticorg:user_id": str(uid),
                "agenticorg:tenant_id": str(tid),
                "sub": "invitee@example.com",
            },
        ),
        patch("api.v1.org.get_tenant_session", _fake_session),
    ):
        out = await accept_invite(AcceptInviteRequest(token="tok", password="StrongPassword1!"), resp)

    decoded = pyjwt.decode(out["access_token"], options={"verify_signature": False})
    assert decoded["agenticorg:user_id"] == str(uid)
    set_cookies = resp.headers.getlist("set-cookie")
    assert any("agenticorg_session=" in c and "httponly" in c.lower() for c in set_cookies)
    assert any("agenticorg_csrf=" in c for c in set_cookies)


@pytest.mark.asyncio
async def test_sso_provisioning_enforces_email_verified_and_sso_config_blocks_admin_default_role() -> None:
    """SSO JIT must reject unverified email and SSOConfigIn must block admin default_role."""
    from api.v1.sso import SSOConfigIn
    from auth.sso.provisioning import jit_provision_user

    with pytest.raises(ValidationError):
        SSOConfigIn(
            provider_key="okta",
            provider_type="oidc",
            display_name="Okta",
            config={"issuer": "https://idp.example.com", "client_id": "cid"},
            default_role="admin",
        )

    cfg = SSOConfigIn(
        provider_key="okta",
        provider_type="oidc",
        display_name="Okta",
        config={"issuer": "https://idp.example.com", "client_id": "cid"},
        default_role="Analyst",
        allowed_domains=["Example.COM", "  example.com  "],
    )
    assert cfg.default_role == "analyst"
    assert cfg.allowed_domains == ["example.com"]

    with pytest.raises(ValueError, match="not verified"):
        await jit_provision_user(
            uuid.uuid4(),
            "okta",
            {"email": "user@example.com", "email_verified": False},
        )

    # New JIT user without email_verified=True is rejected.
    session = MagicMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None))

    @asynccontextmanager
    async def _fake_session(_tid: object):
        yield session

    with (
        patch("auth.sso.provisioning.get_tenant_session", _fake_session),
        pytest.raises(ValueError, match="verified for JIT"),
    ):
        await jit_provision_user(uuid.uuid4(), "okta", {"email": "newuser@example.com"})


@pytest.mark.asyncio
async def test_branding_validation_proxy_trust_and_cross_tenant_domain_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BrandingIn rejects XSS schemes/platform domains, respects trust_proxy_headers, and blocks collisions."""
    from api.v1 import branding as branding_mod

    with pytest.raises(ValidationError):
        branding_mod.BrandingIn(product_name="Acme", logo_url="javascript:alert(1)")

    with pytest.raises(ValidationError):
        branding_mod.BrandingIn(product_name="Acme", favicon_url="data:text/html,<script>")

    with pytest.raises(ValidationError):
        branding_mod.BrandingIn(product_name="Acme", custom_domain="app.agenticorg.ai")

    with pytest.raises(ValidationError):
        branding_mod.BrandingIn(product_name="Acme", custom_domain="127.0.0.1")

    valid = branding_mod.BrandingIn(
        product_name="Acme",
        logo_url="https://cdn.example.com/logo.svg",
        custom_domain="Portal.Example.COM.",
    )
    assert valid.custom_domain == "portal.example.com"

    other_tenant = uuid.uuid4()
    my_tenant = uuid.uuid4()

    @asynccontextmanager
    async def _collision_platform_session():
        sess = MagicMock()
        sess.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: other_tenant))
        yield sess

    monkeypatch.setattr(branding_mod, "get_platform_session", _collision_platform_session)
    with pytest.raises(HTTPException) as exc:
        await branding_mod.upsert_tenant_branding(valid, tenant_id=str(my_tenant))
    assert exc.value.status_code == 409

    # Untrusted X-Forwarded-Host must be ignored when trust_proxy_headers is False.
    branding_mod._clear_branding_cache()
    monkeypatch.setattr(branding_mod.settings, "trust_proxy_headers", False)
    seen_hosts: list[object] = []

    @asynccontextmanager
    async def _recording_platform_session():
        sess = MagicMock()

        async def _exec(stmt: object):
            seen_hosts.append(stmt)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        sess.execute = _exec
        yield sess

    monkeypatch.setattr(branding_mod, "get_platform_session", _recording_platform_session)
    req = MagicMock()
    req.headers = {"host": "legit.example.com", "x-forwarded-host": "spoofed.example.com"}
    await branding_mod.get_public_branding(req, tenant_slug=None)
    assert "legit.example.com:" in branding_mod._branding_cache
    assert "spoofed.example.com:" not in branding_mod._branding_cache
    branding_mod._clear_branding_cache()


@pytest.mark.asyncio
async def test_websocket_prefers_bearer_over_cookie_and_blocks_cross_origin_cookie_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WebSocket auth aligns Bearer > cookie precedence and rejects cross-origin cookie handshakes."""
    from api.websocket import feed

    ws_both = SimpleNamespace(
        headers={"authorization": "Bearer bearer-tok", "host": "app.example.com"},
        cookies={"agenticorg_session": "cookie-tok"},
    )
    token, source = feed._extract_token_with_source(ws_both)  # type: ignore[arg-type]
    assert token == "bearer-tok"
    assert source == "authorization"

    monkeypatch.setattr("core.config.settings.env", "production")
    monkeypatch.setattr("core.config.settings.cors_allowed_origins", "https://app.example.com")
    ws_evil_origin = SimpleNamespace(
        headers={"origin": "https://evil.example.net", "host": "app.example.com"},
        cookies={"agenticorg_session": "cookie-tok"},
    )
    with pytest.raises(feed.WebSocketAuthError) as exc:
        await feed.authenticate_websocket(ws_evil_origin, str(uuid.uuid4()))  # type: ignore[arg-type]
    assert exc.value.code == "invalid_origin"
