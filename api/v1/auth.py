"""Auth endpoints — login (email/password + Google OAuth) + signup + logout."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
import uuid
from collections import defaultdict
from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any

import bcrypt as _bcrypt
from fastapi import APIRouter, HTTPException, Request, Response
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from pydantic import BaseModel
from redis.exceptions import RedisError
from sqlalchemy import func, select

from api.client_ip import client_ip as resolve_client_ip
from api.route_metadata import route_meta
from auth.jwt import blacklist_token, create_access_token, local_issuer, validate_local_token
from auth.mfa_challenges import MAX_GENERATION, MfaChallengeClaims, challenge_generation
from auth.one_time_codes import MFA_CHALLENGE_TTL_SECONDS
from auth.one_time_codes import consume as consume_code
from auth.one_time_codes import issue as issue_code
from core import auth_state
from core.auth_state import invalidate_user_session_state
from core.config import (
    is_strict_runtime_env,
    redis_connection_resilience_kwargs,
    redis_socket_timeout_kwargs,
    redis_url_from_env,
    settings,
)
from core.database import bind_tenant_context, get_platform_session, get_tenant_session
from core.email import send_password_reset_email, send_welcome_email
from core.models.tenant import Tenant
from core.models.user import User
from core.rbac import get_allowed_domains, get_scopes_for_role
from core.seed_tenant import seed_tenant_defaults

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["Auth"])


async def mfa_store[T](operation: Awaitable[T]) -> T:
    """MFA state never falls back to process-local memory on store failures."""
    try:
        async with asyncio.timeout(sum(redis_socket_timeout_kwargs().values())):
            return await operation
    except (RedisError, OSError) as exc:
        raise HTTPException(503, "Two-factor verification is temporarily unavailable") from exc


def mfa_generation(user: User) -> int:
    try:
        return challenge_generation(getattr(user, "mfa_challenge_generation", None))
    except ValueError as exc:
        raise HTTPException(503, "Two-factor verification is temporarily unavailable") from exc


def invalidate_mfa_challenges(user: User) -> None:
    """Caller holds the user row lock through commit, including session issuance."""
    generation = mfa_generation(user)
    if generation == MAX_GENERATION:
        raise HTTPException(503, "Two-factor verification is temporarily unavailable")
    user.mfa_challenge_generation = generation + 1


def _set_session_cookie(response: Response, token: str, max_age_seconds: int) -> None:
    """Set the HttpOnly session cookie + a paired CSRF token cookie.

    SECURITY_AUDIT-2026-04-19 CRITICAL-01 remediation: the access token
    is still returned in the JSON body so that API clients, SDKs, CI,
    and the SSO callback can continue to function, but the browser is
    encouraged to use the cookie. Frontend migration to cookie-only
    happens in a follow-up PR which removes ``localStorage`` writes.

    SEC-2026-05-P1-003 (PR-B): every browser session also gets a
    ``agenticorg_csrf`` cookie. Non-HttpOnly so the SPA can read it and
    echo via ``X-CSRF-Token`` on mutating requests. Enforced by
    ``auth/csrf_middleware.CSRFMiddleware``.
    """
    is_prod = is_strict_runtime_env(os.getenv("AGENTICORG_ENV", settings.env))
    response.set_cookie(
        key="agenticorg_session",
        value=token,
        max_age=max_age_seconds,
        httponly=True,
        secure=is_prod,
        samesite="lax",
        path="/",
    )

    # Pair a CSRF token cookie with every session cookie. The middleware
    # only enforces when BOTH cookies are present, so issuing here ties
    # CSRF protection automatically to the session lifecycle.
    from auth.csrf import generate_csrf_token, set_csrf_cookie  # noqa: PLC0415

    set_csrf_cookie(response, generate_csrf_token(), max_age_seconds=max_age_seconds)


def _clear_session_cookie(response: Response) -> None:
    """Clear the HttpOnly session cookie + paired CSRF cookie on logout."""
    response.delete_cookie(key="agenticorg_session", path="/")
    from auth.csrf import clear_csrf_cookie  # noqa: PLC0415

    clear_csrf_cookie(response)


# Signup rate limiting now in core.auth_state (Redis-backed)


# ---------------------------------------------------------------------------
# Password policy (SOC-2 control)
# ---------------------------------------------------------------------------

def _validate_password(password: str) -> None:
    """Raise HTTPException(400) if password does not meet policy."""
    if (
        len(password) < 8
        or not re.search(r"[A-Z]", password)
        or not re.search(r"[a-z]", password)
        or not re.search(r"[0-9]", password)
    ):
        raise HTTPException(
            status_code=400,
            detail="Password must be at least 8 characters with uppercase, lowercase, and a number",
        )


class LoginRequest(BaseModel):
    email: str
    password: str


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: dict


class MfaChallengeResponse(BaseModel):
    """Password or Google accepted; a code from the user's authenticator app is still due."""

    mfa_required: bool = True
    mfa_challenge: str
    expires_in: int


