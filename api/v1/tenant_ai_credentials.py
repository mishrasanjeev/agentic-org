"""Admin API for tenant-scoped BYO AI provider credentials.

Closes S0-09 (PR-1). Admin-gated router on top of
``core.models.tenant_ai_credential.TenantAICredential`` +
``core.ai_providers.resolver``. Never returns raw tokens — only prefix/
suffix/status/timestamps/metadata.
"""

from __future__ import annotations

import uuid as _uuid
from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from api.deps import get_current_tenant, require_tenant_admin
from api.route_metadata import route_meta
from core.ai_providers.resolver import (
    ProviderNotConfigured,
    invalidate_cache,
    mask_token,
)
from core.database import get_tenant_session
from core.models.tenant_ai_credential import (
    CREDENTIAL_KIND_ALLOWLIST,
    PROVIDER_ALLOWLIST,
    STATUS_ALLOWLIST,
    TenantAICredential,
)
from core.security.egress import EgressValidationError, validate_public_url_async

logger = structlog.get_logger(__name__)

router = APIRouter(
    prefix="/tenant-ai-credentials",
    tags=["Tenant AI Credentials"],
    dependencies=[require_tenant_admin],
)

_PROVIDER_CONFIG_SECRET_MARKERS = (
    "api_key",
    "authorization",
    "bearer",
    "client_secret",
    "credential",
    "password",
    "secret",
    "token",
)


# ── Schemas ──────────────────────────────────────────────────────────


