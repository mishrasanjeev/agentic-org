# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Tier 3: Isolated Credential Broker & Egress Header-Injection Boundary.

Prevents agent orchestration / LangGraph runtimes from ever holding raw
third-party connector credentials in agent state or long-lived memory:

1. ``issue_handle`` seals a short-lived, HMAC-SHA256-authenticated opaque
   reference (``cbref_...``) bound to ``(tenant_id, company_id, connector_name,
   grant_id, credential_version, exp)`` with zero secret material inside.
2. ``resolve_and_inject_headers`` verifies handle integrity, expiry, tenant
   and company scope, active connector status, ``credential_version`` match
   (instant invalidation on rotation/delete), optional Grantex scope, and
   egress destination safety (pinned-DNS public URL + allowed host rules)
   before decrypting just-in-time via ``decrypt_for_tenant_async`` with
   mandatory AAD context binding.
3. ``execute_brokered_request`` injects the auth headers directly onto the
   wire via ``_GuardedAsyncClient`` and wipes decrypted material in ``finally``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select

from connectors.framework.base_connector import BaseConnector, _GuardedAsyncClient
from core.crypto.byok import classify_ciphertext_tier
from core.crypto.credential_vault import _load_keyring
from core.crypto.tenant_secrets import connector_config_aad, decrypt_for_tenant_async
from core.database import get_tenant_session
from core.models.connector import Connector
from core.models.connector_config import ConnectorConfig
from core.security.egress import build_pinned_async_transport, validate_public_url_async

logger = structlog.get_logger()

_HANDLE_PREFIX = "cbref_"
_HANDLE_HKDF_INFO = b"agenticorg:credential-broker:handle:v1"
_MAX_HANDLE_TTL_SECONDS = 300
_STRIPPED_CALLER_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie", "x-api-key", "api-key"}
)