class SignupRequest(BaseModel):
    org_name: str
    admin_name: str
    admin_email: str
    password: str


async def _hash_password(password: str) -> str:
    """bcrypt cost-12 hashing is CPU-bound (~250ms): keep it off the event loop."""
    return await asyncio.to_thread(
        lambda: _bcrypt.hashpw(password.encode(), _bcrypt.gensalt(rounds=12)).decode()
    )


async def _verify_password(password: str, password_hash: str) -> bool:
    return await asyncio.to_thread(_bcrypt.checkpw, password.encode(), password_hash.encode())


def _make_slug(name: str) -> str:
    """Generate a URL-safe slug from an organization name."""
    slug = name.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug)
    return slug.strip("-")



async def _seed_tenant_defaults_isolated(
    tenant_id: uuid.UUID,
    *,
    only_if_empty: bool,
    trigger: str,
) -> None:
    """Seed built-in connectors/agents/templates in the tenant's RLS context.

    Production 2026-09-14: ``agents``/``connectors``/``prompt_templates`` are
    FORCE ROW LEVEL SECURITY (v6z16). Seeding ran on the credential session,
    which has no ``agenticorg.tenant_id``: the agent count always read 0, the
    connector INSERT violated the policy, and the flush rollback expired the
    session's User/Tenant objects so the error handler itself raised
    PendingRollbackError. Every admin password login and every new-org
    signup returned HTTP 500.

    Seeding now runs in its own ``get_tenant_session`` after the caller's
    tenant/user rows are committed, so a seeding failure can never poison
    the credential transaction. It is a best-effort sidecar: a failure is
    logged and login/signup continue with an unseeded tenant.
    """
    from core.models.agent import Agent

    tenant_ref = str(tenant_id)
    try:
        async with get_tenant_session(tenant_id) as seed_session:
            if only_if_empty:
                existing = await seed_session.execute(
                    select(func.count()).select_from(Agent).where(Agent.tenant_id == tenant_id)
                )
                if (existing.scalar() or 0) > 0:
                    return
            await seed_tenant_defaults(seed_session, tenant_id)
        logger.info("Seeded tenant defaults (%s) for tenant %s", trigger, tenant_ref)
    # enterprise-gate: broad-except-ok reason=default-seeding-failure-degrades-to-unseeded-tenant
    except Exception:
        logger.exception("Tenant default seeding (%s) failed for tenant %s", trigger, tenant_ref)

