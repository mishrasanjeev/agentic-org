"""Grantex-aware FastAPI auth middleware.

Supports triple-mode authentication:
  1. API keys (``ao_sk_...``) verified against the ``api_keys`` table
  2. Grantex RS256 grant tokens (agents, external callers via A2A/MCP)
  3. Legacy HS256 JWTs (existing users, backward-compatible)

A bearer is treated as a Grantex grant token only when its unverified
header is RS256 AND its unverified ``iss`` matches the configured Grantex
issuer. Any other RS256 token goes through the legacy validator (which
supports the ``AGENTICORG_JWT_PUBLIC_KEY_URL`` JWKS path), so an attacker
cannot steer arbitrary tokens into the Grantex path and force a JWKS fetch.

Grantex configuration (resolved in ``core/config.py``):

  AGENTICORG_GRANTEX_AUDIENCE  expected ``aud`` for this deployment. Required
                               in strict runtimes; grant tokens are rejected
                               before any network call when it is unset.
  AGENTICORG_GRANTEX_ISSUER    expected ``iss``. Defaults to the issuer the
                               Grantex SDK derives from ``GRANTEX_BASE_URL``,
                               or from the per-environment default origin
                               (``grantex_base_url_for_env``) when unset.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from api.client_ip import client_ip as resolve_client_ip
from auth import revocation
from auth.jwt import extract_scopes, extract_tenant_id, validate_token
from core.auth_state import (
    clear_auth_failures,
    get_user_session_state,
    is_ip_blocked,
    record_auth_failure,
)
from core.config import (
    grantex_issuer_for_env,
    grantex_jwks_uri_for_env,
    is_strict_runtime_env,
    settings,
)

logger = structlog.get_logger()

_JWKS_TTL_SECONDS = 300.0
_JWKS_STALE_GRACE_SECONDS = 300.0
_JWKS_NEGATIVE_TTL_SECONDS = 60.0
_JWKS_FETCH_TIMEOUT_SECONDS = 5.0


class GrantexAuthError(ValueError):
    """Grant token could not be verified or bound to a tenant."""


def _b64url_json(segment: str) -> dict[str, Any]:
    padding = 4 - len(segment) % 4
    if padding != 4:
        segment += "=" * padding
    decoded = json.loads(base64.urlsafe_b64decode(segment))
    return decoded if isinstance(decoded, dict) else {}


def _unverified_parts(token: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return (header, payload) without verification, or None if malformed."""
    try:
        header_b64, payload_b64, _sig = token.split(".")
        return _b64url_json(header_b64), _b64url_json(payload_b64)
    # enterprise-gate: broad-except-ok reason=malformed-jwt-segments-fall-through-to-fail-closed-validation
    except Exception:
        return None


def grantex_jwks_uri() -> str:
    # Per-environment issuer (bug sheet 2026-09-14 #13): staging/uat/preview
    # resolve to the Grantex staging origin unless GRANTEX_BASE_URL is set.
    return grantex_jwks_uri_for_env()


def grantex_expected_issuer() -> str:
    # Single resolver in core.config: AGENTICORG_GRANTEX_ISSUER wins, else the
    # SDK-derived issuer for the per-environment JWKS URI ("" fails closed).
    return grantex_issuer_for_env()


def grantex_expected_audience() -> str:
    return (
        str(getattr(settings, "grantex_audience", "") or "").strip()
        or os.getenv("AGENTICORG_GRANTEX_AUDIENCE", "").strip()
    )


def _strict_runtime() -> bool:
    env = getattr(settings, "env", "development")
    return is_strict_runtime_env(env if isinstance(env, str) else "development")


def _is_grantex_token(token: str) -> bool:
    """True only for RS256 tokens whose unverified ``iss`` is the configured Grantex issuer."""
    parts = _unverified_parts(token)
    if parts is None:
        return False
    header, payload = parts
    if header.get("alg") != "RS256":
        return False
    expected_issuer = grantex_expected_issuer()
    if not expected_issuer:
        return False
    issuer = payload.get("iss")
    return isinstance(issuer, str) and issuer.rstrip("/") == expected_issuer


# ── Process-level JWKS cache keyed by (jwks_uri, kid) with single-flight + SWR ───

_JWKS_MAX_ENTRIES = 256
_JWKS_STRIPE_COUNT = 64

