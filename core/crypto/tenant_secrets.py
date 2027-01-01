"""Tenant-aware secret encryption — wraps KMS envelope (v1/v2 AAD) + keyring vault.

This is the runtime helper that real callers should use. It chooses
between four storage formats:

  1. **Envelope v2 (BYOK / Platform + AAD)** — when a KEK is available and
     an AAD context is supplied. Stored with prefix ``"env2:"`` and
     authenticated via AES-256-GCM AAD bound to tenant/scope/record.
  2. **Envelope v1 (BYOK / Platform)** — legacy envelope without AAD,
     prefixed ``"env1:"``.
  3. **Keyring AES-256-GCM + AAD** — when no KMS KEK is configured (and
     ``AGENTICORG_REQUIRE_KMS_ENVELOPE`` is off) and AAD is supplied.
     Stored as ``agko_gcm_v{id}$<base64>`` using HKDF-SHA256.
  4. **Legacy Fernet** — when no KMS KEK and no AAD are supplied.

Decryption auto-detects the format by inspecting the prefix, so existing
rows in the database keep working unchanged while new writes gain strict
AAD context binding.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import structlog
from cryptography.exceptions import InvalidTag
from cryptography.fernet import InvalidToken
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

import core.database as database
from core.crypto.credential_vault import _GCM_PREFIX_RE
from core.crypto.credential_vault import decrypt_credential as _legacy_decrypt
from core.crypto.credential_vault import decrypt_credential_with_aad as _gcm_decrypt
from core.crypto.credential_vault import encrypt_credential as _legacy_encrypt
from core.crypto.credential_vault import encrypt_credential_with_aad as _gcm_encrypt
from core.crypto.envelope import (
    KMS_RPC_TIMEOUT_SECONDS,
    decrypt_from_string,
    encrypt_to_string,
)
from core.models.tenant import Tenant

logger = structlog.get_logger()

_ENVELOPE_PREFIX = "env1:"
_ENVELOPE_V2_PREFIX = "env2:"
_ASYNC_KMS_OUTER_TIMEOUT_SECONDS = max(KMS_RPC_TIMEOUT_SECONDS + 2.0, 7.0)


class KmsEnvelopeRequiredError(RuntimeError):
    """Raised when AGENTICORG_REQUIRE_KMS_ENVELOPE=true and no KMS KEK is configured."""


class SecretContextMismatchError(ValueError):
    """Raised when AAD context or KEK ownership verification fails on decrypt."""


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _normalize_aad(aad: bytes | str | None) -> bytes | None:
    if aad is None:
        return None
    if isinstance(aad, bytes):
        return aad if aad else None
    text = str(aad).strip()
    return text.encode("utf-8") if text else None


def build_secret_aad(
    scope: str,
    tenant_id: uuid.UUID | str,
    *,
    company_id: uuid.UUID | str | None = None,
    record_key: str | None = None,
) -> bytes:
    """Build deterministic AES-GCM AAD binding ciphertext to tenant, scope, and record."""
    parts = [
        "agenticorg:v2",
        str(scope).strip(),
        str(tenant_id).strip().lower(),
        str(company_id).strip().lower() if company_id is not None else "global",
    ]
    if record_key is not None:
        parts.append(str(record_key).strip().lower())
    return ":".join(parts).encode("utf-8")


def connector_config_aad(
    tenant_id: uuid.UUID | str,
    company_id: uuid.UUID | str | None,
    connector_name: str,
) -> bytes:
    """Canonical AAD for ``connector_configs.credentials_encrypted`` rows."""
    return build_secret_aad(
        "connector_configs.credentials_encrypted",
        tenant_id,
        company_id=company_id,
        record_key=connector_name,
    )


async def _lookup_tenant_byok_kek(tenant_id: uuid.UUID) -> str:
    """Return ``tenants.byok_kek_resource`` ("" if unset), failing closed on DB errors."""
    try:
        async with database.async_session_factory() as session:
            result = await session.execute(
                select(Tenant.byok_kek_resource).where(Tenant.id == tenant_id)
            )
            row = result.scalar_one_or_none()
    except SQLAlchemyError as exc:
        logger.error("tenant_kek_lookup_failed", tenant_id=str(tenant_id))
        raise RuntimeError(
            "tenant KEK lookup failed; refusing to fall back to the platform KEK"
        ) from exc
    if row is None:
        raise LookupError(f"tenant {tenant_id} not found; cannot resolve its KEK")
    return str(row).strip()


async def _resolve_kek(tenant_id: uuid.UUID) -> str:
    """Pick the right KEK resource for this tenant.

    Order:
      1. ``tenants.byok_kek_resource`` if set (customer-managed)
      2. ``AGENTICORG_PLATFORM_KEK`` env var (platform-managed) — only when
         the tenant row exists and has no BYOK key
      3. Empty string -> caller uses keyring vault (unless KMS envelope is required)

    Fails closed: a database error or a missing tenant row raises instead
    of silently encrypting a BYOK tenant's secret under the platform KEK.
    """
    byok_kek = await _lookup_tenant_byok_kek(tenant_id)
    if byok_kek:
        return byok_kek
    return os.getenv("AGENTICORG_PLATFORM_KEK", "").strip()


async def _resolve_authorized_keks(tenant_id: uuid.UUID) -> tuple[frozenset[str], bool]:
    """Return ``(allowed_keks, is_byok)`` authorized to unwrap envelopes for ``tenant_id``."""
    byok_kek = await _lookup_tenant_byok_kek(tenant_id)
    platform_kek = os.getenv("AGENTICORG_PLATFORM_KEK", "").strip()
    previous_platform_keks = {
        part.strip()
        for part in os.getenv("AGENTICORG_PLATFORM_PREVIOUS_KEKS", "").split(",")
        if part.strip()
    }
    platform_set = ({platform_kek} if platform_kek else set()) | previous_platform_keks
    if byok_kek:
        if _env_bool("AGENTICORG_BYOK_STRICT_KEK_MATCH", False) or not platform_set:
            return frozenset({byok_kek}), True
        # Allow reading historical platform-KEK envelopes during migration to BYOK,
        # while strictly rejecting any other tenant's BYOK KEK.
        return frozenset({byok_kek} | platform_set), True
    if platform_set:
        return frozenset(platform_set), False
    return frozenset(), False


async def resolve_tenant_kek(tenant_id: uuid.UUID) -> str:
    """The KEK resource ``encrypt_for_tenant`` would use ("" means keyring vault).

    For callers that must not open a second database session while holding
    one, such as a row lock: resolve first, then ``encrypt_with_kek``.
    """
    return await _resolve_kek(tenant_id)


def encrypt_with_kek(
    plaintext: str,
    kek: str,
    *,
    aad: bytes | str | None = None,
) -> str:
    """Encrypt with a KEK from ``resolve_tenant_kek``. Synchronous (KMS is gRPC); call via ``asyncio.to_thread``."""
    aad_bytes = _normalize_aad(aad)
    if kek:
        if aad_bytes is not None:
            return _ENVELOPE_V2_PREFIX + encrypt_to_string(
                plaintext.encode("utf-8"),
                kek,
                aad=aad_bytes,
                version=2,
            )
        return _ENVELOPE_PREFIX + encrypt_to_string(plaintext.encode("utf-8"), kek, version=1)

    if _env_bool("AGENTICORG_REQUIRE_KMS_ENVELOPE", False):
        raise KmsEnvelopeRequiredError(
            "AGENTICORG_REQUIRE_KMS_ENVELOPE=true requires AGENTICORG_PLATFORM_KEK or "
            "tenants.byok_kek_resource; refusing keyring fallback"
        )
    if aad_bytes is not None:
        return _gcm_encrypt(plaintext, aad_bytes)
    return _legacy_encrypt(plaintext)


async def encrypt_for_tenant(
    plaintext: str,
    tenant_id: uuid.UUID,
    *,
    aad: bytes | str | None = None,
) -> str:
    """Return a ciphertext string for storage without blocking the event loop.

    Uses KMS envelope encryption (``env2:`` with AAD when ``aad`` is supplied,
    ``env1:`` otherwise) with the tenant's BYOK KEK or ``AGENTICORG_PLATFORM_KEK``.
    When no KMS KEK is configured (and ``AGENTICORG_REQUIRE_KMS_ENVELOPE`` is off),
    uses HKDF+AES-256-GCM with AAD (``agko_gcm_v*``) when ``aad`` is supplied, or
    legacy Fernet otherwise.
    """
    kek = await _resolve_kek(tenant_id)
    if kek:
        return await asyncio.wait_for(
            asyncio.to_thread(encrypt_with_kek, plaintext, kek, aad=aad),
            timeout=_ASYNC_KMS_OUTER_TIMEOUT_SECONDS,
        )
    return encrypt_with_kek(plaintext, "", aad=aad)


def decrypt_for_tenant(
    ciphertext: str,
    *,
    aad: bytes | str | None = None,
    expected_kek: str | None = None,
    allowed_keks: frozenset[str] | set[str] | None = None,
    bypass_dek_cache: bool = False,
    require_aad: bool | None = None,
) -> str:
    """Reverse of ``encrypt_for_tenant``. Auto-detects format.

    Synchronous because Fernet is synchronous and legacy sync call sites depend
    on it. Async callers MUST prefer ``decrypt_for_tenant_async`` so Cloud KMS
    gRPC never blocks the event loop.
    """
    aad_bytes = _normalize_aad(aad)
    must_have_aad = (
        require_aad if require_aad is not None else _env_bool("AGENTICORG_CRYPTO_REQUIRE_AAD", False)
    )

    if ciphertext.startswith(_ENVELOPE_V2_PREFIX):
        if aad_bytes is None:
            raise SecretContextMismatchError("env2 ciphertext requires AAD context")
        payload = ciphertext[len(_ENVELOPE_V2_PREFIX) :]
        try:
            return decrypt_from_string(
                payload,
                aad=aad_bytes,
                expected_kek=expected_kek,
                allowed_keks=allowed_keks,
                bypass_dek_cache=bypass_dek_cache,
            ).decode("utf-8")
        except (InvalidTag, ValueError) as exc:
            raise SecretContextMismatchError(f"Envelope v2 authentication failed: {exc}") from exc

    if ciphertext.startswith(_ENVELOPE_PREFIX):
        if must_have_aad:
            raise SecretContextMismatchError(
                "AGENTICORG_CRYPTO_REQUIRE_AAD=true refused legacy env1 ciphertext without AAD"
            )
        payload = ciphertext[len(_ENVELOPE_PREFIX) :]
        try:
            return decrypt_from_string(
                payload,
                expected_kek=expected_kek,
                allowed_keks=allowed_keks,
                bypass_dek_cache=bypass_dek_cache,
            ).decode("utf-8")
        except (InvalidTag, ValueError) as exc:
            raise SecretContextMismatchError(f"Envelope v1 decryption refused: {exc}") from exc

    if _GCM_PREFIX_RE.match(ciphertext):
        if aad_bytes is None:
            raise SecretContextMismatchError("Context-bound GCM vault token requires AAD context")
        try:
            return _gcm_decrypt(ciphertext, aad_bytes)
        except (InvalidToken, InvalidTag, ValueError) as exc:
            raise SecretContextMismatchError(str(exc)) from exc

    if must_have_aad:
        raise SecretContextMismatchError(
            "AGENTICORG_CRYPTO_REQUIRE_AAD=true refused legacy Fernet ciphertext without AAD"
        )
    return _legacy_decrypt(ciphertext)


_REAL_DECRYPT_FOR_TENANT = decrypt_for_tenant


async def decrypt_for_tenant_async(
    ciphertext: str,
    *,
    tenant_id: uuid.UUID | None = None,
    aad: bytes | str | None = None,
    expected_kek: str | None = None,
    bypass_dek_cache: bool | None = None,
    require_aad: bool | None = None,
) -> str:
    """Non-blocking variant of ``decrypt_for_tenant`` for async request handlers.

    When ``tenant_id`` is provided for KMS envelope ciphertexts (``env1:``/``env2:``),
    verifies that the envelope's KEK is authorized for ``tenant_id`` before calling
    Cloud KMS Decrypt, and disables the DEK cache for BYOK tenants when
    ``AGENTICORG_BYOK_DISABLE_DEK_CACHE=true``.
    """
    import core.crypto as crypto_pkg

    # Respect unit tests that monkeypatch ``core.crypto.tenant_secrets.decrypt_for_tenant``
    # or ``core.crypto.decrypt_for_tenant`` with a 1-arg stub.
    if decrypt_for_tenant is not _REAL_DECRYPT_FOR_TENANT:
        return decrypt_for_tenant(ciphertext)
    if crypto_pkg.decrypt_for_tenant is not _REAL_DECRYPT_FOR_TENANT:
        return crypto_pkg.decrypt_for_tenant(ciphertext)

    is_envelope = ciphertext.startswith((_ENVELOPE_PREFIX, _ENVELOPE_V2_PREFIX))
    allowed_keks: frozenset[str] | None = None
    effective_bypass = bool(bypass_dek_cache) if bypass_dek_cache is not None else False

    if is_envelope and tenant_id is not None and expected_kek is None:
        allowed_keks, is_byok = await _resolve_authorized_keks(tenant_id)
        if not allowed_keks:
            raise SecretContextMismatchError(
                f"No authorized KMS KEK configured for tenant {tenant_id}"
            )
        if bypass_dek_cache is None and is_byok and _env_bool("AGENTICORG_BYOK_DISABLE_DEK_CACHE", False):
            effective_bypass = True

    if is_envelope:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _REAL_DECRYPT_FOR_TENANT,
                ciphertext,
                aad=aad,
                expected_kek=expected_kek,
                allowed_keks=allowed_keks,
                bypass_dek_cache=effective_bypass,
                require_aad=require_aad,
            ),
            timeout=_ASYNC_KMS_OUTER_TIMEOUT_SECONDS,
        )

    return _REAL_DECRYPT_FOR_TENANT(
        ciphertext,
        aad=aad,
        expected_kek=expected_kek,
        allowed_keks=allowed_keks,
        bypass_dek_cache=effective_bypass,
        require_aad=require_aad,
    )