@router.post("/signup", response_model=LoginResponse, status_code=201)
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:auth.signup",
    rate_limit="auth-signup",
    idempotency="unique-admin-email-and-generated-tenant",
    audit_event="auth.signup",
    public_reason="auth-bootstrap-rate-limited-password-policy",
)
async def signup(body: SignupRequest, request: Request, response: Response):
    """Register a new organization and admin user."""
    # Rate-limit signups per IP (Redis-backed)
    client_ip = resolve_client_ip(request)
    from core.auth_state import check_signup_rate
    if await check_signup_rate(client_ip):
        raise HTTPException(status_code=429, detail="Too many signup attempts — try again later")

    # Password policy
    _validate_password(body.password)
    admin_email = body.admin_email.strip().lower()

    # Platform context: the global e-mail / slug uniqueness checks and the
    # tenant INSERT precede any tenant boundary.
    async with get_platform_session() as session:
        # Check email not already registered globally (case-insensitive:
        # rows created before normalisation may carry mixed case).
        existing = await session.execute(
            select(User).where(func.lower(User.email) == admin_email)
        )
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=409, detail="Email already registered")

        # Generate slug and ensure uniqueness
        slug = _make_slug(body.org_name)
        slug_check = await session.execute(
            select(Tenant).where(Tenant.slug == slug)
        )
        if slug_check.scalar_one_or_none():
            slug = f"{slug}-{uuid.uuid4().hex[:6]}"

        # Create tenant
        tenant = Tenant(
            id=uuid.uuid4(),
            name=body.org_name,
            slug=slug,
            settings={"onboarding_complete": False, "onboarding_step": 1},
        )
        session.add(tenant)
        await session.flush()

        # From here on every row is tenant-scoped (users WITH CHECK, seeded
        # agents / prompt templates): bind the new tenant's RLS context.
        await bind_tenant_context(session, tenant.id)

        # Create admin user
        pw_hash = await _hash_password(body.password)
        user = User(
            id=uuid.uuid4(),
            tenant_id=tenant.id,
            email=admin_email,
            name=body.admin_name,
            role="admin",
            domain="all",
            password_hash=pw_hash,
            status="active",
        )
        session.add(user)
        await session.flush()

        await session.commit()
        await session.refresh(tenant)
        await session.refresh(user)

    # Seed built-in agents and prompt templates for the new org, in the new
    # tenant's RLS context and after the tenant/user rows are committed.
    await _seed_tenant_defaults_isolated(tenant.id, only_if_empty=False, trigger="signup")

    # Build JWT
    token = create_access_token(
        data={
            "sub": user.email,
            "agenticorg:user_id": str(user.id),
            "agenticorg:tenant_id": str(user.tenant_id),
            "grantex:scopes": get_scopes_for_role(user.role),
            "name": user.name,
            "role": user.role,
            "domain": user.domain,
            "agenticorg:domains": get_allowed_domains(user.role, user.domain),
        },
        expires_minutes=getattr(settings, "token_ttl_minutes", 60),
    )

    # Send welcome email (non-blocking)
    try:
        await asyncio.to_thread(
            send_welcome_email,
            body.admin_email,
            body.org_name,
            body.admin_name,
        )
    # enterprise-gate: broad-except-ok reason=welcome-email-sidecar-failure-does-not-affect-auth-token
    except Exception:
        logger.exception("Welcome email failed but signup succeeded")

    _set_session_cookie(response, token, getattr(settings, "token_ttl_minutes", 60) * 60)
    return LoginResponse(
        access_token=token,
        user={
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "domain": user.domain,
            "tenant_id": str(user.tenant_id),
            "org_name": tenant.name,
            "org_slug": tenant.slug,
            "onboarding_complete": tenant.settings.get("onboarding_complete", False),
        },
    )


_login_attempts: dict[str, list[float]] = defaultdict(list)
_LOGIN_MAX = 5
_LOGIN_WINDOW = 60  # 1 minute

# Redis-backed throttling (cross-pod consistent)
_throttle_redis = None


def _auth_state_strict() -> bool:
    """Is strict multi-replica auth-state enforcement enabled?

    Mirrors ``core.auth_state._strict``: the env override OR a strict runtime
    env (production/staging) — so prod never silently degrades to in-memory.
    """
    env_override = os.getenv("AGENTICORG_AUTH_STATE_STRICT", "").lower() in ("1", "true", "yes")
    env = getattr(settings, "env", "development")
    runtime_env = env if isinstance(env, str) else "development"
    return env_override or is_strict_runtime_env(runtime_env)


async def _get_throttle_redis():
    """Lazy-init async Redis client for login throttling.

    Strict mode (AGENTICORG_AUTH_STATE_STRICT=1): raise if Redis is
    unreachable — the login throttle MUST be cross-replica consistent
    in production, otherwise an attacker spreads attempts across pods.
    """
    global _throttle_redis
    if _throttle_redis is not None:
        return _throttle_redis
    try:
        import redis.asyncio as aioredis

        url = redis_url_from_env(default_db=0)
        _throttle_redis = aioredis.from_url(
            url,
            decode_responses=True,
            **redis_socket_timeout_kwargs(),
            **redis_connection_resilience_kwargs(),
        )
        await _throttle_redis.ping()
        return _throttle_redis
    # enterprise-gate: broad-except-ok reason=login-throttle-strict-runtime-reraises-redis-unavailable
    except Exception as exc:
        if _auth_state_strict():
            logger.error(
                "Login throttle requires Redis in strict mode — refusing "
                "to degrade to in-memory fallback (%s)",
                exc,
            )
            raise
        logger.warning(
            "Login throttle Redis unavailable, using in-memory fallback "
            "(single-replica only; set AGENTICORG_AUTH_STATE_STRICT=1 "
            "for multi-replica enforcement): %s",
            exc,
        )
        _throttle_redis = None
        return None


