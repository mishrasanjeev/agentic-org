"""Branding API — tenant-level white-label configuration.

Public GET for the login page (unauthenticated — we look up by host).
Authenticated GET/PATCH for admins.

Hardening (v4.7.0):
  - Public GET is rate-limited per IP (30 req/min)
  - Successful lookups are cached for 60 seconds in-process
  - Public response only includes fields a browser actually needs
    (product name, logo, colors, footer text). Internal fields like
    tenant ID, custom-domain mapping, and admin email are stripped.
"""

from __future__ import annotations

import ipaddress
import re
import time
import uuid
from urllib.parse import urlparse

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from api.deps import get_current_tenant, require_tenant_admin
from api.route_metadata import route_meta
from core.config import settings
from core.database import get_platform_session, get_tenant_session
from core.models.branding import TenantBranding

logger = structlog.get_logger()

public_router = APIRouter(prefix="/branding", tags=["Branding"])
admin_router = APIRouter(prefix="/admin/branding", tags=["Branding"], dependencies=[require_tenant_admin])

_CUSTOM_DOMAIN_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_RESERVED_PLATFORM_DOMAINS = frozenset({"agenticorg.ai", "localhost"})
_RESERVED_PLATFORM_SUFFIXES = (".agenticorg.ai", ".run.app", ".localhost", ".local", ".internal")


def _validate_asset_url(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        return cleaned
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"https", "http"} or not parsed.netloc:
        raise ValueError(f"{field_name} must be an http(s) URL or relative path")
    return cleaned


def _validate_custom_domain(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().lower().rstrip(".")
    if not cleaned:
        return None
    if not _CUSTOM_DOMAIN_RE.fullmatch(cleaned):
        raise ValueError("custom_domain must be a valid hostname")
    try:
        ipaddress.ip_address(cleaned)
    except ValueError:
        pass
    else:
        raise ValueError("custom_domain must not be an IP address")
    if cleaned in _RESERVED_PLATFORM_DOMAINS or any(
        cleaned.endswith(suffix) for suffix in _RESERVED_PLATFORM_SUFFIXES
    ):
        raise ValueError("custom_domain cannot claim a reserved platform domain")
    return cleaned


class BrandingOut(BaseModel):
    product_name: str
    logo_url: str | None = None
    favicon_url: str | None = None
    primary_color: str
    accent_color: str
    support_email: str | None = None
    footer_text: str | None = None
    custom_domain: str | None = None


class BrandingIn(BaseModel):
    product_name: str = Field(..., min_length=1, max_length=100)
    logo_url: str | None = Field(None, max_length=500)
    favicon_url: str | None = Field(None, max_length=500)
    primary_color: str = Field("#7c3aed", pattern=r"^#[0-9a-fA-F]{6}$")
    accent_color: str = Field("#1e293b", pattern=r"^#[0-9a-fA-F]{6}$")
    support_email: str | None = Field(None, max_length=255)
    footer_text: str | None = Field(None, max_length=500)
    custom_domain: str | None = Field(None, max_length=255)

    @field_validator("logo_url")
    @classmethod
    def _check_logo_url(cls, value: str | None) -> str | None:
        return _validate_asset_url(value, "logo_url")

    @field_validator("favicon_url")
    @classmethod
    def _check_favicon_url(cls, value: str | None) -> str | None:
        return _validate_asset_url(value, "favicon_url")

    @field_validator("custom_domain")
    @classmethod
    def _check_custom_domain(cls, value: str | None) -> str | None:
        return _validate_custom_domain(value)


_DEFAULT_BRANDING = BrandingOut(
    product_name="AgenticOrg",
    logo_url=None,
    favicon_url=None,
    primary_color="#7c3aed",
    accent_color="#1e293b",
    support_email="sanjeev@orchestrum.in",
    footer_text=None,
    custom_domain=None,
)


# ── Short-TTL read cache for the public endpoint ───────────────────
# Rate limiting is enforced uniformly by ``api/route_enforcement.py`` via
# ``@route_meta(rate_limit="branding-public-lookup")`` (Redis-backed across
# replicas). Only the bounded 60s read cache lives in-process and is cleared
# whenever an admin updates or resets branding.

_BRANDING_MAX_CACHE_ENTRIES = 1_024
# enterprise-gate: process-local-ok reason=bounded-ttl-db-backed-public-branding-cache
_branding_cache: dict[str, tuple[BrandingOut, float]] = {}
_BRANDING_CACHE_TTL = 60.0


def _store_branding_cache(cache_key: str, public: BrandingOut, expires_at: float) -> None:
    now = time.time()
    if cache_key not in _branding_cache and len(_branding_cache) >= _BRANDING_MAX_CACHE_ENTRIES:
        expired = [
            key
            for key, (_, cached_expires_at) in _branding_cache.items()
            if cached_expires_at <= now
        ]
        for key in expired:
            _branding_cache.pop(key, None)
        while len(_branding_cache) >= _BRANDING_MAX_CACHE_ENTRIES:
            oldest_key = min(_branding_cache, key=lambda item: _branding_cache[item][1])
            _branding_cache.pop(oldest_key, None)
    _branding_cache[cache_key] = (public, expires_at)


def _public_view(branding: BrandingOut) -> BrandingOut:
    """Strip fields we never want unauthenticated callers to see.

    Only product name, logo, colors, and the marketing footer go out.
    Custom-domain mapping reveals tenant→domain bindings (recon hint),
    so it's withheld from the public response. Authenticated admins
    still see it via /admin/branding.
    """
    return BrandingOut(
        product_name=branding.product_name,
        logo_url=branding.logo_url,
        favicon_url=branding.favicon_url,
        primary_color=branding.primary_color,
        accent_color=branding.accent_color,
        support_email=None,
        footer_text=branding.footer_text,
        custom_domain=None,
    )


@public_router.get("", response_model=BrandingOut)
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:branding.sanitized.read",
    rate_limit="branding-public-lookup",
    idempotency="read-only",
    audit_event="none-public-branding-lookup",
    public_reason="public-login-branding-sanitized-host-or-slug-lookup",
)
async def get_public_branding(
    request: Request,
    tenant_slug: str | None = Query(None, description="Tenant slug fallback"),
) -> BrandingOut:
    """Return branding for the login page — no auth required.

    Lookup order:
      1. custom_domain matches the request's Host header (or X-Forwarded-Host
         only when ``settings.trust_proxy_headers`` is enabled)
      2. tenant_slug explicitly passed
      3. default AgenticOrg branding

    SECURITY_AUDIT-2026-04-19 LOW-14: the ``host`` query parameter was
    removed. Previously an attacker could enumerate tenant custom
    domains by probing the public endpoint with guessed values. The
    canonical host now comes from the request headers only.
    """
    raw_host = (
        request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
        if getattr(settings, "trust_proxy_headers", False)
        else request.headers.get("host") or ""
    )
    host = raw_host.split(",")[0].strip().lower().split(":", 1)[0]

    cache_key = f"{host}:{tenant_slug or ''}"
    now = time.time()
    cached = _branding_cache.get(cache_key)
    if cached is not None and cached[1] > now:
        return cached[0]

    found = False
    public: BrandingOut = _public_view(_DEFAULT_BRANDING)

    # Public branding lookup by custom domain / slug happens before any
    # tenant is known: platform context (tenant_branding platform-read, v6z87).
    async with get_platform_session() as session:
        if host:
            result = await session.execute(
                select(TenantBranding).where(TenantBranding.custom_domain == host)
            )
            branding = result.scalar_one_or_none()
            if branding is not None:
                public = _public_view(_to_out(branding))
                found = True

        if not found and tenant_slug:
            from core.models.tenant import Tenant

            result = await session.execute(
                select(Tenant).where(Tenant.slug == tenant_slug)
            )
            tenant = result.scalar_one_or_none()
            if tenant is not None:
                result = await session.execute(
                    select(TenantBranding).where(
                        TenantBranding.tenant_id == tenant.id
                    )
                )
                branding = result.scalar_one_or_none()
                if branding is not None:
                    public = _public_view(_to_out(branding))

    _store_branding_cache(cache_key, public, now + _BRANDING_CACHE_TTL)
    return public


