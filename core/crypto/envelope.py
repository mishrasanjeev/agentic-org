"""Envelope encryption with optional customer-managed keys (BYOK / CMEK).

Envelope encryption pattern:
  - Each plaintext is encrypted with a per-message Data Encryption Key (DEK).
  - The DEK itself is wrapped (encrypted) by a Key Encryption Key (KEK).
  - We store the encrypted payload + wrapped DEK together.

Why it matters:
  - We can rotate KEKs without re-encrypting every payload (just re-wrap
    the DEKs).
  - Customers who want BYOK can point us at their own KMS key; their
    wrapped DEKs can only be unwrapped with their key, so we can't
    read their data out-of-band.

Default behavior:
  - Platform-managed KEK via Google Cloud KMS at
    ``projects/.../locations/.../keyRings/agenticorg/cryptoKeys/dek-kek``.
  - Override per tenant by setting ``tenants.byok_kek_resource`` to a
    customer-owned KMS resource name.

Plaintext format:
  {
    "version": 1,
    "kek": "<kms-resource-name>",
    "wrapped_dek": "<base64>",
    "nonce": "<base64>",
    "ciphertext": "<base64>"
  }
"""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import os
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

import structlog

logger = structlog.get_logger()

# Platform default KEK — settable via environment.
_DEFAULT_KEK_RESOURCE = os.getenv("AGENTICORG_PLATFORM_KEK", "")

# Bound Cloud KMS gRPC calls so a degraded KMS endpoint fails fast instead of
# hanging request workers indefinitely.
KMS_RPC_TIMEOUT_SECONDS = float(os.getenv("AGENTICORG_KMS_RPC_TIMEOUT_SECONDS", "5.0"))

# Short-TTL process-local unwrapped DEK cache keyed by (kek_resource, sha256(wrapped_dek)).
# Eliminates repeated KMS round-trips on hot agent/tool loops while keeping
# revocation/rotation exposure bounded to 60s.
_DEK_CACHE_TTL_SECONDS = float(os.getenv("AGENTICORG_DEK_CACHE_TTL_SECONDS", "60.0"))
_DEK_CACHE_MAX_ENTRIES = 512
_dek_cache: OrderedDict[tuple[int, str, bytes], tuple[float, bytes]] = OrderedDict()
_dek_cache_lock = threading.Lock()

# Import the KMS client lazily so tests can run without it installed.
_kms_client = None
_kms_client_lock = threading.Lock()


def clear_dek_cache() -> None:
    """Clear the process-local unwrapped DEK cache (used on key rotation and in tests)."""
    with _dek_cache_lock:
        _dek_cache.clear()


def _get_kms():
    global _kms_client
    if _kms_client is not None:
        return _kms_client
    with _kms_client_lock:
        if _kms_client is not None:
            return _kms_client
        try:
            from google.cloud import kms
        except ImportError as exc:
            raise RuntimeError(
                "google-cloud-kms is required for BYOK/CMEK. "
                "Run: pip install google-cloud-kms"
            ) from exc
        _kms_client = kms.KeyManagementServiceClient()
        return _kms_client


def _kms_call(method, request: dict) -> object:
    """Invoke a KMS client method with an explicit RPC timeout when supported."""
    try:
        sig = inspect.signature(method)
        accepts_timeout = "timeout" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (ValueError, TypeError):
        accepts_timeout = True
    if accepts_timeout:
        return method(request=request, timeout=KMS_RPC_TIMEOUT_SECONDS)
    return method(request=request)


@dataclass
class EncryptedPayload:
    """Tagged envelope — serialize with ``to_json()``."""

    kek: str
    wrapped_dek: bytes
    nonce: bytes
    ciphertext: bytes
    version: int = 1

    def to_json(self) -> str:
        return json.dumps(
            {
                "version": self.version,
                "kek": self.kek,
                "wrapped_dek": base64.b64encode(self.wrapped_dek).decode(),
                "nonce": base64.b64encode(self.nonce).decode(),
                "ciphertext": base64.b64encode(self.ciphertext).decode(),
            }
        )

    @classmethod
    def from_json(cls, payload: str) -> EncryptedPayload:
        d = json.loads(payload)
        return cls(
            version=int(d["version"]),
            kek=d["kek"],
            wrapped_dek=base64.b64decode(d["wrapped_dek"]),
            nonce=base64.b64decode(d["nonce"]),
            ciphertext=base64.b64decode(d["ciphertext"]),
        )


def _aes_gcm_encrypt(
    key: bytes,
    plaintext: bytes,
    aad: bytes | None = None,
) -> tuple[bytes, bytes]:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = secrets.token_bytes(12)
    aes = AESGCM(key)
    ct = aes.encrypt(nonce, plaintext, aad)
    return nonce, ct


def _aes_gcm_decrypt(
    key: bytes,
    nonce: bytes,
    ciphertext: bytes,
    aad: bytes | None = None,
) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    aes = AESGCM(key)
    return aes.decrypt(nonce, ciphertext, aad)