async def _check_rate_limit(client_ip: str) -> bool:
    """Check and increment login rate limit. Returns True if blocked."""
    strict = _auth_state_strict()
    redis = await _get_throttle_redis()
    if redis:
        try:
            key = f"auth:login_attempts:{client_ip}"
            count = await redis.incr(key)
            if count == 1:
                await redis.expire(key, _LOGIN_WINDOW)
            return count > _LOGIN_MAX
        # enterprise-gate: broad-except-ok reason=login-throttle-strict-runtime-reraises-redis-errors
        except Exception as exc:
            if strict:
                raise RuntimeError(
                    f"Login throttle Redis read/write failed in strict mode: {exc}"
                ) from exc
            logger.warning("Redis throttle unavailable, using in-memory fallback (%s)", exc)
    elif strict:
        raise RuntimeError(
            "Login throttle requires Redis in strict mode "
            "(AGENTICORG_AUTH_STATE_STRICT=1)"
        )
    # In-memory fallback (non-strict only)
    now = time.time()
    _login_attempts[client_ip] = [
        t for t in _login_attempts[client_ip] if now - t < _LOGIN_WINDOW
    ]
    if len(_login_attempts[client_ip]) >= _LOGIN_MAX:
        return True
    _login_attempts[client_ip].append(now)
    return False


async def _clear_rate_limit(client_ip: str) -> None:
    """Clear login throttle state after a successful credential check."""
    strict = _auth_state_strict()
    redis = await _get_throttle_redis()
    if redis:
        try:
            await redis.delete(f"auth:login_attempts:{client_ip}")
            return
        # enterprise-gate: broad-except-ok reason=login-throttle-clear-strict-runtime-reraises-redis-errors
        except Exception as exc:
            if strict:
                raise RuntimeError(
                    f"Login throttle Redis clear failed in strict mode: {exc}"
                ) from exc
            logger.warning("Redis throttle clear unavailable, using in-memory fallback (%s)", exc)
    elif strict:
        raise RuntimeError(
            "Login throttle requires Redis in strict mode "
            "(AGENTICORG_AUTH_STATE_STRICT=1)"
        )
    _login_attempts.pop(client_ip, None)


def mfa_enrolled(user: User) -> bool:
    """A confirmed authenticator enrolment; the bare legacy flag is not enough."""
    return bool(user.mfa_enabled and user.mfa_totp_secret)


# Set (to true) only on a session minted right after a successful second factor
# (authenticator or recovery code, ``POST /auth/mfa/verify``). Password-only,
# Google-only and SSO sessions never carry it, nor do sessions minted before the
# user enrolled. Surfaces that need a verified second factor (the platform
# view) require it; the token TTL bounds how old that verification can be.
MFA_CLAIM = "agenticorg:mfa"


def session_token_for(user: User, *, mfa_verified: bool = False) -> str:
    data: dict[str, Any] = {
        "sub": user.email,
        "agenticorg:user_id": str(user.id),
        "agenticorg:tenant_id": str(user.tenant_id),
        "grantex:scopes": get_scopes_for_role(user.role),
        "name": user.name,
        "role": user.role,
        "domain": user.domain,
        "agenticorg:domains": get_allowed_domains(user.role, user.domain),
    }
    if mfa_verified:
        data[MFA_CLAIM] = True
    return create_access_token(data=data, expires_minutes=getattr(settings, "token_ttl_minutes", 60))


def session_completed_mfa(claims: dict[str, Any] | None) -> bool:
    """The session was minted by this service right after a successful second factor."""
    if not isinstance(claims, dict):
        return False
    return claims.get(MFA_CLAIM) is True and claims.get("iss") == local_issuer()


def start_session(
    response: Response, user: User, tenant_settings: dict | None, *, mfa_verified: bool = False
) -> LoginResponse:
    """Mint the session cookie and the login body for a fully authenticated user."""
    token = session_token_for(user, mfa_verified=mfa_verified)
    _set_session_cookie(response, token, getattr(settings, "token_ttl_minutes", 60) * 60)
    return LoginResponse(
        access_token=token,
        user={
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "domain": user.domain,
            "tenant_id": str(user.tenant_id),
            "onboarding_complete": (tenant_settings or {}).get("onboarding_complete", False),
        },
    )


