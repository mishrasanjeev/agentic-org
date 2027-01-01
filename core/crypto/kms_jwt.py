# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Cloud KMS asymmetric RS256 JWT signing for zero-private-key-export OAuth 2.0 flows.

Implements RFC 7515 compact JWS signing using Google Cloud KMS
``asymmetric_sign`` (RSA_SIGN_PKCS1_2048/3072/4096_SHA256) so RSA private keys
never leave Cloud KMS / Cloud HSM and are never persisted in Postgres or
container RAM.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
from typing import Any

from core.crypto.envelope import KMS_RPC_TIMEOUT_SECONDS, _get_kms, _kms_call

_KMS_KEY_VERSION_RE = re.compile(
    r"^projects/(?P<project>[a-z][a-z0-9-]{4,28}[a-z0-9])"
    r"/locations/[a-z0-9-]{2,64}"
    r"/keyRings/[A-Za-z0-9_-]{1,63}"
    r"/cryptoKeys/[A-Za-z0-9_-]{1,63}"
    r"/cryptoKeyVersions/[1-9][0-9]*$"
)

# Standard Castagnoli CRC32C polynomial (reversed) used by Cloud KMS integrity checks.
_CRC32C_POLY = 0x82F63B78
_CRC32C_TABLE: list[int] = []
for _i in range(256):
    _crc = _i
    for _ in range(8):
        _crc = (_crc >> 1) ^ _CRC32C_POLY if (_crc & 1) else (_crc >> 1)
    _CRC32C_TABLE.append(_crc)


def _crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc = _CRC32C_TABLE[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _configured_allowed_projects() -> frozenset[str] | None:
    raw = os.getenv("AGENTICORG_KMS_SIGNING_ALLOWED_PROJECTS", "").strip()
    if not raw:
        return None
    projects = frozenset(part.strip() for part in raw.split(",") if part.strip())
    return projects or None


def validate_kms_signing_key_version(
    key_version: str,
    *,
    allowed_projects: frozenset[str] | set[str] | None = None,
) -> str:
    """Validate a Cloud KMS cryptoKeyVersion resource name and enforce project allowlist."""
    cleaned = str(key_version or "").strip()
    match = _KMS_KEY_VERSION_RE.fullmatch(cleaned)
    if not match:
        raise ValueError(
            "Invalid Cloud KMS signing key version; expected "
            "'projects/<project>/locations/<loc>/keyRings/<ring>/cryptoKeys/<key>/cryptoKeyVersions/<n>'"
        )
    effective_projects = (
        frozenset(allowed_projects)
        if allowed_projects is not None
        else _configured_allowed_projects()
    )
    if effective_projects is not None and match.group("project") not in effective_projects:
        raise ValueError(
            "Cloud KMS signing key project is not authorized for this tenant/runtime"
        )
    return cleaned


def sign_rs256_jwt_with_kms(
    claims: dict[str, Any],
    *,
    key_version_name: str,
    kid: str | None = None,
    allowed_projects: frozenset[str] | set[str] | None = None,
) -> str:
    """Sign ``claims`` as an RFC 7515 compact RS256 JWS using Cloud KMS asymmetric_sign."""
    validated_name = validate_kms_signing_key_version(
        key_version_name,
        allowed_projects=allowed_projects,
    )
    header: dict[str, Any] = {"alg": "RS256", "typ": "JWT"}
    if kid:
        header["kid"] = kid

    header_b64 = _b64url(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")

    digest = hashlib.sha256(signing_input).digest()
    digest_crc = _crc32c(digest)

    client = _get_kms()
    request: dict[str, Any] = {
        "name": validated_name,
        "digest": {"sha256": digest},
        "digest_crc32c": digest_crc,
    }
    response = _kms_call(client.asymmetric_sign, request)

    resp_name = getattr(response, "name", "")
    if resp_name and resp_name != validated_name:
        raise RuntimeError("Cloud KMS asymmetric_sign response key name mismatch")
    if getattr(response, "verified_digest_crc32c", True) is False:
        raise RuntimeError("Cloud KMS rejected signing digest CRC32C checksum")

    signature = getattr(response, "signature", b"")
    if not isinstance(signature, (bytes, bytearray)) or not signature:
        raise RuntimeError("Cloud KMS asymmetric_sign returned empty signature")
    sig_bytes = bytes(signature)
    sig_crc = getattr(response, "signature_crc32c", None)
    if isinstance(sig_crc, int) and sig_crc != _crc32c(sig_bytes):
        raise RuntimeError("Cloud KMS asymmetric_sign response signature failed CRC32C check")

    return f"{header_b64}.{payload_b64}.{_b64url(sig_bytes)}"


async def sign_rs256_jwt_with_kms_async(
    claims: dict[str, Any],
    *,
    key_version_name: str,
    kid: str | None = None,
    allowed_projects: frozenset[str] | set[str] | None = None,
) -> str:
    """Non-blocking wrapper around ``sign_rs256_jwt_with_kms`` for async handlers."""
    outer_timeout = max(KMS_RPC_TIMEOUT_SECONDS + 2.0, 7.0)
    return await asyncio.wait_for(
        asyncio.to_thread(
            sign_rs256_jwt_with_kms,
            claims,
            key_version_name=key_version_name,
            kid=kid,
            allowed_projects=allowed_projects,
        ),
        timeout=outer_timeout,
    )