_jwks_lock = threading.Lock()
_jwks_keys: dict[tuple[str, str], tuple[float, float, Any]] = {}  # -> (fresh_until, stale_until, key)
_jwks_negative: dict[tuple[str, str], float] = {}  # -> expires_at
_jwks_stripe_locks: tuple[threading.Lock, ...] = tuple(threading.Lock() for _ in range(_JWKS_STRIPE_COUNT))


def _jwks_stripe_lock(cache_key: tuple[str, str]) -> threading.Lock:
    return _jwks_stripe_locks[hash(cache_key) % _JWKS_STRIPE_COUNT]


def _set_jwks_negative_locked(cache_key: tuple[str, str], expires_at: float) -> None:
    if cache_key not in _jwks_negative and len(_jwks_negative) >= _JWKS_MAX_ENTRIES:
        now = time.monotonic()
        for k in [key for key, exp in _jwks_negative.items() if exp <= now]:
            _jwks_negative.pop(k, None)
        if len(_jwks_negative) >= _JWKS_MAX_ENTRIES:
            oldest = min(_jwks_negative, key=lambda key: _jwks_negative[key])
            _jwks_negative.pop(oldest, None)
    _jwks_negative[cache_key] = expires_at


def _set_jwks_key_locked(cache_key: tuple[str, str], entry: tuple[float, float, Any]) -> None:
    if cache_key not in _jwks_keys and len(_jwks_keys) >= _JWKS_MAX_ENTRIES:
        now = time.monotonic()
        for k in [key for key, val in _jwks_keys.items() if val[1] <= now]:
            _jwks_keys.pop(k, None)
        if len(_jwks_keys) >= _JWKS_MAX_ENTRIES:
            oldest = min(_jwks_keys, key=lambda key: _jwks_keys[key][1])
            _jwks_keys.pop(oldest, None)
    _jwks_keys[cache_key] = entry


def _reset_jwks_cache() -> None:  # test hook
    with _jwks_lock:
        _jwks_keys.clear()
        _jwks_negative.clear()


def _cached_signing_key(jwks_uri: str, kid: str) -> Any:
    """Return the RSA key for ``kid`` with single-flight coalescing and SWR fallback.

    - Fresh hit (``now < fresh_until``): returned immediately without I/O.
    - Negative cache hit: rejected immediately without I/O.
    - Expired / missing hit: acquires a striped single-flight lock so concurrent
      requests coalesce into one JWKS fetch; if a transient network/5xx error
      occurs while a previously-verified key is still within its SWR grace
      window (``now < stale_until``), serves the stale key and logs a warning
      rather than hard-failing all active tokens for 60 seconds.
    """
    import httpx
    from jwt.algorithms import RSAAlgorithm

    cache_key = (jwks_uri, kid)
    now = time.monotonic()
    with _jwks_lock:
        hit = _jwks_keys.get(cache_key)
        if hit is not None and hit[0] > now:
            return hit[2]
        negative_until = _jwks_negative.get(cache_key)
        if negative_until is not None and negative_until > now:
            raise GrantexAuthError("unknown kid (negative cache)")

    key_lock = _jwks_stripe_lock(cache_key)
    with key_lock:
        now = time.monotonic()
        stale_key: Any = None
        with _jwks_lock:
            hit = _jwks_keys.get(cache_key)
            if hit is not None:
                if hit[0] > now:
                    return hit[2]
                if hit[1] > now:
                    stale_key = hit[2]
            negative_until = _jwks_negative.get(cache_key)
            if negative_until is not None and negative_until > now:
                raise GrantexAuthError("unknown kid (negative cache)")

        try:
            resp = httpx.get(jwks_uri, timeout=_JWKS_FETCH_TIMEOUT_SECONDS)
            resp.raise_for_status()
            jwks = resp.json()
        # enterprise-gate: broad-except-ok reason=jwks-fetch-failure-falls-back-to-swr-or-negative-cache
        except Exception as exc:
            if stale_key is not None:
                logger.warning("grantex_jwks_refresh_failed_serving_stale", error_type=type(exc).__name__)
                return stale_key
            with _jwks_lock:
                _set_jwks_negative_locked(cache_key, time.monotonic() + _JWKS_NEGATIVE_TTL_SECONDS)
            raise GrantexAuthError(f"JWKS fetch failed: {exc}") from exc

        raw_keys = jwks.get("keys", []) if isinstance(jwks, dict) else []
        matched = [
            key
            for key in raw_keys
            if isinstance(key, dict) and key.get("kid") == kid and key.get("kty") == "RSA"
        ]
        if len(matched) != 1:
            with _jwks_lock:
                _jwks_keys.pop(cache_key, None)
                _set_jwks_negative_locked(cache_key, time.monotonic() + _JWKS_NEGATIVE_TTL_SECONDS)
            raise GrantexAuthError(f"no unique RSA key for kid={kid!r}")
        try:
            signing_key = RSAAlgorithm.from_jwk(matched[0])
        # enterprise-gate: broad-except-ok reason=malformed-jwk-is-negatively-cached-and-rejects-the-token
        except Exception as exc:
            with _jwks_lock:
                _jwks_keys.pop(cache_key, None)
                _set_jwks_negative_locked(cache_key, time.monotonic() + _JWKS_NEGATIVE_TTL_SECONDS)
            raise GrantexAuthError(f"invalid JWK: {exc}") from exc
        fetched_at = time.monotonic()
        with _jwks_lock:
            _jwks_negative.pop(cache_key, None)
            _set_jwks_key_locked(
                cache_key,
                (
                    fetched_at + _JWKS_TTL_SECONDS,
                    fetched_at + _JWKS_TTL_SECONDS + _JWKS_STALE_GRACE_SECONDS,
                    signing_key,
                ),
            )
        return signing_key