async def issue_mfa_challenge(user: User, method: str) -> MfaChallengeResponse:
    """First factor passed: hold the session back until the authenticator code arrives.

    The challenge is an opaque one-time code in Redis (never a JWT), bound to
    this user and tenant, valid for five minutes and consumed on success.
    """
    payload = MfaChallengeClaims(
        version=1, user_id=user.id, tenant_id=user.tenant_id, method=method, generation=mfa_generation(user)
    ).model_dump_json()
    challenge = await mfa_store(issue_code("mfa", payload, MFA_CHALLENGE_TTL_SECONDS))
    return MfaChallengeResponse(mfa_challenge=challenge, expires_in=MFA_CHALLENGE_TTL_SECONDS)


@router.post("/login", response_model=LoginResponse | MfaChallengeResponse)
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:auth.login",
    rate_limit="auth-login",
    idempotency="credential-check-creates-session",
    audit_event="auth.login",
    public_reason="auth-bootstrap-rate-limited-credentials",
)
async def login(body: LoginRequest, request: Request, response: Response):
    # Rate-limit login attempts per IP (Redis-backed, in-memory fallback)
    client_ip = resolve_client_ip(request)
    if await _check_rate_limit(client_ip):
        raise HTTPException(status_code=429, detail="Too many login attempts — try again in 1 minute")

    email = body.email.strip().lower()
    # Login by e-mail happens before a tenant is known: platform context
    # (the pre-auth ``users`` policy allows the no-tenant lookup).
    async with get_platform_session() as session:
        result = await session.execute(
            select(User).where(func.lower(User.email) == email, User.status == "active")
        )
        users = result.scalars().all()
        # Email is not a safe tenant identity: the same address may exist in
        # multiple organizations. Refuse ambiguous credentials instead of
        # selecting an arbitrary tenant or raising MultipleResultsFound.
        if len(users) > 1:
            raise HTTPException(status_code=401, detail="Invalid email or password")
        user = users[0] if users else None
        if not user or not user.password_hash:
            raise HTTPException(status_code=401, detail="Invalid email or password")
        if not await _verify_password(body.password, user.password_hash):
            from core.insights.runtime_counters import count_security_event

            count_security_event(user.tenant_id, "login_failed")
            raise HTTPException(status_code=401, detail="Invalid email or password")
        # Fetch tenant for onboarding status
        tenant_result = await session.execute(
            select(Tenant).where(Tenant.id == user.tenant_id)
        )
        tenant = tenant_result.scalar_one_or_none()

    # Auto-seed defaults for orgs created before the seed feature was added.
    if tenant and user.role == "admin":
        await _seed_tenant_defaults_isolated(user.tenant_id, only_if_empty=True, trigger="login")

    if mfa_enrolled(user):
        return await issue_mfa_challenge(user, "password")
    await _clear_rate_limit(client_ip)
    return start_session(response, user, tenant.settings if tenant else {})


class GoogleLoginRequest(BaseModel):
    credential: str  # Google ID token from Sign In With Google


