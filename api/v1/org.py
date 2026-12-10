"""Organization management endpoints for profile, members, invites, and onboarding."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from datetime import UTC, datetime

import bcrypt as _bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from jwt import PyJWTError
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from api.deps import ActiveHumanAdmin, get_active_human_admin, require_tenant_admin
from api.route_metadata import route_meta
from auth.jwt import create_access_token, validate_local_token
from auth.one_time_codes import consume as consume_code
from auth.one_time_codes import issue as issue_code
from auth.one_time_codes import peek as peek_code
from core.auth_state import invalidate_user_session_state
from core.config import settings
from core.database import get_tenant_session
from core.email import send_invite_email
from core.models.tenant import Tenant
from core.models.user import User

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/org", tags=["Organization"])


def _get_tenant_id(request: Request) -> str:
    """Extract tenant_id from authenticated request state."""
    tid = getattr(request.state, "tenant_id", None)
    if not tid:
        raise HTTPException(status_code=401, detail="Missing tenant context")
    return tid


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


def _decode_invite_claims(token: str) -> dict:
    """Validate an invite token and return its claims."""
    try:
        claims = validate_local_token(token)
    except (ValueError, PyJWTError) as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid or expired invite token: {e}",
        ) from None

    if not claims.get("agenticorg:invite"):
        raise HTTPException(status_code=400, detail="Token is not an invite token")
    if not claims.get("agenticorg:user_id"):
        raise HTTPException(status_code=400, detail="Invalid invite token - missing user ID")
    return claims


def _invite_tenant_id(claims: dict) -> uuid.UUID:
    """Tenant the invite was minted for — the RLS scope for accept/preview."""
    try:
        return uuid.UUID(str(claims.get("agenticorg:tenant_id") or ""))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid invite token - missing tenant") from None


class InviteRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    name: str = Field(default="", max_length=255)
    role: str = Field(default="analyst", max_length=50)
    domain: str | None = Field(default=None, max_length=50)


class AcceptInviteRequest(BaseModel):
    # One of ``token`` (legacy raw JWT) or ``code`` (opaque one-time
    # code, preferred per MEDIUM-10) must be present.
    token: str | None = None
    code: str | None = None
    name: str | None = None
    password: str


class OnboardingUpdate(BaseModel):
    onboarding_step: int | None = None
    onboarding_complete: bool | None = None


@router.get("/profile", dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="org.profile.read.admin",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="org.profile.read",
)
async def get_profile(request: Request):
    """Return tenant info and settings for the current user's organization."""
    tenant_id = _get_tenant_id(request)
    async with get_tenant_session(uuid.UUID(tenant_id)) as session:
        result = await session.execute(
            select(Tenant).where(Tenant.id == uuid.UUID(tenant_id))
        )
        tenant = result.scalar_one_or_none()
    if not tenant:
        raise HTTPException(status_code=404, detail="Organization not found")
    return {
        "id": str(tenant.id),
        "name": tenant.name,
        "slug": tenant.slug,
        "plan": tenant.plan,
        "data_region": tenant.data_region,
        "settings": tenant.settings,
        "created_at": tenant.created_at.isoformat() if tenant.created_at else None,
    }


@router.get("/members", dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="org.members.read.admin",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="org.members.list",
)
async def list_members(request: Request):
    """List all users in the current tenant."""
    tenant_id = _get_tenant_id(request)
    async with get_tenant_session(uuid.UUID(tenant_id)) as session:
        result = await session.execute(
            select(User).where(
                User.tenant_id == uuid.UUID(tenant_id),
                User.status != "deleted",
            )
        )
        users = result.scalars().all()
    return [
        {
            "id": str(u.id),
            "email": u.email,
            "name": u.name,
            "role": u.role,
            "domain": u.domain,
            "status": u.status,
            "mfa_enabled": bool(u.mfa_enabled and u.mfa_totp_secret),
            "created_at": u.created_at.isoformat() if u.created_at else None,
        }
        for u in users
    ]