def _wrap_dek(kek_resource: str, dek: bytes) -> bytes:
    """Wrap a DEK with the KEK via Cloud KMS."""
    client = _get_kms()
    response = _kms_call(client.encrypt, {"name": kek_resource, "plaintext": dek})
    return response.ciphertext


def _unwrap_dek(
    kek_resource: str,
    wrapped: bytes,
    *,
    bypass_cache: bool = False,
) -> bytes:
    client = _get_kms()
    ttl = 0.0 if bypass_cache else _DEK_CACHE_TTL_SECONDS
    cache_key = (id(client), kek_resource, hashlib.sha256(wrapped).digest())
    now = time.monotonic()
    if ttl > 0:
        with _dek_cache_lock:
            entry = _dek_cache.get(cache_key)
            if entry is not None:
                expires_at, cached_dek = entry
                if expires_at > now:
                    _dek_cache.move_to_end(cache_key)
                    return cached_dek
                _dek_cache.pop(cache_key, None)

    response = _kms_call(client.decrypt, {"name": kek_resource, "ciphertext": wrapped})
    dek = response.plaintext
    if ttl > 0:
        with _dek_cache_lock:
            _dek_cache[cache_key] = (now + ttl, dek)
            _dek_cache.move_to_end(cache_key)
            while len(_dek_cache) > _DEK_CACHE_MAX_ENTRIES:
                _dek_cache.popitem(last=False)
    return dek


def encrypt(
    plaintext: bytes,
    kek_resource: str | None = None,
    *,
    aad: bytes | None = None,
    version: int | None = None,
) -> EncryptedPayload:
    """Encrypt bytes with envelope encryption.

    ``kek_resource`` overrides the platform default — pass a customer's
    KMS resource name here to get BYOK behaviour for that payload.
    When ``aad`` is supplied, AES-256-GCM authenticates it alongside the
    ciphertext and defaults to envelope ``version=2``.
    """
    # Read the env var at call time (not import time) so tests can
    # set/unset it dynamically.
    kek = kek_resource or _DEFAULT_KEK_RESOURCE or os.getenv("AGENTICORG_PLATFORM_KEK", "")
    if not kek:
        raise RuntimeError(
            "No KEK configured. Set AGENTICORG_PLATFORM_KEK or pass kek_resource."
        )

    resolved_version = version if version is not None else (2 if aad is not None else 1)
    dek = secrets.token_bytes(32)  # 256-bit AES-GCM DEK
    nonce, ciphertext = _aes_gcm_encrypt(dek, plaintext, aad=aad)
    wrapped = _wrap_dek(kek, dek)

    return EncryptedPayload(
        kek=kek,
        wrapped_dek=wrapped,
        nonce=nonce,
        ciphertext=ciphertext,
        version=resolved_version,
    )


def decrypt(
    payload: EncryptedPayload,
    *,
    aad: bytes | None = None,
    expected_kek: str | None = None,
    allowed_keks: frozenset[str] | set[str] | None = None,
    bypass_dek_cache: bool = False,
) -> bytes:
    """Inverse of ``encrypt`` — verifies KEK authorization and unwraps the DEK."""
    if expected_kek is not None and payload.kek != expected_kek:
        raise ValueError("Envelope KEK does not match expected tenant KEK")
    if allowed_keks is not None and payload.kek not in allowed_keks:
        raise ValueError("Envelope KEK is not authorized for this tenant")
    if payload.version >= 2 and aad is None:
        raise ValueError("Envelope v2 ciphertext requires AAD context for decryption")

    if bypass_dek_cache:
        dek = _unwrap_dek(payload.kek, payload.wrapped_dek, bypass_cache=True)
    else:
        dek = _unwrap_dek(payload.kek, payload.wrapped_dek)
    try:
        effective_aad = aad if payload.version >= 2 else None
        return _aes_gcm_decrypt(dek, payload.nonce, payload.ciphertext, aad=effective_aad)
    finally:
        # Best effort — scrub the DEK from memory.
        del dek


def encrypt_to_string(
    plaintext: bytes,
    kek_resource: str | None = None,
    *,
    aad: bytes | None = None,
    version: int | None = None,
) -> str:
    """Convenience — return the JSON-encoded envelope as a string."""
    return encrypt(plaintext, kek_resource, aad=aad, version=version).to_json()


def decrypt_from_string(
    payload: str,
    *,
    aad: bytes | None = None,
    expected_kek: str | None = None,
    allowed_keks: frozenset[str] | set[str] | None = None,
    bypass_dek_cache: bool = False,
) -> bytes:
    return decrypt(
        EncryptedPayload.from_json(payload),
        aad=aad,
        expected_kek=expected_kek,
        allowed_keks=allowed_keks,
        bypass_dek_cache=bypass_dek_cache,
    )