@router.post("/google", response_model=LoginResponse | MfaChallengeResponse)
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:auth.google",
    rate_limit="auth-login",
    idempotency="google-id-token-email-upsert",
    audit_event="auth.google_login",
    public_reason="google-id-token-verification",
)
async def google_login(body: GoogleLoginRequest, response: Response):
    """Verify Google ID token, find-or-create user, return JWT."""
    client_id = settings.google_oauth_client_id
    if not client_id:
        raise HTTPException(status_code=501, detail="Google login not configured")

    try:
        # Google's verifier fetches its certs with a blocking HTTP client.
        idinfo = await asyncio.to_thread(
            google_id_token.verify_oauth2_token,
            body.credential,
            google_requests.Request(),
            client_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=401, detail=f"Invalid Google token: {e}") from None

    email = (idinfo.get("email") or "").strip().lower()
    name = idinfo.get("name", email.split("@")[0])

    if not email:
        raise HTTPException(status_code=401, detail="Google token missing email")
    # An unverified Google e-mail proves nothing about ownership of the
    # address that keys the account lookup below.
    if not idinfo.get("email_verified"):
        raise HTTPException(status_code=401, detail="Google account email is not verified")

    # Find or create user (pre-tenant lookup by e-mail: platform context)
    new_google_tenant_id: uuid.UUID | None = None
    async with get_platform_session() as session:
        result = await session.execute(select(User).where(func.lower(User.email) == email))
        users = result.scalars().all()
        if len(users) > 1:
            raise HTTPException(
                status_code=409,
                detail="This email is associated with multiple organizations; use organization SSO.",
            )
        user = users[0] if users else None
        # Mirror the password path: pending invites and deactivated members
        # must not obtain a session (nor a fresh tenant) via Google.
        if user is not None and user.status != "active":
            raise HTTPException(status_code=401, detail="Account is not active")

        if not user:
            # Create a NEW tenant for this Google user (no cross-tenant leakage)
            org_name = f"{name}'s Organization"
            slug = _make_slug(org_name)
            slug_check = await session.execute(
                select(Tenant).where(Tenant.slug == slug)
            )
            if slug_check.scalar_one_or_none():
                slug = f"{slug}-{uuid.uuid4().hex[:6]}"

            tenant = Tenant(
                id=uuid.uuid4(),
                name=org_name,
                slug=slug,
                settings={"onboarding_complete": False, "onboarding_step": 1},
            )
            session.add(tenant)
            await session.flush()
            await bind_tenant_context(session, tenant.id)

            user = User(
                id=uuid.uuid4(),
                tenant_id=tenant.id,
                email=email,
                name=name,
                role="admin",
                domain="all",
                status="active",
            )
            session.add(user)
            await session.flush()

            await session.commit()
            await session.refresh(user)
            new_google_tenant_id = tenant.id
            tenant_settings: dict[str, Any] = dict(tenant.settings or {})
        else:
            tenant_row = (
                await session.execute(select(Tenant).where(Tenant.id == user.tenant_id))
            ).scalar_one_or_none()
            tenant_settings = dict(tenant_row.settings or {}) if tenant_row is not None else {}

    if new_google_tenant_id is not None:
        await _seed_tenant_defaults_isolated(new_google_tenant_id, only_if_empty=False, trigger="google_signup")

    if mfa_enrolled(user):
        return await issue_mfa_challenge(user, "google")
    token = session_token_for(user)
    _set_session_cookie(response, token, getattr(settings, "token_ttl_minutes", 60) * 60)
    return LoginResponse(
        access_token=token,
        user={
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "domain": user.domain,
            "tenant_id": str(user.tenant_id),
            "onboarding_complete": tenant_settings.get("onboarding_complete", False),
        },
    )


class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    # Reset links have used opaque one-time codes since MEDIUM-10. Legacy
    # raw JWT links expired within one hour, so retaining that input path now
    # only creates a replayable credential surface.
    code: str
    password: str


# Rate limiting for password reset: max 3 per email per hour AND a per-IP
# ceiling, both Redis-backed via core.auth_state (in-memory only in relaxed
# env, strict env fails closed with 503 like login throttling).
_RESET_MAX = 3
_RESET_IP_MAX = 20
_RESET_WINDOW = 3600  # 1 hour