@router.post("/invite", status_code=201, dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="org.members.invite.admin",
    rate_limit="admin-mutating",
    idempotency="tenant-email-pending-invite",
    audit_event="org.members.invite",
)
async def invite_member(body: InviteRequest, request: Request):
    """Create a pending user and send an invite email with a JWT token."""
    allowed_invite_roles = {"admin", "domain_lead", "analyst", "auditor", "developer"}
    if body.role not in allowed_invite_roles:
        raise HTTPException(
            400,
            f"Invalid role: {body.role}. Allowed: {', '.join(sorted(allowed_invite_roles))}",
        )

    tenant_id = _get_tenant_id(request)
    inviter_email = getattr(request.state, "user_sub", "unknown")
    email = body.email.strip().lower()

    async with get_tenant_session(uuid.UUID(tenant_id)) as session:
        existing = await session.execute(
            select(User).where(
                User.tenant_id == uuid.UUID(tenant_id),
                func.lower(User.email) == email,
            )
        )
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=409, detail="User already exists in organization")

        tenant_result = await session.execute(
            select(Tenant).where(Tenant.id == uuid.UUID(tenant_id))
        )
        tenant = tenant_result.scalar_one_or_none()
        if not tenant:
            raise HTTPException(status_code=404, detail="Organization not found")

        user = User(
            id=uuid.uuid4(),
            tenant_id=uuid.UUID(tenant_id),
            email=email,
            name=body.name or email.split("@")[0],
            role=body.role,
            domain=body.domain,
            status="pending",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)

    invite_token = create_access_token(
        data={
            "sub": email,
            "agenticorg:tenant_id": tenant_id,
            "agenticorg:invite": True,
            "agenticorg:user_id": str(user.id),
        },
        expires_minutes=1440,
    )

    # MEDIUM-10: put only an opaque short code in the email URL; keep
    # the JWT on the server behind a Redis key with matching TTL.
    code = await issue_code("invite", invite_token, ttl_seconds=1440 * 60)

    app_url = os.getenv("AGENTICORG_APP_URL", "https://app.agenticorg.ai")
    invite_link = f"{app_url}/accept-invite?code={code}"

    try:
        await asyncio.to_thread(
            send_invite_email,
            email,
            tenant.name,
            inviter_email,
            body.role,
            invite_link,
        )
    # enterprise-gate: broad-except-ok reason=invite-email-sidecar-failure-keeps-user-created
    except Exception:
        logger.exception("Invite email failed but user was created")

    return {
        "status": "invited",
        "user_id": str(user.id),
        "email": email,
        "invite_link": invite_link,
    }


@router.get("/invite-info")
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:org.invite.preview",
    rate_limit="auth-invite",
    idempotency="read-only-invite-code-peek",
    audit_event="org.invite.preview",
    public_reason="one-time-invite-code-preview",
)
async def get_invite_info(token: str | None = None, code: str | None = None):
    """Return invite metadata for the accept-invite screen.

    Accepts either a legacy ``token`` (raw JWT) or — preferred — a
    short opaque ``code`` issued by ``POST /org/invite``. The code
    form leaks no session material into URLs or referrer chains.
    """
    if code and not token:
        token_from_code = await peek_code("invite", code)
        if not token_from_code:
            raise HTTPException(status_code=400, detail="Invite link is invalid or expired")
        token = token_from_code
    if not token:
        raise HTTPException(status_code=400, detail="Missing invite code")
    claims = _decode_invite_claims(token)
    user_id = claims["agenticorg:user_id"]

    async with get_tenant_session(_invite_tenant_id(claims)) as session:
        result = await session.execute(
            select(User, Tenant)
            .join(Tenant, Tenant.id == User.tenant_id)
            .where(User.id == uuid.UUID(user_id))
        )
        row = result.first()
        if not row:
            raise HTTPException(status_code=404, detail="Invited user not found")

        user, tenant = row
        if user.status != "pending":
            raise HTTPException(status_code=409, detail="Invitation is no longer valid")
        return {
            "org_name": tenant.name,
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "status": user.status,
        }


@router.post("/accept-invite")
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:org.invite.accept",
    rate_limit="auth-invite",
    idempotency="one-time-invite-code-consumption",
    audit_event="org.invite.accepted",
    public_reason="one-time-invite-code-validated",
)
async def accept_invite(body: AcceptInviteRequest, response: Response):
    """Validate invite (code or legacy JWT), set password, activate the user."""
    token_value = body.token
    if body.code and not token_value:
        token_value = await consume_code("invite", body.code)
        if not token_value:
            raise HTTPException(status_code=400, detail="Invite link is invalid or expired")
    if not token_value:
        raise HTTPException(status_code=400, detail="Missing invite code or token")
    claims = _decode_invite_claims(token_value)
    user_id = claims["agenticorg:user_id"]
    _validate_password(body.password)

    async with get_tenant_session(_invite_tenant_id(claims)) as session:
        result = await session.execute(select(User).where(User.id == uuid.UUID(user_id)))
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="Invited user not found")
        if user.status == "active":
            raise HTTPException(status_code=409, detail="Invitation already accepted")
        if user.status != "pending":
            # e.g. ``inactive`` after DELETE /org/members/{id}: an old invite
            # link must not re-activate a deactivated member.
            raise HTTPException(status_code=409, detail="Invitation is no longer valid")
        invite_email = claims.get("sub")
        if invite_email and invite_email.lower() != (user.email or "").lower():
            raise HTTPException(status_code=400, detail="Invite token does not match invited user")

        # bcrypt cost-12 hashing is CPU-bound (~250ms): keep it off the loop.
        user.password_hash = await asyncio.to_thread(
            lambda: _bcrypt.hashpw(body.password.encode(), _bcrypt.gensalt(rounds=12)).decode()
        )
        user.status = "active"
        if body.name and body.name.strip():
            user.name = body.name.strip()
        session.add(user)
        await session.commit()
        await session.refresh(user)

    from api.v1.auth import _set_session_cookie
    from core.rbac import get_allowed_domains, get_scopes_for_role

    ttl_minutes = getattr(settings, "token_ttl_minutes", 60)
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
        expires_minutes=ttl_minutes,
    )
    _set_session_cookie(response, token, ttl_minutes * 60)

    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "user_id": str(user.id),
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "domain": user.domain,
            "tenant_id": str(user.tenant_id),
        },
    }