@dataclass(frozen=True)
class VerifiedGrantexToken:
    principal_id: str
    agent_did: str
    developer_id: str
    scopes: tuple[str, ...]
    grant_id: str
    delegation_depth: int
    issued_at: int
    token_id: str = ""
    parent_grant_id: str = ""  # the grant this token was delegated from, when any


def _verify_grantex_token_sync(token: str, *, jwks_uri: str, issuer: str, audience: str) -> VerifiedGrantexToken:
    """Blocking verification (JWKS fetch + RSA verify). Run via ``asyncio.to_thread``."""
    import jwt

    parts = _unverified_parts(token)
    if parts is None:
        raise GrantexAuthError("malformed token")
    header, _payload = parts
    if header.get("alg") != "RS256":
        raise GrantexAuthError("unsupported alg")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise GrantexAuthError("missing kid")

    signing_key = _cached_signing_key(jwks_uri, kid)
    decode_kwargs: dict[str, Any] = {"algorithms": ["RS256"], "issuer": issuer}
    if audience:
        decode_kwargs["audience"] = audience
    else:
        decode_kwargs["options"] = {"verify_aud": False}
    try:
        claims = jwt.decode(token, signing_key, **decode_kwargs)
    except jwt.PyJWTError as exc:
        raise GrantexAuthError(f"grant token verification failed: {exc}") from exc

    for field in ("jti", "sub", "agt", "dev", "scp", "iat", "exp"):
        if field not in claims:
            raise GrantexAuthError(f"grant token missing claim {field}")
    scopes = claims.get("scp") or []
    if not isinstance(scopes, list | tuple):
        raise GrantexAuthError("scp must be a list")
    depth = claims.get("delegationDepth")
    return VerifiedGrantexToken(
        principal_id=str(claims["sub"]),
        agent_did=str(claims["agt"]),
        developer_id=str(claims["dev"]),
        scopes=tuple(str(s) for s in scopes),
        grant_id=str(claims.get("grnt") or claims["jti"]),
        delegation_depth=int(depth) if depth is not None else 0,
        issued_at=int(claims["iat"]),
        token_id=str(claims["jti"]),
        parent_grant_id=str(claims.get("parentGrnt") or ""),
    )


async def _resolve_agent_tenant(agent_did: str) -> tuple[str, str, str | None] | None:
    """Map a Grantex agent DID to ``(tenant_id, agent_id, status)`` via ``agents.config.grantex``."""
    from sqlalchemy import select

    from core.database import get_platform_session
    from core.models.agent import Agent

    # Pre-auth, cross-tenant by construction (the DID chooses the tenant):
    # platform context, honoured by the agents platform-read policy (v6z87).
    async with get_platform_session() as session:
        result = await session.execute(
            select(Agent.id, Agent.tenant_id, Agent.status).where(
                Agent.config["grantex"]["grantex_did"].astext == agent_did,
            )
        )
        rows = result.all()
    if len(rows) != 1:
        return None
    agent_id, tenant_id, status = rows[0]
    return str(tenant_id), str(agent_id), (str(status) if status is not None else None)