@router.post("/forgot-password")
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:auth.password_reset.request",
    rate_limit="auth-password-reset",
    idempotency="email-reset-request-enumeration-safe",
    audit_event="auth.password_reset.requested",
    public_reason="password-reset-bootstrap-rate-limited",
)
async def forgot_password(body: ForgotPasswordRequest, request: Request):
    """Send a password reset link if the email is registered."""
    email = body.email.strip().lower()

    # Rate-limit per IP and per email (cross-replica).
    client_ip = resolve_client_ip(request)
    try:
        ip_blocked = await auth_state.check_window_rate("reset_ip", client_ip, _RESET_IP_MAX, _RESET_WINDOW)
        email_blocked = await auth_state.check_window_rate(
            "reset_email", hashlib.sha256(email.encode()).hexdigest(), _RESET_MAX, _RESET_WINDOW
        )
    except RuntimeError as exc:
        logger.error("Password reset throttle unavailable in strict mode: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc
    if ip_blocked or email_blocked:
        # Still return success to avoid email enumeration
        return {"status": "ok", "message": "If that email is registered, a reset link has been sent."}

    async with get_platform_session() as session:
        result = await session.execute(
            select(User).where(func.lower(User.email) == email, User.status == "active")
        )
        users = result.scalars().all()
        # Preserve enumeration-safe behavior while avoiding an ambiguous
        # tenant selection for duplicate addresses.
        user = users[0] if len(users) == 1 else None

    # Always return the same response to prevent email enumeration
    if user:
        reset_token = create_access_token(
            data={
                "sub": user.email,
                "agenticorg:tenant_id": str(user.tenant_id),
                "agenticorg:reset": True,
            },
            expires_minutes=60,
        )
        # MEDIUM-10: opaque one-time code in URL, JWT stays server-side.
        code = await issue_code("reset", reset_token, ttl_seconds=60 * 60)
        app_url = os.getenv("AGENTICORG_APP_URL", "https://app.agenticorg.ai")
        reset_link = f"{app_url}/reset-password?code={code}"
        try:
            await asyncio.to_thread(send_password_reset_email, user.email, reset_link)
        # enterprise-gate: broad-except-ok reason=password-reset-email-failure-keeps-enumeration-safe-response
        except Exception:
            logger.exception("Password reset email failed for user")

    return {"status": "ok", "message": "If that email is registered, a reset link has been sent."}


@router.post("/reset-password")
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:auth.password_reset.consume",
    rate_limit="auth-password-reset",
    idempotency="one-time-reset-code-consumption",
    audit_event="auth.password_reset.completed",
    public_reason="one-time-reset-code-validated",
)
async def reset_password(body: ResetPasswordRequest):
    """Consume a one-time reset code and set a new password."""
    token_value = await consume_code("reset", body.code)
    if not token_value:
        raise HTTPException(status_code=400, detail="Reset link is invalid or expired")
    try:
        claims = validate_local_token(token_value)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid or expired reset token: {e}") from None

    if not claims.get("agenticorg:reset"):
        raise HTTPException(status_code=400, detail="Token is not a password reset token")

    _validate_password(body.password)

    email = claims.get("sub")
    if not email:
        raise HTTPException(status_code=400, detail="Invalid reset token — missing user")

    try:
        tenant_id = uuid.UUID(str(claims.get("agenticorg:tenant_id", "")))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid reset token - missing tenant") from None

    async with get_tenant_session(tenant_id) as session:
        result = await session.execute(
            select(User).where(
                User.tenant_id == tenant_id,
                User.email == email,
                User.status == "active",
            ).with_for_update()
        )
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        user.password_hash = await _hash_password(body.password)
        # A password reset invalidates every session issued before it
        # (stolen-credential recovery). Enforced by the auth middleware.
        user.sessions_invalid_before = datetime.now(UTC)
        invalidate_mfa_challenges(user)
        session.add(user)
        await session.commit()

    await invalidate_user_session_state(str(tenant_id), email)
    return {"status": "ok", "message": "Password has been reset. You can now sign in."}


@router.post("/logout")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="auth.session.logout",
    rate_limit="auth-mutating",
    idempotency="token-blacklist-idempotent",
    audit_event="auth.logout",
)
async def logout(request: Request, response: Response):
    """Blacklist the current token and clear the session cookie."""
    # Use the exact credential accepted by middleware. Explicit bearer auth
    # intentionally wins over an ambient cookie across the rest of the app.
    token = getattr(request.state, "auth_token", "")
    if not isinstance(token, str) or not token:
        raise HTTPException(status_code=401, detail="Missing session cookie or Authorization header")
    # Non-session credentials (API keys, Grantex grant tokens, buyer tokens)
    # are not honoured through the local session JWT blacklist, so reporting
    # "logged_out" would be false.
    auth_mode = getattr(request.state, "auth_mode", "")
    if token.startswith(("ao_sk_", "ao_buyer_")) or auth_mode in {"api_key", "grantex", "commerce_buyer"}:
        raise HTTPException(
            status_code=400,
            detail="Logout applies to session tokens only; revoke API keys or grants via their management endpoints",
        )
    try:
        await blacklist_token(token)
    # enterprise-gate: broad-except-ok reason=logout-must-map-any-revocation-store-failure-to-retryable-503
    except Exception as exc:
        logger.error("Session revocation failed; refusing to report logout success")
        raise HTTPException(status_code=503, detail="Unable to revoke session; please retry") from exc
    from core.insights.runtime_counters import count_security_event

    count_security_event(getattr(request.state, "tenant_id", None), "session_revoked")
    _clear_session_cookie(response)
    return {"status": "logged_out"}