@router.put("/onboarding", dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="org.onboarding.update.admin",
    rate_limit="admin-mutating",
    idempotency="tenant-onboarding-settings-update",
    audit_event="org.onboarding.update",
)
async def update_onboarding(body: OnboardingUpdate, request: Request):
    """Update onboarding step or completion flag in tenant settings."""
    tenant_id = _get_tenant_id(request)

    async with get_tenant_session(uuid.UUID(tenant_id)) as session:
        result = await session.execute(
            select(Tenant).where(Tenant.id == uuid.UUID(tenant_id))
        )
        tenant = result.scalar_one_or_none()
        if not tenant:
            raise HTTPException(status_code=404, detail="Organization not found")

        updated_settings = dict(tenant.settings) if tenant.settings else {}
        if body.onboarding_step is not None:
            updated_settings["onboarding_step"] = body.onboarding_step
        if body.onboarding_complete is not None:
            updated_settings["onboarding_complete"] = body.onboarding_complete

        await session.execute(
            update(Tenant)
            .where(Tenant.id == uuid.UUID(tenant_id))
            .values(settings=updated_settings)
        )
        await session.commit()

    return {"status": "updated", "settings": updated_settings}


@router.delete("/members/{user_id}", dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="org.members.delete.admin",
    rate_limit="admin-mutating",
    idempotency="tenant-user-soft-deactivate",
    audit_event="org.members.deactivate",
)
async def deactivate_member(user_id: str, request: Request):
    """Soft-deactivate a member by setting status to inactive."""
    from api.v1.auth import invalidate_mfa_challenges  # noqa: PLC0415 - avoids router import cycles

    tenant_id = _get_tenant_id(request)
    current_user_email = getattr(request.state, "user_sub", "")

    async with get_tenant_session(uuid.UUID(tenant_id)) as session:
        result = await session.execute(
            select(User).where(
                User.id == uuid.UUID(user_id),
                User.tenant_id == uuid.UUID(tenant_id),
            ).with_for_update()
        )
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="Member not found")
        if user.email == current_user_email:
            raise HTTPException(status_code=400, detail="Cannot deactivate yourself")

        user.status = "inactive"
        # Revoke every outstanding session: tokens issued before this
        # watermark are rejected by the auth middleware (v6z17).
        user.sessions_invalid_before = datetime.now(UTC)
        invalidate_mfa_challenges(user)
        session.add(user)
        await session.commit()

    await invalidate_user_session_state(tenant_id, user.email)
    return {"status": "deactivated", "user_id": user_id}


@router.delete("/members/{user_id}/mfa", dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="org.members.mfa.reset.admin",
    rate_limit="admin-mutating",
    idempotency="clears-member-mfa-enrolment",
    audit_event="org.members.mfa_reset",
)
async def reset_member_mfa(user_id: str, request: Request, admin: ActiveHumanAdmin = Depends(get_active_human_admin)):
    """Turn off two-factor sign-in for a member who lost their authenticator.

    Their sessions are revoked as well, so the next sign-in is with the
    password (or Google) alone and they can enrol a new device. An admin
    cannot reset their own: that would bypass the code it protects.
    """
    from api.v1.auth_mfa import clear_mfa  # noqa: PLC0415 - avoids an import cycle through api.v1.auth

    tenant_id = str(admin.tenant_id)
    try:
        member_id = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Member not found") from None
    if member_id == admin.user_id:
        raise HTTPException(
            status_code=400,
            detail="You cannot reset your own two-factor sign-in; turn it off with a code, or ask another admin",
        )
    async with get_tenant_session(admin.tenant_id) as session:
        # Hold actor authority through commit; stable ordering avoids reciprocal-reset deadlocks.
        result = await session.execute(
            select(User)
            .where(User.tenant_id == admin.tenant_id, User.id.in_((admin.user_id, member_id)))
            .order_by(User.id)
            .with_for_update()
        )
        users = {user.id: user for user in result.scalars().all()}
        actor = users.get(admin.user_id)
        if actor is None or actor.status != "active" or actor.role != "admin":
            raise HTTPException(status_code=403, detail="An active same-tenant administrator is required")
        user = users.get(member_id)
        if not user or user.status == "deleted":
            raise HTTPException(status_code=404, detail="Member not found")
        clear_mfa(user)
        user.sessions_invalid_before = datetime.now(UTC)
        session.add(user)
        await session.commit()
        email = user.email

    await invalidate_user_session_state(tenant_id, email)
    return {"status": "mfa_reset", "user_id": user_id}