class CredentialBrokerError(PermissionError):
    """Fail-closed error raised by the isolated credential broker."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class BrokerHandle:
    """Opaque credential reference safe to pass through agent runtimes."""

    handle: str
    handle_id: str
    tenant_id: str
    company_id: str | None
    connector_name: str
    credential_version: int
    expires_at: int


@dataclass(frozen=True)
class BrokerHandleClaims:
    """Verified claims extracted from an authenticated broker handle."""

    handle_id: str
    tenant_id: str
    company_id: str | None
    connector_name: str
    credential_version: int
    grant_id: str
    scopes: tuple[str, ...]
    exp: int


@dataclass
class BrokeredAuthContext:
    """Ephemeral auth headers resolved at the egress boundary only."""

    headers: dict[str, str]
    target_host: str
    connector_name: str
    credential_version: int
    encryption_tier: str
    grant_id: str

    def scrub(self) -> None:
        self.headers.clear()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def _derive_broker_mac_key(fernet_key_bytes: bytes) -> bytes:
    raw = base64.urlsafe_b64decode(fernet_key_bytes)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=_HANDLE_HKDF_INFO,
    ).derive(raw)


def _sign_handle_payload(payload_b64: str) -> str:
    keyring = _load_keyring()
    _kid, active_key = keyring[0]
    mac_key = _derive_broker_mac_key(active_key)
    sig = hmac.new(mac_key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64url_encode(sig)


def _verify_handle_signature(payload_b64: str, sig_b64: str) -> bool:
    try:
        expected_sig = _b64url_decode(sig_b64)
    except (ValueError, UnicodeEncodeError):
        return False
    for _kid, key_bytes in _load_keyring():
        mac_key = _derive_broker_mac_key(key_bytes)
        candidate = hmac.new(mac_key, payload_b64.encode("ascii"), hashlib.sha256).digest()
        if hmac.compare_digest(candidate, expected_sig):
            return True
    return False


def _validate_target_host_allowlist(
    target_url: str,
    *,
    allowed_hosts: tuple[str, ...] | frozenset[str] | None = None,
    allowed_host_suffixes: tuple[str, ...] | frozenset[str] | None = None,
) -> str:
    parsed = urlparse(target_url)
    host = (parsed.hostname or "").rstrip(".").lower()
    if parsed.scheme != "https" or not host:
        raise CredentialBrokerError(400, "invalid_target_url", "Brokered egress requires an HTTPS target URL")
    if allowed_hosts is not None or allowed_host_suffixes is not None:
        exact = {h.rstrip(".").lower() for h in (allowed_hosts or ())}
        suffixes = tuple(s.rstrip(".").lower() for s in (allowed_host_suffixes or ()))
        if host not in exact and not any(host.endswith(s) for s in suffixes):
            raise CredentialBrokerError(
                403,
                "egress_host_not_allowed",
                f"Target host '{host}' is not allowed for this connector's brokered credentials",
            )
    return host


def _derive_upstream_headers(creds: dict[str, Any]) -> dict[str, str]:
    """Derive minimal outbound HTTP auth headers from decrypted connector secrets."""
    auth_header_name = str(creds.get("auth_header") or "").strip()
    if auth_header_name:
        secret_val = str(
            creds.get("auth_secret")
            or creds.get("api_key")
            or creds.get("access_token")
            or creds.get("token")
            or ""
        ).strip()
        if secret_val:
            if auth_header_name.lower() == "authorization" and " " not in secret_val:
                return {"Authorization": f"Bearer {secret_val}"}
            return {auth_header_name: secret_val}

    access_token = str(creds.get("access_token") or creds.get("bot_token") or creds.get("token") or "").strip()
    if access_token:
        return {"Authorization": f"Bearer {access_token}"}

    api_key = str(creds.get("api_key") or creds.get("api_token") or "").strip()
    if api_key:
        return {"Authorization": f"Bearer {api_key}"}

    raise CredentialBrokerError(
        422,
        "unsupported_broker_credential_shape",
        "Connector credentials do not contain a bearer token or API key for direct header injection",
    )


class CredentialBroker:
    """Stateless HMAC-sealed credential handle issuer and just-in-time egress injector."""

    def issue_handle(
        self,
        tenant_id: str | uuid.UUID,
        connector_name: str,
        *,
        company_id: str | uuid.UUID | None = None,
        credential_version: int = 1,
        grant_id: str = "",
        scopes: tuple[str, ...] | list[str] = (),
        ttl_seconds: int = 60,
    ) -> BrokerHandle:
        bounded_ttl = max(5, min(int(ttl_seconds), _MAX_HANDLE_TTL_SECONDS))
        now = int(time.time())
        exp = now + bounded_ttl
        handle_id = f"cbh_{secrets.token_hex(12)}"
        norm_tenant = str(tenant_id).strip().lower()
        norm_company = str(company_id).strip().lower() if company_id is not None else None
        norm_connector = str(connector_name or "").strip().lower()
        if not norm_tenant or not norm_connector:
            raise CredentialBrokerError(400, "invalid_handle_request", "tenant_id and connector_name are required")

        payload = {
            "v": 1,
            "jti": handle_id,
            "tid": norm_tenant,
            "cid": norm_company,
            "conn": norm_connector,
            "ver": int(credential_version),
            "gid": str(grant_id or ""),
            "scp": [str(s) for s in scopes if str(s).strip()],
            "iat": now,
            "exp": exp,
        }
        payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        sig_b64 = _sign_handle_payload(payload_b64)
        token = f"{_HANDLE_PREFIX}{payload_b64}.{sig_b64}"
        return BrokerHandle(
            handle=token,
            handle_id=handle_id,
            tenant_id=norm_tenant,
            company_id=norm_company,
            connector_name=norm_connector,
            credential_version=int(credential_version),
            expires_at=exp,
        )

    async def issue_handle_for_connector(
        self,
        *,
        tenant_id: str | uuid.UUID,
        company_id: str | uuid.UUID | None = None,
        connector_name: str,
        grant_id: str = "",
        scopes: tuple[str, ...] | list[str] = (),
        ttl_seconds: int = 60,
    ) -> BrokerHandle:
        """Look up the active connector's current credential_version and issue a handle."""
        tid = uuid.UUID(str(tenant_id))
        company_uuid = uuid.UUID(str(company_id)) if company_id else None
        norm_connector = str(connector_name or "").strip().lower()
        async with get_tenant_session(tid, company_uuid) as session:
            conn_status = (
                await session.execute(
                    select(Connector.status).where(
                        Connector.tenant_id == tid,
                        Connector.name == norm_connector,
                    )
                )
            ).scalar_one_or_none()
            if isinstance(conn_status, str) and conn_status.lower() != "active":
                raise CredentialBrokerError(
                    403,
                    "connector_inactive",
                    f"Connector '{norm_connector}' is not active",
                )
            cc = (
                await session.execute(
                    select(ConnectorConfig).where(
                        ConnectorConfig.tenant_id == tid,
                        (
                            ConnectorConfig.company_id == company_uuid
                            if company_uuid is not None
                            else ConnectorConfig.company_id.is_(None)
                        ),
                        ConnectorConfig.connector_name == norm_connector,
                    )
                )
            ).scalar_one_or_none()
        if cc is None or not cc.credentials_encrypted:
            raise CredentialBrokerError(
                404,
                "credentials_missing",
                f"No encrypted credentials available for connector '{norm_connector}'",
            )
        if str(cc.status or "").lower() in {"deleted", "revoked", "disabled"}:
            raise CredentialBrokerError(
                403,
                "credentials_revoked",
                f"Credentials for connector '{norm_connector}' have been revoked",
            )
        return self.issue_handle(
            tenant_id=tid,
            company_id=company_uuid,
            connector_name=norm_connector,
            credential_version=int(getattr(cc, "credential_version", 1) or 1),
            grant_id=grant_id,
            scopes=scopes,
            ttl_seconds=ttl_seconds,
        )

    def verify_handle(
        self,
        handle_token: str,
        *,
        expected_tenant_id: str | uuid.UUID,
        expected_company_id: str | uuid.UUID | None = None,
        expected_connector_name: str | None = None,
    ) -> BrokerHandleClaims:
        raw = str(handle_token or "").strip()
        if not raw.startswith(_HANDLE_PREFIX):
            raise CredentialBrokerError(401, "invalid_handle", "Malformed credential broker handle")
        body = raw[len(_HANDLE_PREFIX) :]
        if "." not in body:
            raise CredentialBrokerError(401, "invalid_handle", "Malformed credential broker handle")
        payload_b64, sig_b64 = body.split(".", 1)
        if not _verify_handle_signature(payload_b64, sig_b64):
            raise CredentialBrokerError(401, "invalid_handle_signature", "Credential broker handle signature invalid")

        try:
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise CredentialBrokerError(401, "invalid_handle_payload", "Unreadable credential broker handle") from exc

        exp = int(payload.get("exp") or 0)
        if exp <= int(time.time()):
            raise CredentialBrokerError(401, "handle_expired", "Credential broker handle has expired")

        tid = str(payload.get("tid") or "").strip().lower()
        if tid != str(expected_tenant_id).strip().lower():
            raise CredentialBrokerError(403, "tenant_mismatch", "Credential broker handle belongs to another tenant")

        cid = payload.get("cid")
        norm_cid = str(cid).strip().lower() if cid is not None else None
        norm_expected_cid = str(expected_company_id).strip().lower() if expected_company_id is not None else None
        if norm_cid != norm_expected_cid:
            raise CredentialBrokerError(403, "company_mismatch", "Credential broker handle company scope mismatch")

        conn = str(payload.get("conn") or "").strip().lower()
        if expected_connector_name and conn != str(expected_connector_name).strip().lower():
            raise CredentialBrokerError(403, "connector_mismatch", "Credential broker handle connector mismatch")

        return BrokerHandleClaims(
            handle_id=str(payload.get("jti") or ""),
            tenant_id=tid,
            company_id=norm_cid,
            connector_name=conn,
            credential_version=int(payload.get("ver") or 1),
            grant_id=str(payload.get("gid") or ""),
            scopes=tuple(str(s) for s in (payload.get("scp") or [])),
            exp=exp,
        )

    async def resolve_and_inject_headers(
        self,
        handle_token: str,
        *,
        expected_tenant_id: str | uuid.UUID,
        expected_company_id: str | uuid.UUID | None = None,
        expected_connector_name: str | None = None,
        target_url: str,
        required_scope: str | None = None,
        allowed_hosts: tuple[str, ...] | frozenset[str] | None = None,
        allowed_host_suffixes: tuple[str, ...] | frozenset[str] | None = None,
        require_dns: bool = True,
    ) -> BrokeredAuthContext:
        claims = self.verify_handle(
            handle_token,
            expected_tenant_id=expected_tenant_id,
            expected_company_id=expected_company_id,
            expected_connector_name=expected_connector_name,
        )
        if required_scope and required_scope not in claims.scopes:
            raise CredentialBrokerError(
                403,
                "scope_denied",
                f"Credential broker handle does not grant required scope '{required_scope}'",
            )

        target_host = _validate_target_host_allowlist(
            target_url,
            allowed_hosts=allowed_hosts,
            allowed_host_suffixes=allowed_host_suffixes,
        )
        try:
            await validate_public_url_async(target_url, allowed_schemes=("https",), require_dns=require_dns)
        except ValueError as exc:
            raise CredentialBrokerError(403, "egress_blocked", str(exc)) from exc

        tid = uuid.UUID(claims.tenant_id)
        company_uuid = uuid.UUID(claims.company_id) if claims.company_id else None

        async with get_tenant_session(tid, company_uuid) as session:
            conn_status = (
                await session.execute(
                    select(Connector.status).where(
                        Connector.tenant_id == tid,
                        Connector.name == claims.connector_name,
                    )
                )
            ).scalar_one_or_none()
            if isinstance(conn_status, str) and conn_status.lower() != "active":
                raise CredentialBrokerError(
                    403,
                    "connector_inactive",
                    f"Connector '{claims.connector_name}' is not active",
                )

            cc = (
                await session.execute(
                    select(ConnectorConfig).where(
                        ConnectorConfig.tenant_id == tid,
                        (
                            ConnectorConfig.company_id == company_uuid
                            if company_uuid is not None
                            else ConnectorConfig.company_id.is_(None)
                        ),
                        ConnectorConfig.connector_name == claims.connector_name,
                    )
                )
            ).scalar_one_or_none()

        if cc is None or not cc.credentials_encrypted:
            raise CredentialBrokerError(
                404,
                "credentials_missing",
                f"No encrypted credentials available for connector '{claims.connector_name}'",
            )
        if str(cc.status or "").lower() in {"deleted", "revoked", "disabled"}:
            raise CredentialBrokerError(
                403,
                "credentials_revoked",
                f"Credentials for connector '{claims.connector_name}' have been revoked",
            )
        current_version = int(getattr(cc, "credential_version", 1) or 1)
        if current_version != claims.credential_version:
            raise CredentialBrokerError(
                401,
                "credential_version_mismatch",
                "Connector credentials were rotated or revoked after this broker handle was issued",
            )

        tier_info = classify_ciphertext_tier(cc.credentials_encrypted)
        raw_blob = cc.credentials_encrypted
        if isinstance(raw_blob, str):
            raw_blob = json.loads(raw_blob)
        if not isinstance(raw_blob, dict) or "_encrypted" not in raw_blob:
            raise CredentialBrokerError(
                403,
                "plaintext_refused",
                "Credential broker refuses unwrapped or non-encrypted connector credentials",
            )

        aad = connector_config_aad(tid, company_uuid, claims.connector_name)
        creds: dict[str, Any] = {}
        try:
            plaintext = await decrypt_for_tenant_async(
                raw_blob["_encrypted"],
                tenant_id=tid,
                aad=aad,
            )
            parsed = json.loads(plaintext)
            if not isinstance(parsed, dict):
                raise CredentialBrokerError(500, "invalid_secret_payload", "Decrypted credentials are not an object")
            creds = parsed
            headers = _derive_upstream_headers(creds)
        finally:
            creds.clear()

        logger.info(
            "credential_broker_resolved",
            tenant_id=claims.tenant_id,
            connector=claims.connector_name,
            grant_id=claims.grant_id,
            handle_id=claims.handle_id,
            target_host=target_host,
            encryption_tier=tier_info["tier"],
            credential_version=current_version,
        )
        return BrokeredAuthContext(
            headers=headers,
            target_host=target_host,
            connector_name=claims.connector_name,
            credential_version=current_version,
            encryption_tier=str(tier_info["tier"]),
            grant_id=claims.grant_id,
        )

    async def execute_brokered_request(
        self,
        handle_token: str,
        *,
        method: str,
        target_url: str,
        expected_tenant_id: str | uuid.UUID,
        expected_company_id: str | uuid.UUID | None = None,
        expected_connector_name: str | None = None,
        required_scope: str | None = None,
        allowed_hosts: tuple[str, ...] | frozenset[str] | None = None,
        allowed_host_suffixes: tuple[str, ...] | frozenset[str] | None = None,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
        require_dns: bool = True,
    ) -> httpx.Response:
        """Resolve credentials at the egress boundary, inject headers on the wire, and scrub."""
        auth_ctx = await self.resolve_and_inject_headers(
            handle_token,
            expected_tenant_id=expected_tenant_id,
            expected_company_id=expected_company_id,
            expected_connector_name=expected_connector_name,
            target_url=target_url,
            required_scope=required_scope,
            allowed_hosts=allowed_hosts,
            allowed_host_suffixes=allowed_host_suffixes,
            require_dns=require_dns,
        )
        outbound_headers = {
            k: v
            for k, v in (headers or {}).items()
            if str(k).strip().lower() not in _STRIPPED_CALLER_HEADERS
        }
        outbound_headers.update(auth_ctx.headers)
        effective_transport = transport or build_pinned_async_transport(require_dns=require_dns)
        try:
            async with _GuardedAsyncClient(
                connector_name=auth_ctx.connector_name,
                require_dns=require_dns,
                transport=effective_transport,
                timeout=timeout_seconds,
                follow_redirects=False,
            ) as client:
                return await client.request(
                    method=method.upper(),
                    url=target_url,
                    headers=outbound_headers,
                    params=params,
                    json=json_body,
                )
        # enterprise-gate: broad-except-ok reason=logs-sanitized-egress-error-and-reraises
        except Exception as exc:
            sanitized = BaseConnector._sanitize_health_error(exc)
            logger.warning(
                "credential_broker_egress_failed",
                connector=auth_ctx.connector_name,
                target_host=auth_ctx.target_host,
                error=sanitized,
            )
            raise
        finally:
            outbound_headers.clear()
            auth_ctx.scrub()


_DEFAULT_BROKER = CredentialBroker()


def get_credential_broker() -> CredentialBroker:
    """Return the shared stateless ``CredentialBroker`` instance."""
    return _DEFAULT_BROKER