@router.post("/logout-all")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="auth.session.logout",
    rate_limit="auth-mutating",
    idempotency="session-watermark-monotonic",
    audit_event="auth.logout_all",
)
async def logout_all(request: Request, response: Response):
    """Revoke every session of the current user (all devices, all replicas).

    Sets ``users.sessions_invalid_before`` to now; the auth middleware then
    rejects any legacy JWT issued before that instant. The blacklist is
    per-token and cannot express "everything issued so far" — this can.
    """
    if getattr(request.state, "auth_mode", "") != "legacy":
        raise HTTPException(
            status_code=400,
            detail="Logout applies to session tokens only; revoke API keys via the API key management endpoint",
        )
    claims = getattr(request.state, "claims", None)
    tenant_value = getattr(request.state, "tenant_id", "")
    email = claims.get("sub", "") if isinstance(claims, dict) else ""
    if not tenant_value or not isinstance(email, str) or not email:
        raise HTTPException(401, "Missing authenticated session context")
    try:
        tenant_id = uuid.UUID(str(tenant_value))
    except (TypeError, ValueError):
        raise HTTPException(401, "Invalid authenticated tenant context") from None

    async with get_tenant_session(tenant_id) as session:
        result = await session.execute(
            select(User).where(User.tenant_id == tenant_id, User.email == email).with_for_update()
        )
        user = result.scalar_one_or_none()
        if user is None:
            raise HTTPException(401, "User not found")
        user.sessions_invalid_before = datetime.now(UTC)
        invalidate_mfa_challenges(user)
        session.add(user)
        await session.commit()

    await invalidate_user_session_state(str(tenant_id), email)
    from core.insights.runtime_counters import count_security_event

    count_security_event(tenant_id, "session_revoked")
    _clear_session_cookie(response)
    return {"status": "logged_out_all"}


@router.get("/me")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="auth.session.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="auth.me.read",
)
async def get_current_user_profile(request: Request):
    """Return the current authenticated user's profile from the JWT.

    Used by the frontend after SSO login to hydrate the session. The
    claims are already verified by the auth middleware — we just decode
    and return them in the shape the UI expects.
    """
    # The middleware has already validated one credential (explicit bearer
    # wins over an ambient cookie) and established its tenant boundary.
    claims = getattr(request.state, "claims", None)
    tenant_value = getattr(request.state, "tenant_id", "")
    if not isinstance(claims, dict) or not tenant_value:
        raise HTTPException(401, "Missing authenticated session context")
    try:
        tenant_id = uuid.UUID(str(tenant_value))
    except (TypeError, ValueError):
        raise HTTPException(401, "Invalid authenticated tenant context") from None

    # Hydrate from the DB so we get the latest role/domain/name
    email = claims.get("sub", "")
    user_id_value = claims.get("agenticorg:user_id")
    user_id = None
    if user_id_value:
        try:
            user_id = uuid.UUID(str(user_id_value))
        except (TypeError, ValueError):
            raise HTTPException(401, "Invalid authenticated user context") from None

    async with get_tenant_session(tenant_id) as session:
        user_filters = [User.tenant_id == tenant_id, User.status == "active"]
        user_filters.append(User.id == user_id if user_id else User.email == email)
        result = await session.execute(select(User).where(*user_filters))
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(404, "User not found")

        tenant_result = await session.execute(select(Tenant).where(Tenant.id == tenant_id))
        tenant = tenant_result.scalar_one_or_none()

    # Read onboarding_complete from tenant settings — must match /login and
    # /signup so routing is identical across all session hydration paths.
    # Fail closed: default to False on missing tenant or lookup failure so
    # the UI guides the user through onboarding rather than silently skipping.
    onboarding_complete = bool(
        tenant and (tenant.settings or {}).get("onboarding_complete", False)
    )

    return {
        "user_id": str(user.id),
        "tenant_id": str(user.tenant_id),
        "email": user.email,
        "name": user.name,
        "role": user.role,
        "domain": user.domain,
        "mfa_enabled": user.mfa_enabled,
        "org_name": tenant.name if tenant else None,
        "onboarding_complete": onboarding_complete,
    }


@router.get("/config")
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:auth.config",
    rate_limit="public-read",
    idempotency="read-only",
    audit_event="auth.config.read",
    public_reason="auth-bootstrap-config-no-tenant-data",
)
async def auth_config():
    """Return public auth configuration (Google Client ID, etc.)."""
    return {
        "google_client_id": settings.google_oauth_client_id or None,
    }