async def resolve_grantex_claims(token: str) -> dict[str, Any]:
    """Verify a Grantex grant token and bind it to a tenant.

    Raises ``GrantexAuthError`` (a ``ValueError``) on any failure. Never
    touches the network when Grantex is not configured for this deployment.
    """
    issuer = grantex_expected_issuer()
    audience = grantex_expected_audience()
    if not issuer:
        raise GrantexAuthError("grantex issuer not configured")
    if not audience:
        if _strict_runtime():
            raise GrantexAuthError("AGENTICORG_GRANTEX_AUDIENCE is required in strict runtimes")
        logger.warning("grantex_audience_unset_relaxed_runtime")
    if not _is_grantex_token(token):
        raise GrantexAuthError("token issuer is not the configured Grantex issuer")

    verified = await asyncio.to_thread(
        _verify_grantex_token_sync,
        token,
        jwks_uri=grantex_jwks_uri(),
        issuer=issuer,
        audience=audience,
    )
    mapping = await _resolve_agent_tenant(verified.agent_did)
    if mapping is None:
        logger.warning("grantex_agent_did_unmapped")
        raise GrantexAuthError("grant token agent is not registered with any tenant")
    tenant_id, agent_id = str(mapping[0]), str(mapping[1])
    agent_status = str(mapping[2]) if len(mapping) > 2 and mapping[2] is not None else None
    # A token that is unexpired but withdrawn never authenticates: the agent
    # must be active and the grant must not be revoked (auth/revocation.py).
    refusal = revocation.refusal_reason(
        grant_id=verified.grant_id,
        token_id=verified.token_id,
        parent_grant_id=verified.parent_grant_id,
        agent_status=agent_status,
    )
    if refusal is not None:
        logger.info("grantex_token_refused", reason=refusal, agent_id=agent_id)
        raise GrantexAuthError(refusal)
    return {
        "sub": verified.principal_id,
        "agenticorg:tenant_id": tenant_id,
        "grantex:scopes": list(verified.scopes),
        "agenticorg:agent_id": agent_id,
        "grantex:agent_did": verified.agent_did,
        "grantex:developer_id": verified.developer_id,
        "grantex:grant_id": verified.grant_id,
        "grantex:delegation_depth": verified.delegation_depth,
        "iat": verified.issued_at,
    }


async def check_user_session_state(tenant_id: str, claims: dict[str, Any]) -> str | None:
    """Return a rejection reason, ``"unavailable"``, or ``None`` when a legacy token is honoured.

    Shared by the HTTP middleware and the WebSocket feed so revocation is
    enforced on every legacy-token entry point.
    """
    email = claims.get("sub")
    if not tenant_id or not isinstance(email, str) or not email:
        return None
    try:
        uuid.UUID(str(tenant_id))
    except (TypeError, ValueError):
        return "invalid_tenant_claim"
    try:
        state = await get_user_session_state(tenant_id, email)
    except RuntimeError:
        # Strict runtime with both cache and DB unavailable: fail closed.
        logger.error("user_session_state_unavailable_strict")
        return "unavailable"
    # enterprise-gate: broad-except-ok reason=session-state-lookup-error-fails-closed-in-strict-runtime
    except Exception:
        logger.exception("user_session_state_lookup_error")
        return "unavailable" if _strict_runtime() else None
    issued_at = claims.get("iat")
    return state.rejects_token(float(issued_at) if isinstance(issued_at, int | float) else None)


# UCP checkout, cart and order routes (api/v1/commerce_ucp.py) also accept the platform's API key in X-API-Key.
UCP_TRANSACTION_PREFIXES: tuple[str, ...] = ("/ucp/checkout-sessions", "/ucp/carts", "/ucp/orders")
# The header a UCP platform presents the merchant-issued tenant API key in (UCP REST x_api_key).
UCP_PLATFORM_KEY_HEADER = "X-API-Key"