def _clear_branding_cache() -> None:
    """Flush the in-process branding cache."""
    _branding_cache.clear()


@admin_router.get("", response_model=BrandingOut)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="branding.sensitive.read",
    rate_limit="branding-admin-read",
    idempotency="read-only",
    audit_event="branding.read",
)
async def get_tenant_branding(
    tenant_id: str = Depends(get_current_tenant),
) -> BrandingOut:
    tid = uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(TenantBranding).where(TenantBranding.tenant_id == tid)
        )
        branding = result.scalar_one_or_none()
        if branding is None:
            return _DEFAULT_BRANDING
        return _to_out(branding)


@admin_router.put("", response_model=BrandingOut)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="branding.sensitive.write",
    rate_limit="branding-admin-write",
    idempotency="idempotent-upsert-by-tenant",
    audit_event="branding.upsert",
)
async def upsert_tenant_branding(
    body: BrandingIn,
    tenant_id: str = Depends(get_current_tenant),
) -> BrandingOut:
    tid = uuid.UUID(tenant_id)
    if body.custom_domain:
        async with get_platform_session() as platform_session:
            existing_owner = (
                await platform_session.execute(
                    select(TenantBranding.tenant_id).where(
                        TenantBranding.custom_domain == body.custom_domain
                    )
                )
            ).scalar_one_or_none()
            if existing_owner is not None and existing_owner != tid:
                raise HTTPException(
                    status_code=409,
                    detail="That custom domain is already configured by another organization",
                )
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(TenantBranding).where(TenantBranding.tenant_id == tid)
        )
        branding = result.scalar_one_or_none()
        if branding is None:
            branding = TenantBranding(tenant_id=tid, **body.model_dump())
            session.add(branding)
        else:
            for k, v in body.model_dump().items():
                setattr(branding, k, v)
        await session.commit()
        await session.refresh(branding)

    _clear_branding_cache()
    logger.info(
        "branding_upserted",
        tenant_id=tenant_id,
        product_name=body.product_name,
        custom_domain=body.custom_domain,
    )
    return _to_out(branding)


@admin_router.delete("", status_code=204)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="branding.sensitive.write",
    rate_limit="branding-admin-write",
    idempotency="idempotent-reset-by-tenant",
    audit_event="branding.reset",
)
async def reset_branding(
    tenant_id: str = Depends(get_current_tenant),
) -> None:
    tid = uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(TenantBranding).where(TenantBranding.tenant_id == tid)
        )
        branding = result.scalar_one_or_none()
        if branding is None:
            raise HTTPException(404, "No custom branding configured")
        await session.delete(branding)
        await session.commit()
    _clear_branding_cache()
    logger.info("branding_reset", tenant_id=tenant_id)


def _to_out(b: TenantBranding) -> BrandingOut:
    return BrandingOut(
        product_name=b.product_name,
        logo_url=b.logo_url,
        favicon_url=b.favicon_url,
        primary_color=b.primary_color,
        accent_color=b.accent_color,
        support_email=b.support_email,
        footer_text=b.footer_text,
        custom_domain=b.custom_domain,
    )