class TenantAICredentialCreate(BaseModel):
    provider: str = Field(..., min_length=1, max_length=64)
    credential_kind: str = Field(..., min_length=1, max_length=32)
    api_key: str = Field(..., min_length=1, max_length=4096)
    label: str | None = Field(None, max_length=255)
    provider_config: dict[str, Any] | None = None

    @field_validator("provider")
    @classmethod
    def _validate_provider(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in PROVIDER_ALLOWLIST:
            raise ValueError(
                f"provider must be one of: {sorted(PROVIDER_ALLOWLIST)}"
            )
        return v

    @field_validator("credential_kind")
    @classmethod
    def _validate_kind(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in CREDENTIAL_KIND_ALLOWLIST:
            raise ValueError(
                f"credential_kind must be one of: {sorted(CREDENTIAL_KIND_ALLOWLIST)}"
            )
        return v

    @field_validator("api_key")
    @classmethod
    def _validate_api_key(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("api_key is required")
        if len(v) < 8:
            raise ValueError("api_key looks too short to be valid")
        return v


class TenantAICredentialUpdate(BaseModel):
    api_key: str | None = Field(None, min_length=1, max_length=4096)
    label: str | None = Field(None, max_length=255)
    provider_config: dict[str, Any] | None = None
    status: str | None = None

    @field_validator("status")
    @classmethod
    def _validate_status(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().lower()
        if v not in STATUS_ALLOWLIST:
            raise ValueError(
                f"status must be one of: {sorted(STATUS_ALLOWLIST)}"
            )
        return v


class TenantAICredentialOut(BaseModel):
    id: str
    provider: str
    credential_kind: str
    status: str
    label: str | None = None
    display_prefix: str | None = None
    display_suffix: str | None = None
    provider_config: dict[str, Any] | None = None
    last_health_check_at: str | None = None
    last_health_check_error: str | None = None
    last_used_at: str | None = None
    rotated_at: str | None = None
    created_at: str
    updated_at: str


def _to_out(row: TenantAICredential) -> TenantAICredentialOut:
    """Serialize for the API. Never touches credentials_encrypted."""
    return TenantAICredentialOut(
        id=str(row.id),
        provider=row.provider,
        credential_kind=row.credential_kind,
        status=row.status,
        label=row.label,
        display_prefix=row.display_prefix,
        display_suffix=row.display_suffix,
        provider_config=row.provider_config,
        last_health_check_at=(
            row.last_health_check_at.isoformat()
            if row.last_health_check_at else None
        ),
        last_health_check_error=row.last_health_check_error,
        last_used_at=(
            row.last_used_at.isoformat() if row.last_used_at else None
        ),
        rotated_at=(
            row.rotated_at.isoformat() if row.rotated_at else None
        ),
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
    )


# ── Endpoints ────────────────────────────────────────────────────────


@router.get("", response_model=list[TenantAICredentialOut])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="tenant_ai_credentials.secrets.sensitive.list",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="tenant_ai_credentials.list",
)
async def list_credentials(
    tenant_id: str = Depends(get_current_tenant),
) -> list[TenantAICredentialOut]:
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(TenantAICredential)
            .where(TenantAICredential.tenant_id == tid)
            .order_by(TenantAICredential.created_at.desc())
        )
        rows = result.scalars().all()
    return [_to_out(r) for r in rows]


@router.post(
    "",
    response_model=TenantAICredentialOut,
    status_code=status.HTTP_201_CREATED,
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="tenant_ai_credentials.secrets.write",
    rate_limit="credential-write",
    idempotency="unique-provider-kind-per-tenant",
    audit_event="tenant_ai_credentials.create",
)
async def create_credential(
    body: TenantAICredentialCreate,
    tenant_id: str = Depends(get_current_tenant),
) -> TenantAICredentialOut:
    from core.crypto.tenant_secrets import encrypt_for_tenant

    tid = _uuid.UUID(tenant_id)
    provider_config = await _validate_provider_config(body.provider, body.provider_config)
    prefix, suffix = mask_token(body.api_key)
    ciphertext = await encrypt_for_tenant(body.api_key, tid)

    row = TenantAICredential(
        id=_uuid.uuid4(),
        tenant_id=tid,
        provider=body.provider,
        credential_kind=body.credential_kind,
        credentials_encrypted={"_encrypted": ciphertext},
        status="unverified",
        display_prefix=prefix,
        display_suffix=suffix,
        label=body.label,
        provider_config=provider_config,
    )
    async with get_tenant_session(tid) as session:
        session.add(row)
        try:
            await session.flush()
        except IntegrityError as exc:
            logger.warning("tenant_ai_credential_create_failed", error=str(exc))
            raise HTTPException(
                409,
                f"Credential for provider={body.provider!r} "
                f"kind={body.credential_kind!r} already exists for this tenant. "
                "Use PATCH to rotate.",
            ) from exc
        except SQLAlchemyError as exc:
            logger.warning("tenant_ai_credential_create_failed", error=str(exc))
            raise HTTPException(
                503,
                "Could not persist credential. Try again later.",
            ) from exc

    invalidate_cache(tid, body.provider, body.credential_kind)
    _audit(
        "tenant_ai_credential.created",
        tid,
        row.id,
        {"provider": body.provider, "credential_kind": body.credential_kind},
    )
    return _to_out(row)


@router.get("/{credential_id}", response_model=TenantAICredentialOut)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="tenant_ai_credentials.secrets.sensitive.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="tenant_ai_credentials.read",
)
async def get_credential(
    credential_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> TenantAICredentialOut:
    tid = _uuid.UUID(tenant_id)
    try:
        cid = _uuid.UUID(credential_id)
    except ValueError as exc:
        raise HTTPException(400, "Invalid credential_id") from exc

    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(TenantAICredential).where(
                TenantAICredential.id == cid,
                TenantAICredential.tenant_id == tid,
            )
        )
        row = result.scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "Credential not found")
    return _to_out(row)