class GrantexAuthMiddleware(BaseHTTPMiddleware):
    """Triple-mode auth: API keys + Grantex RS256 grant tokens + legacy HS256 JWTs."""

    EXEMPT_PATHS = {
        "/api/v1/health", "/api/v1/health/liveness", "/api/v1/auth/login",
        "/api/health",
        "/api/v1/auth/google", "/api/v1/auth/config", "/api/v1/auth/signup",
        "/api/v1/auth/forgot-password", "/api/v1/auth/reset-password",
        "/api/v1/auth/mfa/verify",  # Second factor of a pending sign-in (one-time challenge)
        "/api/v1/org/accept-invite",
        "/api/v1/org/invite-info",  # Accept-invite screen preview (route_meta auth_required=False)
        "/api/v1/demo-request",
        "/api/v1/a2a/.well-known/agent.json",  # A2A discovery (public)
        "/api/v1/a2a/agent-card",  # A2A discovery alias (nginx-safe)
        "/api/v1/a2a/agents",  # A2A agent list (public)
        "/.well-known/agent-card.json",  # Standard A2A v1 generic discovery
        "/api/v1/mcp/tools",  # MCP tool discovery (public)
        "/api/v1/push/vapid-key",  # VAPID public key (browser needs before login)
        "/api/v1/billing/callback",  # Plural redirect callback (browser returning from gateway)
        "/api/v1/billing/callback/stripe",  # Stripe redirect callback
        "/api/v1/oauth/callback",  # Native connector OAuth callback (pre-session; state-validated)
        "/api/v1/billing/plans",  # Public pricing — no tenant data
        # Codex 2026-04-23 prod re-verification: /billing/health +
        # /knowledge/health are declared auth-free in their route
        # files, but GrantexAuthMiddleware still required a token.
        # Exempt them so ops smoke / uptime probes can call them.
        "/api/v1/billing/health",
        "/api/v1/knowledge/health",
        "/api/v1/branding",  # Public tenant branding for the login page
        "/api/v1/status",  # Public status page
        "/api/v1/product-facts",  # Public product counts/version for README, Landing, Pricing
        # UCP business profile and public catalog/location reads, host-bound
        # (api/v1/ucp_discovery.py; 404 unless AGENTICORG_UCP_PROFILE_ENABLED).
        "/.well-known/ucp",
        "/ucp/catalog/search",
        "/ucp/catalog/lookup",
        "/ucp/locations/search",
        "/ucp/locations/lookup",
        # Custom-domain certificate probe: echoes the request host only
        # (api/v1/merchant_custom_domains.py; 404 unless AGENTICORG_CUSTOM_DOMAINS_ENABLED).
        "/.well-known/agenticorg-host",
        "/docs", "/openapi.json", "/redoc",
    }

    EXEMPT_PREFIXES = (
        "/api/v1/channels/webhooks/",  # Provider signature and receiver binding are mandatory.
        "/api/v1/onboarding-desk/webhooks/",  # Partner lead sources: HMAC signature verified by the route.
        "/api/v1/onboarding-desk/unsubscribe",  # Signed, expiring unsubscribe token verified by the route.
        "/api/v1/onboarding-desk/apply/",  # Applicant session: signed link or session token verified by the route.
        "/api/v1/onboarding-desk/evidence-key",  # Public verification key for signed evidence packs.
        "/api/v1/network/",  # Public directory; the checkout gateway checks the network service credential.
        "/api/v1/payments/plural/",  # Buyer return page (status only) and HMAC-verified Plural webhooks.
        "/api/v1/evals",
        "/api/v1/webhooks/",
        "/api/v1/voice/webhooks/twilio/",  # Twilio HMAC signature is verified by the route
        "/api/v1/aa/consent/callback",
        "/api/v1/billing/webhook/",  # Plural & Stripe server-to-server webhooks
        "/api/v1/client-portal/public/",  # Signed client portal invite/access tokens
        "/api/v1/auth/sso/",  # SSO login + OIDC callback (pre-session)
        "/api/v1/cron/",  # Cloud Scheduler triggers: X-Cron-Key verified by the route
        "/api/v1/customer-agent/",  # Bank-signed customer assertions and the session tokens they issue
        "/.well-known/ucp/",  # UCP leaf profiles for older supported releases (public by spec)
        # A listed network shop's storefront and feed on its own host (api/v1/shop_site.py, all GET,
        # route_meta auth_required=False); 404 on any host that is not a listed shop's.
        "/shop-site/",
        # Public buyer-safe seller pages and catalog reads (api/v1/commerce_public.py, all GET,
        # route_meta auth_required=False); the merchant's public_publishing switch gates them.
        "/api/v1/public/commerce/",
    )

    async def _credential_failure_response(
        self,
        client_ip: str,
        detail: str = "Invalid or expired token",
    ) -> JSONResponse:
        try:
            if await is_ip_blocked(client_ip):
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many failed attempts"},
                )
            blocked = await record_auth_failure(client_ip)
        except (RuntimeError, ConnectionError, OSError):
            logger.warning("auth_state_unavailable_on_failure_tracking")
            return JSONResponse(
                status_code=503,
                content={"detail": "Authentication state temporarily unavailable"},
            )
        if blocked:
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many failed attempts"},
            )
        return JSONResponse(status_code=401, content={"detail": detail})

    @staticmethod
    async def _clear_failures_or_503(client_ip: str) -> JSONResponse | None:
        try:
            await clear_auth_failures(client_ip)
            return None
        except (RuntimeError, ConnectionError, OSError):
            logger.warning("auth_state_unavailable_on_clear_failures")
            return JSONResponse(
                status_code=503,
                content={"detail": "Authentication state temporarily unavailable"},
            )

    @staticmethod
    async def _continue(request: Request, call_next) -> Response:
        """Hand an authenticated request on with the caller's identity bound for the policies that match on it."""
        from core.governance.caller_identity import bind_identity, identity_from_state, reset_identity

        token = bind_identity(identity_from_state(request.state))
        try:
            return await call_next(request)
        finally:
            reset_identity(token)

    _BUYER_A2A_PATHS: frozenset[str] = frozenset(
        {
            "/api/v1/a2a/message:send",
            "/api/v1/a2a/message:stream",
            "/api/v1/a2a/extendedAgentCard",
        }
    )

    async def dispatch(self, request: Request, call_next) -> Response:
        if request.method == "OPTIONS":
            return await call_next(request)
        # Buyer credentials are never tenant API credentials.
        buyer_auth = request.headers.get("Authorization", "").startswith("Bearer ao_buyer_")
        if buyer_auth and request.url.path not in self._BUYER_A2A_PATHS:
            return JSONResponse(status_code=403, content={"detail": "Buyer credential is A2A-only"})
        if request.url.path in self.EXEMPT_PATHS or request.url.path.startswith(self.EXEMPT_PREFIXES):
            return await call_next(request)

        client_ip = resolve_client_ip(request)

        # Extract token. Explicit Authorization wins over ambient cookies
        # so API keys (ao_sk_...), SDKs, CI, and browser automation are
        # not broken by a stale or unrelated browser cookie jar. Browser
        # UI code no longer injects Authorization, so normal sessions
        # still use the HttpOnly cookie path.
        token = ""
        auth_header = request.headers.get("Authorization", "")
        if not auth_header and request.url.path.startswith(UCP_TRANSACTION_PREFIXES):
            # UCP platforms authenticate with "a reusable api key allocated to the platform by the
            # business" in X-API-Key (UCP REST OpenAPI, x_api_key): the tenant API key the merchant
            # issued, verified exactly like a bearer API key. Only API keys are accepted there.
            presented = request.headers.get(UCP_PLATFORM_KEY_HEADER, "").strip()
            if presented.startswith("ao_sk_"):
                auth_header = f"Bearer {presented}"
        if auth_header:
            if not auth_header.startswith("Bearer "):
                return await self._credential_failure_response(
                    client_ip,
                    "Unsupported Authorization scheme",
                )
            token = auth_header[7:].strip()
            if not token:
                return await self._credential_failure_response(client_ip)
        else:
            token = request.cookies.get("agenticorg_session") or ""
        if not token:
            # Missing credentials are expected for session-discovery probes
            # such as /auth/me on public pages; missing creds must stay 401
            # even if earlier malformed credentials blocked the source IP.
            return JSONResponse(
                status_code=401,
                content={"detail": "Missing session cookie or Authorization header"},
            )
        if token.startswith("ao_buyer_") and (not auth_header or request.url.path not in self._BUYER_A2A_PATHS):
            return JSONResponse(status_code=403, content={"detail": "Buyer credential is A2A-only"})

        # Downstream handlers must operate on the exact credential this
        # middleware authenticated. Re-reading cookies or headers in a route
        # can reverse the precedence above and create a cross-tenant split.
        request.state.auth_token = token
        request.state.auth_source = "authorization" if auth_header else "cookie"

        # Triple-mode: detect token type
        if token.startswith("ao_sk_"):
            return await self._handle_api_key(request, call_next, token, client_ip)
        elif token.startswith("ao_buyer_"):
            return await self._handle_commerce_buyer(request, call_next, token, client_ip)
        elif _is_grantex_token(token):
            return await self._handle_grantex_token(request, call_next, token, client_ip)
        else:
            return await self._handle_legacy_token(request, call_next, token, client_ip)

    async def _handle_commerce_buyer(
        self, request: Request, call_next, token: str, client_ip: str,
    ) -> Response:
        from core.commerce.a2a_buyer_access import resolve_buyer_token

        try:
            identity = await resolve_buyer_token(token)
        except Exception:  # enterprise-gate: broad-except-ok reason=deny-buyer-auth-on-database-failure
            logger.exception("commerce_buyer_credential_lookup_failed")
            return JSONResponse(status_code=503, content={"detail": "Buyer authentication unavailable"})
        if identity is None:
            return await self._credential_failure_response(client_ip, "Invalid or expired buyer credential")
        request.state.claims = {"sub": f"commerce-buyer:{identity.access_id}"}
        request.state.tenant_id = identity.tenant_id
        request.state.scopes = ["commerce:a2a:ask"]
        request.state.agent_id = identity.buyer_agent_id
        request.state.buyer_access_id = identity.access_id
        request.state.buyer_agent_id = identity.buyer_agent_id
        request.state.buyer_merchant_id = identity.merchant_id
        request.state.buyer_seller_agent_id = identity.seller_agent_id
        request.state.auth_mode = "commerce_buyer"
        unavailable = await self._clear_failures_or_503(client_ip)
        if unavailable is not None:
            return unavailable
        return await self._continue(request, call_next)

    async def _handle_api_key(
        self, request: Request, call_next, token: str, client_ip: str
    ) -> Response:
        """Verify an API key (ao_sk_...) against the database."""
        try:
            from datetime import UTC, datetime

            import bcrypt as _bcrypt
            from sqlalchemy import select, update

            from core.database import get_platform_session, get_tenant_session
            from core.models.api_key import APIKey

            prefix = f"ao_sk_{token[6:12]}"

            # Pre-auth prefix lookup (api_keys pre-auth policy): platform context.
            async with get_platform_session() as session:
                result = await session.execute(
                    select(APIKey).where(
                        APIKey.prefix == prefix,
                        APIKey.status == "active",
                    )
                )
                candidates = result.scalars().all()

            def _match() -> Any:
                # bcrypt is CPU-bound (~100ms at cost 12): keep it off the loop.
                for candidate in candidates:
                    if _bcrypt.checkpw(token.encode(), candidate.key_hash.encode()):
                        return candidate
                return None

            matched_key = await asyncio.to_thread(_match) if candidates else None

            if not matched_key:
                return await self._credential_failure_response(
                    client_ip,
                    "Invalid API key",
                )

            # Check expiry
            if matched_key.expires_at and matched_key.expires_at < datetime.now(UTC):
                return await self._credential_failure_response(
                    client_ip,
                    "API key expired",
                )

            # Throttle last_used_at writes to at most once per 60s to avoid
            # per-request DB write amplification on hot API-key traffic.
            now_utc = datetime.now(UTC)
            last_used = getattr(matched_key, "last_used_at", None)
            if last_used is None or (now_utc - last_used).total_seconds() >= 60:
                async with get_tenant_session(matched_key.tenant_id) as session:
                    await session.execute(
                        update(APIKey)
                        .where(APIKey.id == matched_key.id)
                        .values(last_used_at=now_utc)
                    )
                    await session.commit()

            # Set request state
            request.state.claims = {
                "sub": f"apikey:{matched_key.prefix}",
                "agenticorg:tenant_id": str(matched_key.tenant_id),
                "grantex:scopes": matched_key.scopes or [],
            }
            request.state.tenant_id = str(matched_key.tenant_id)
            request.state.scopes = matched_key.scopes or []
            request.state.agent_id = None
            request.state.user_sub = f"apikey:{matched_key.prefix}"
            request.state.api_key_name = matched_key.name
            # The key's identity (not a secret): commerce platforms are bound to the key that called.
            request.state.api_key_id = str(matched_key.id)
            request.state.auth_mode = "api_key"
            from core.insights.runtime_counters import count_security_event

            count_security_event(matched_key.tenant_id, "api_key_used")

            unavailable = await self._clear_failures_or_503(client_ip)
            if unavailable is not None:
                return unavailable
            return await self._continue(request, call_next)

        # enterprise-gate: broad-except-ok reason=api-key-validation-boundary-records-failure-and-returns-401
        except Exception:
            logger.exception("API key validation error")
            return await self._credential_failure_response(
                client_ip,
                "API key validation failed",
            )

    async def _handle_grantex_token(
        self, request: Request, call_next, token: str, client_ip: str
    ) -> Response:
        """Verify a Grantex RS256 grant token and bind it to a registered agent's tenant."""
        try:
            claims = await resolve_grantex_claims(token)
        except GrantexAuthError as exc:
            logger.info("grantex_token_rejected", reason=str(exc))
            return await self._credential_failure_response(
                client_ip,
                "Invalid or expired grant token",
            )
        # enterprise-gate: broad-except-ok reason=grantex-token-validation-boundary-records-failure-and-returns-401
        except Exception:
            logger.exception("grantex_token_validation_error")
            return await self._credential_failure_response(
                client_ip,
                "Invalid or expired grant token",
            )

        request.state.claims = claims
        request.state.tenant_id = claims["agenticorg:tenant_id"]
        request.state.scopes = claims["grantex:scopes"]
        request.state.agent_id = claims["agenticorg:agent_id"]
        request.state.user_sub = claims["sub"]
        request.state.grant_token = token
        request.state.auth_mode = "grantex"

        unavailable = await self._clear_failures_or_503(client_ip)
        if unavailable is not None:
            return unavailable
        return await self._continue(request, call_next)

    async def _handle_legacy_token(
        self, request: Request, call_next, token: str, client_ip: str
    ) -> Response:
        """Verify legacy HS256 JWT (existing auth flow)."""
        try:
            claims = await validate_token(token)
        except ValueError:
            return await self._credential_failure_response(client_ip)
        except (RuntimeError, ConnectionError, OSError):
            logger.warning("auth_state_unavailable_during_token_validation")
            return JSONResponse(
                status_code=503,
                content={"detail": "Authentication state temporarily unavailable"},
            )

        tenant_id = extract_tenant_id(claims)

        # Session revocation: a token is only as valid as its user row.
        # Deactivation / password reset / logout-all set
        # ``users.sessions_invalid_before``; tokens issued before it (or
        # for a non-active user) are rejected even though their signature
        # and expiry are fine.
        rejection = await check_user_session_state(tenant_id, claims)
        if rejection == "unavailable":
            return JSONResponse(
                status_code=503,
                content={"detail": "Session validation temporarily unavailable"},
            )
        if rejection is not None:
            logger.info("legacy_token_rejected", reason=rejection)
            return await self._credential_failure_response(client_ip, "Session is no longer valid")

        request.state.claims = claims
        request.state.tenant_id = tenant_id
        request.state.scopes = extract_scopes(claims)
        request.state.agent_id = claims.get("agenticorg:agent_id")
        request.state.user_sub = claims.get("sub", "")
        request.state.auth_mode = "legacy"

        # NOTE: ``request.path_params`` is always ``{}`` inside
        # BaseHTTPMiddleware (routing has not run yet), so a "tenant
        # mismatch" check here can never fire. Tenant binding is enforced
        # per-route via ``api.deps.get_current_tenant`` / tenant sessions.

        unavailable = await self._clear_failures_or_503(client_ip)
        if unavailable is not None:
            return unavailable
        return await self._continue(request, call_next)

    # Auth failure tracking is now in core.auth_state (Redis-backed)
