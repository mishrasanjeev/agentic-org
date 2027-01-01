# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""BYOK / CMEK validation, live round-trip probing, and ciphertext posture classification."""

from __future__ import annotations

import json
import re
import secrets
from typing import Any

from core.crypto.credential_vault import _GCM_PREFIX_RE, _PREFIX_RE
from core.crypto.envelope import decrypt_from_string, encrypt_to_string

# Canonical Google Cloud KMS symmetric cryptoKey resource name.
_KMS_KEK_RE = re.compile(
    r"^projects/[a-z][a-z0-9-]{4,28}[a-z0-9]"
    r"/locations/[a-z0-9-]{2,64}"
    r"/keyRings/[A-Za-z0-9_-]{1,63}"
    r"/cryptoKeys/[A-Za-z0-9_-]{1,63}$"
)


def validate_kms_kek_resource(resource: str) -> str:
    """Validate and return a canonical Google Cloud KMS cryptoKey resource name."""
    cleaned = str(resource or "").strip()
    if not _KMS_KEK_RE.fullmatch(cleaned):
        raise ValueError(
            "Invalid Cloud KMS KEK resource name; expected "
            "'projects/<project>/locations/<location>/keyRings/<ring>/cryptoKeys/<key>'"
        )
    return cleaned


def verify_byok_kek_roundtrip(kek_resource: str) -> dict[str, Any]:
    """Prove the runtime can encrypt and decrypt under a tenant's BYOK KMS key.

    Runs an AAD-bound v2 envelope round-trip against a random synthetic probe
    with DEK caching bypassed so disabled keys or missing IAM roles fail
    closed immediately.
    """
    validated = validate_kms_kek_resource(kek_resource)
    probe = secrets.token_bytes(32)
    aad = f"agenticorg:byok:probe:{validated}".encode()
    sealed = encrypt_to_string(probe, kek_resource=validated, aad=aad, version=2)
    recovered = decrypt_from_string(
        sealed,
        aad=aad,
        expected_kek=validated,
        bypass_dek_cache=True,
    )
    if recovered != probe:
        raise RuntimeError("BYOK KMS round-trip probe failed integrity verification")
    return {
        "verified": True,
        "kek_resource": validated,
        "envelope_version": 2,
        "aad_bound": True,
    }


def classify_ciphertext_tier(
    raw_blob: Any,
    *,
    tenant_byok_kek: str = "",
) -> dict[str, Any]:
    """Inspect a stored credential container without decrypting and return its security tier."""
    blob = raw_blob
    if isinstance(blob, str):
        stripped = blob.strip()
        if not stripped:
            return _empty_tier()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict) and "_encrypted" in parsed:
                    blob = parsed["_encrypted"]
            except json.JSONDecodeError:
                pass
    elif isinstance(blob, dict):
        if "_encrypted" in blob:
            blob = blob.get("_encrypted")
        elif not blob:
            return _empty_tier()
        else:
            return {
                "tier": "plaintext_unwrapped",
                "aad_bound": False,
                "kms_backed": False,
                "byok": False,
                "key_ref": None,
            }

    if not isinstance(blob, str) or not blob.strip():
        return _empty_tier()

    ct = blob.strip()
    byok_kek = str(tenant_byok_kek or "").strip()

    for prefix, version in (("env2:", 2), ("env1:", 1)):
        if ct.startswith(prefix):
            try:
                env = json.loads(ct[len(prefix) :])
                kek = str(env.get("kek") or "").strip()
            except (json.JSONDecodeError, AttributeError):
                return _malformed_tier()
            if not kek or not env.get("wrapped_dek"):
                return _malformed_tier()
            is_byok = bool(byok_kek and kek == byok_kek)
            suffix = "byok" if is_byok else "platform"
            return {
                "tier": f"env{version}_{suffix}",
                "aad_bound": version >= 2,
                "kms_backed": True,
                "byok": is_byok,
                "key_ref": kek,
            }

    m_gcm = _GCM_PREFIX_RE.match(ct)
    if m_gcm:
        return {
            "tier": "gcm_keyring",
            "aad_bound": True,
            "kms_backed": False,
            "byok": False,
            "key_ref": m_gcm.group(1),
        }

    m_fernet = _PREFIX_RE.match(ct)
    if m_fernet:
        return {
            "tier": "fernet_keyring",
            "aad_bound": False,
            "kms_backed": False,
            "byok": False,
            "key_ref": m_fernet.group(1),
        }

    return {
        "tier": "legacy_fernet",
        "aad_bound": False,
        "kms_backed": False,
        "byok": False,
        "key_ref": "legacy",
    }


def _empty_tier() -> dict[str, Any]:
    return {
        "tier": "empty",
        "aad_bound": False,
        "kms_backed": False,
        "byok": False,
        "key_ref": None,
    }


def _malformed_tier() -> dict[str, Any]:
    return {
        "tier": "malformed",
        "aad_bound": False,
        "kms_backed": False,
        "byok": False,
        "key_ref": None,
    }