@router.patch("/{credential_id}", response_model=TenantAICredentialOut)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="tenant_ai_credentials.secrets.write",
    rate_limit="credential-write",
    idempotency="idempotent-metadata-update-token-rotate-on-api-key",
    audit_event="tenant_ai_credentials.update",
)
async def update_credential(
    credential_id: str,
    body: TenantAICredentialUpdate,
    tenant_id: str = Depends(get_current_tenant),
) -> TenantAICredentialOut:
    """Rotate the token (``api_key`` set) or update non-secret
    metadata. Setting ``api_key`` stamps ``rotated_at``.
    """
    from core.crypto.tenant_secrets import encrypt_for_tenant

    tid = _uuid.UUID(tenant_id)
    try:
        cid = _uuid.UUID(credential_id)
    except ValueError as exc:
        raise HTTPException(400, "Invalid credential_id") from exc

    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(TenantAICredential).where(
                TenantAICredential.id == cid,
                TenantAICredential.tenant_id == tid,
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise HTTPException(404, "Credential not found")

        rotated = False
        if body.api_key is not None:
            ciphertext = await encrypt_for_tenant(body.api_key, tid)
            row.credentials_encrypted = {"_encrypted": ciphertext}
            prefix, suffix = mask_token(body.api_key)
            row.display_prefix = prefix
            row.display_suffix = suffix
            row.rotated_at = datetime.now(UTC)
            row.status = "unverified"
            rotated = True
        if body.label is not None:
            row.label = body.label
        if body.provider_config is not None:
            next_provider_config = await _validate_provider_config(row.provider, body.provider_config)
            current_base_url = str((row.provider_config or {}).get("base_url") or "")
            next_base_url = str((next_provider_config or {}).get("base_url") or "")
            if current_base_url != next_base_url and body.api_key is None:
                raise HTTPException(
                    status_code=400,
                    detail="Changing provider_config.base_url requires rotating api_key in the same request",
                )
            row.provider_config = next_provider_config
        if body.status is not None:
            row.status = body.status

        await session.flush()

    invalidate_cache(tid, row.provider, row.credential_kind)
    _audit(
        "tenant_ai_credential.rotated" if rotated else "tenant_ai_credential.updated",
        tid,
        row.id,
        {"provider": row.provider, "credential_kind": row.credential_kind},
    )
    return _to_out(row)


@router.delete(
    "/{credential_id}", status_code=status.HTTP_204_NO_CONTENT
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="tenant_ai_credentials.secrets.write",
    rate_limit="credential-write",
    idempotency="idempotent-delete-by-credential-id",
    audit_event="tenant_ai_credentials.delete",
)
async def delete_credential(
    credential_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> None:
    tid = _uuid.UUID(tenant_id)
    try:
        cid = _uuid.UUID(credential_id)
    except ValueError as exc:
        raise HTTPException(400, "Invalid credential_id") from exc

    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(TenantAICredential).where(
                TenantAICredential.id == cid,
                TenantAICredential.tenant_id == tid,
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise HTTPException(404, "Credential not found")
        provider = row.provider
        kind = row.credential_kind
        await session.delete(row)

    invalidate_cache(tid, provider, kind)
    _audit(
        "tenant_ai_credential.deleted",
        tid,
        cid,
        {"provider": provider, "credential_kind": kind},
    )


@router.post("/{credential_id}/test")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="tenant_ai_credentials.secrets.test",
    rate_limit="external-provider-check",
    idempotency="read-only-external-health-probe-updates-status",
    audit_event="tenant_ai_credentials.test",
)
async def test_credential(
    credential_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Live-probe the credential against the provider.

    Calls each provider's cheapest identity endpoint so we know the
    token actually works without running a real completion.
    """
    tid = _uuid.UUID(tenant_id)
    try:
        cid = _uuid.UUID(credential_id)
    except ValueError as exc:
        raise HTTPException(400, "Invalid credential_id") from exc

    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(TenantAICredential).where(
                TenantAICredential.id == cid,
                TenantAICredential.tenant_id == tid,
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise HTTPException(404, "Credential not found")

    from core.ai_providers.health import probe_provider

    try:
        probe_result = await probe_provider(tid, row.provider, row.credential_kind)
        status_value = "active" if probe_result["ok"] else "failing"
        err = None if probe_result["ok"] else probe_result.get("error", "")
    except ProviderNotConfigured as exc:
        # Shouldn't happen — we just loaded the row. Keep response details
        # class-name-only; provider config details belong in server logs.
        logger.warning("tenant_ai_credential_provider_not_configured")
        status_value = "failing"
        err = type(exc).__name__
    # enterprise-gate: broad-except-ok reason=tenant-ai-probe-failure-records-failing-status
    except Exception as exc:
        logger.exception("tenant_ai_credential_probe_failed")
        status_value = "failing"
        # CodeQL py/stack-trace-exposure (alert #69, 2026-05-02): the
        # exception class alone is enough signal for the operator to
        # correlate with server logs. ``str(exc)`` may include
        # request context (URLs, headers, payload fragments) that
        # shouldn't surface in API responses. The full traceback is
        # captured by ``logger.exception`` above.
        err = type(exc).__name__

    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(TenantAICredential).where(TenantAICredential.id == cid)
        )
        db_row = result.scalar_one_or_none()
        if db_row is not None:
            db_row.status = status_value
            db_row.last_health_check_at = datetime.now(UTC)
            db_row.last_health_check_error = err
            await session.flush()

    invalidate_cache(tid, row.provider, row.credential_kind)
    _audit(
        "tenant_ai_credential.tested",
        tid,
        cid,
        {
            "provider": row.provider,
            "credential_kind": row.credential_kind,
            "result": status_value,
        },
    )
    return {
        "tested": True,
        "status": status_value,
        "error": err,
        "credential_id": str(cid),
    }


# ── Audit log helper ─────────────────────────────────────────────────


def _audit(
    action: str,
    tenant_id: _uuid.UUID,
    target_id: _uuid.UUID,
    details: dict[str, Any],
) -> None:
    """Emit a structured audit event. Never includes the secret.

    The audit log table itself is owned by ``core.models.audit.AuditLog``
    and written via a best-effort structlog bridge — same pattern used
    by other admin routes. If the write fails we don't fail the caller.
    """
    try:
        logger.info(
            "audit_event",
            action=action,
            tenant_id=str(tenant_id),
            target_id=str(target_id),
            **details,
        )
    except (RuntimeError, TypeError, ValueError) as exc:
        logger.debug("audit_emit_failed", error=str(exc))


async def _validate_provider_config(provider: str, config: dict[str, Any] | None) -> dict[str, Any] | None:
    if config is None:
        return None
    sanitized = dict(config)
    for key in sanitized:
        normalized = str(key).lower().replace("-", "_")
        if any(marker in normalized for marker in _PROVIDER_CONFIG_SECRET_MARKERS):
            raise HTTPException(
                status_code=400,
                detail="provider_config must not contain secrets or credential material",
            )

    base_url = str(sanitized.get("base_url") or "").strip()
    if provider in {"openai", "tts_openai", "realtime_openai"}:
        if base_url and base_url.rstrip("/") != "https://api.openai.com":
            raise HTTPException(
                status_code=400,
                detail="OpenAI credentials may only use https://api.openai.com as provider_config.base_url",
            )
        if base_url:
            sanitized["base_url"] = "https://api.openai.com"
        return sanitized or None

    if provider in {"openai_compatible", "azure_openai"}:
        if not base_url:
            raise HTTPException(
                status_code=400,
                detail=f"{provider} requires provider_config.base_url",
            )
        try:
            validated = await validate_public_url_async(base_url, allowed_schemes=("https",), require_dns=True)
        except EgressValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"{provider} provider_config.base_url must be an HTTPS public endpoint",
            ) from exc
        sanitized["base_url"] = _normalized_provider_base_url(base_url, validated.scheme)
    return sanitized or None


def _normalized_provider_base_url(base_url: str, scheme: str) -> str:
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    host = (parsed.hostname or "").rstrip(".").lower()
    port = f":{parsed.port}" if parsed.port else ""
    path = parsed.path.rstrip("/")
    return f"{scheme}://{host}{port}{path}"
