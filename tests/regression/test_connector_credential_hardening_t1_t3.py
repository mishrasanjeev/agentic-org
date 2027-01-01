# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
# ruff: noqa: S105, S106, S107 — synthetic test tokens and keys only
"""End-to-end regression suite for Tiers 1-3 connector credential hardening.

Covers:
  - Tier 1: gcp:// secret_ref lockdown, credential shredding on DELETE,
    token_refresh skipping deleted/revoked connectors, cross-replica Redis
    epoch cache invalidation + bounded LRU/TTL + memory scrubbing, and zero
    blocking decrypt_for_tenant calls inside async connector paths.
  - Tier 2: env2: KMS envelope AAD binding + pre-unwrap KEK ownership check,
    agko_gcm_v{kid}$ HKDF-SHA256 AES-256-GCM keyring AAD binding + verify_all
    and rewrap integration, AGENTICORG_REQUIRE_KMS_ENVELOPE,
    AGENTICORG_CRYPTO_REQUIRE_AAD, AGENTICORG_BYOK_DISABLE_DEK_CACHE, and
    admin-only /connectors/security-posture and /connectors/byok/verify.
  - Tier 3: Zero-private-key-export Cloud KMS asymmetric RS256 JWT signing in
    SalesforceConnector, and isolated CredentialBroker handle issuance,
    wire-only header injection, scope/version/tenant/SSRF enforcement, and
    post-request memory scrubbing.
"""

from __future__ import annotations

import ast
import base64
import json
import pathlib
import time
import types
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed
from fastapi.testclient import TestClient

from connectors.framework.base_connector import BaseConnector, clear_gcp_secret_cache, validate_gcp_secret_ref
from connectors.marketing.salesforce import SalesforceConnector
from connectors.registry import ConnectorRegistry
from core.connectors.cache_invalidation import (
    _epoch_key,
    publish_connector_invalidation,
)
from core.crypto import (
    KmsEnvelopeRequiredError,
    SecretContextMismatchError,
    connector_config_aad,
    decrypt_for_tenant,
    decrypt_for_tenant_async,
    encrypt_for_tenant,
)
from core.crypto.byok import classify_ciphertext_tier, validate_kms_kek_resource, verify_byok_kek_roundtrip
from core.crypto.credential_vault import (
    VaultKeyNotConfiguredError,
    assert_vault_key_configured,
    decrypt_credential,
    decrypt_credential_with_aad,
    encrypt_credential,
    encrypt_credential_with_aad,
)
from core.crypto.envelope import clear_dek_cache
from core.crypto.kms_jwt import _crc32c, sign_rs256_jwt_with_kms, validate_kms_signing_key_version
from core.crypto.rewrap import _stamp_kid
from core.crypto.verify_all import parse_ciphertext, parse_encrypted_container
from core.models.connector import Connector
from core.models.connector_config import ConnectorConfig
from core.rbac import ROLE_SCOPES
from core.tool_gateway.credential_broker import (
    CredentialBroker,
    CredentialBrokerError,
)
from core.tool_gateway.gateway import ToolGateway

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
TENANT_A = uuid.UUID("11111111-1111-4111-8111-111111111111")
TENANT_B = uuid.UUID("22222222-2222-4222-8222-222222222222")
COMPANY_1 = uuid.UUID("33333333-3333-4333-8333-333333333333")
COMPANY_2 = uuid.UUID("44444444-4444-4444-8444-444444444444")

PLATFORM_KEK = "projects/acme-platform-01/locations/global/keyRings/platform-ring/cryptoKeys/platform-kek"
BYOK_KEK_A = "projects/tenant-a-kms-01/locations/asia-south1/keyRings/byok-ring/cryptoKeys/tenant-a-kek"
BYOK_KEK_B = "projects/tenant-b-kms-01/locations/asia-south1/keyRings/byok-ring/cryptoKeys/tenant-b-kek"
KMS_SIGNING_VER = (
    "projects/acme-kms-01/locations/global/keyRings/oauth-ring/cryptoKeys/sf-jwt/cryptoKeyVersions/1"
)


class _FakeKMS:
    """In-memory symmetric KMS wrap/unwrap stub tracking per-KEK calls."""

    def __init__(self, *, disabled_keks: set[str] | None = None) -> None:
        self.disabled_keks: set[str] = set(disabled_keks or set())
        self.wrap_calls: list[str] = []
        self.unwrap_calls: list[str] = []

    def wrap(self, kek: str, dek: bytes) -> bytes:
        self.wrap_calls.append(kek)
        if kek in self.disabled_keks:
            raise RuntimeError(f"KMS key disabled: {kek}")
        payload = json.dumps({"kek": kek, "dek": base64.b64encode(dek).decode("ascii")}).encode("utf-8")
        return b"FAKEKMS:" + payload

    def unwrap(self, kek: str, wrapped: bytes, bypass_cache: bool = False) -> bytes:  # noqa: ARG002
        self.unwrap_calls.append(kek)
        if kek in self.disabled_keks:
            raise RuntimeError(f"KMS key disabled: {kek}")
        assert wrapped.startswith(b"FAKEKMS:")
        data = json.loads(wrapped[len(b"FAKEKMS:") :].decode("utf-8"))
        if data["kek"] != kek:
            raise ValueError("KMS key mismatch during unwrap")
        return base64.b64decode(data["dek"])


class _FakeAsyncRedis:
    """Minimal async Redis double supporting setex/get/publish for cross-replica tests."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.published: list[tuple[str, str]] = []

    async def setex(self, key: str, _ttl: int, value: str) -> bool:
        self.kv[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1


@pytest.fixture
def vault_keyring_v1(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    k1 = Fernet.generate_key().decode("ascii")
    k2 = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", f"v1:{k1}")
    monkeypatch.delenv("AGENTICORG_PLATFORM_KEK", raising=False)
    monkeypatch.delenv("AGENTICORG_PLATFORM_PREVIOUS_KEKS", raising=False)
    monkeypatch.delenv("AGENTICORG_REQUIRE_KMS_ENVELOPE", raising=False)
    monkeypatch.delenv("AGENTICORG_CRYPTO_REQUIRE_AAD", raising=False)
    monkeypatch.delenv("AGENTICORG_BYOK_DISABLE_DEK_CACHE", raising=False)
    monkeypatch.delenv("AGENTICORG_BYOK_STRICT_KEK_MATCH", raising=False)
    clear_dek_cache()
    clear_gcp_secret_cache()
    yield k1, k2
    clear_dek_cache()
    clear_gcp_secret_cache()


@contextmanager
def _api_client(*, tenant_id: uuid.UUID = TENANT_A, role: str = "admin"):
    """Authenticated TestClient without touching ambient Redis or DB user state."""
    from api.main import app as _app

    orig_lifespan = _app.router.lifespan_context

    @asynccontextmanager
    async def _test_lifespan(_app_obj):
        yield

    _app.router.lifespan_context = _test_lifespan
    scopes = list(ROLE_SCOPES.get(role, ROLE_SCOPES["cfo"]))
    claims = {
        "sub": "user@example.test",
        "role": role,
        "agenticorg:tenant_id": str(tenant_id),
        "agenticorg:domains": None if role == "admin" else ["finance"],
        "agenticorg:user_id": str(uuid.uuid4()),
        "grantex:scopes": scopes,
    }

    async def _fake_validate(_token: str) -> dict[str, Any]:
        return claims

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    try:
        with (
            patch("core.auth_state._get_redis", AsyncMock(return_value=None)),
            patch("core.auth_state._load_user_state_from_db", AsyncMock(side_effect=RuntimeError("no db"))),
            patch("core.auth_state.check_window_rate", AsyncMock(return_value=False)),
            patch("auth.grantex_middleware.is_ip_blocked", return_value=False),
            patch("auth.grantex_middleware.record_auth_failure", side_effect=_noop),
            patch("auth.grantex_middleware.clear_auth_failures", side_effect=_noop),
            patch("auth.grantex_middleware.validate_token", side_effect=_fake_validate),
            patch("auth.grantex_middleware.check_user_session_state", AsyncMock(return_value=None)),
            patch("auth.grantex_middleware.extract_tenant_id", return_value=str(tenant_id)),
            patch("auth.grantex_middleware.extract_scopes", return_value=scopes),
            TestClient(_app, raise_server_exceptions=False) as client,
        ):
            yield client, {"Authorization": "Bearer synthetic-test-jwt"}
    finally:
        _app.router.lifespan_context = orig_lifespan


def _mock_tenant_kek(byok_by_tenant: dict[uuid.UUID, str]):
    async def _lookup(tenant_id: uuid.UUID) -> str:
        return byok_by_tenant.get(tenant_id, "")

    return _lookup


# ══════════════════════════════════════════════════════════════════════════════
# TIER 1 TESTS: secret_ref lockdown, DELETE shredding, cache invalidation, async
# ══════════════════════════════════════════════════════════════════════════════


def test_tier1_gcp_secret_ref_lockdown_blocks_cross_tenant_and_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """gcp:// secret_ref is blocked by default and strictly tenant-prefixed when opted in."""
    monkeypatch.delenv("AGENTICORG_CONNECTOR_GCP_SECRET_REF_ENABLED", raising=False)
    monkeypatch.delenv("AGENTICORG_CONNECTOR_GCP_SECRET_PROJECT", raising=False)
    monkeypatch.delenv("AGENTICORG_CONNECTOR_GCP_SECRET_PREFIX", raising=False)

    # Disabled by default in strict / tenant-bound mode
    with pytest.raises(PermissionError, match="disabled"):
        validate_gcp_secret_ref(
            "gcp://projects/prod-proj/secrets/AGENTICORG_VAULT_KEYRING/versions/latest",
            tenant_id=str(TENANT_A),
            strict_override=True,
        )

    # Opt in, bound to a dedicated customer-secrets project
    monkeypatch.setenv("AGENTICORG_CONNECTOR_GCP_SECRET_REF_ENABLED", "true")
    monkeypatch.setenv("AGENTICORG_CONNECTOR_GCP_SECRET_PROJECT", "cust-secrets-proj")
    monkeypatch.setenv("AGENTICORG_CONNECTOR_GCP_SECRET_PREFIX", "tenant-{tenant_id}-")

    # 1. Wrong project (platform project) -> refused
    with pytest.raises(PermissionError, match="project"):
        validate_gcp_secret_ref(
            f"gcp://projects/platform-proj/secrets/tenant-{TENANT_A}-sf/versions/latest",
            tenant_id=str(TENANT_A),
            strict_override=True,
        )

    # 2. Platform secret name in same project -> refused
    with pytest.raises(PermissionError, match="scoped to the authenticated tenant"):
        validate_gcp_secret_ref(
            "gcp://projects/cust-secrets-proj/secrets/AGENTICORG_VAULT_KEYRING/versions/latest",
            tenant_id=str(TENANT_A),
            strict_override=True,
        )

    # 3. Cross-tenant secret (Tenant A referencing Tenant B's secret) -> refused
    with pytest.raises(PermissionError, match="scoped to the authenticated tenant"):
        validate_gcp_secret_ref(
            f"gcp://projects/cust-secrets-proj/secrets/tenant-{TENANT_B}-sf/versions/latest",
            tenant_id=str(TENANT_A),
            strict_override=True,
        )

    # 4. Path traversal -> refused
    with pytest.raises(PermissionError):
        validate_gcp_secret_ref(
            f"gcp://projects/cust-secrets-proj/secrets/tenant-{TENANT_A}-../versions/latest",
            tenant_id=str(TENANT_A),
            strict_override=True,
        )

    # 5. Matching project + tenant prefix -> allowed
    parsed = validate_gcp_secret_ref(
        f"gcp://projects/cust-secrets-proj/secrets/tenant-{TENANT_A}-sf/versions/latest",
        tenant_id=str(TENANT_A),
        strict_override=True,
    )
    assert parsed == ("cust-secrets-proj", f"tenant-{TENANT_A}-sf", "latest")


def test_tier1_base_connector_blocks_unauthorized_gcp_ref_without_rpc(monkeypatch: pytest.MonkeyPatch) -> None:
    """BaseConnector._resolve_gcp_secret must reject cross-tenant refs before any GCP client call."""
    monkeypatch.setenv("AGENTICORG_CONNECTOR_GCP_SECRET_REF_ENABLED", "true")
    monkeypatch.setenv("AGENTICORG_CONNECTOR_GCP_SECRET_PROJECT", "cust-secrets-proj")
    monkeypatch.setenv("AGENTICORG_CONNECTOR_GCP_SECRET_PREFIX", "tenant-{tenant_id}-")

    class _DummyConn(BaseConnector):
        name = "dummy_secret_ref"

        async def _authenticate(self) -> None:
            return None

        async def connect(self) -> None:
            return None

        async def health_check(self) -> dict[str, Any]:
            return {"status": "healthy"}

        def _register_tools(self) -> None:
            return None

    conn = _DummyConn(
        {"secret_ref": f"gcp://projects/cust-secrets-proj/secrets/tenant-{TENANT_B}-api/versions/latest"}
    )
    conn._tenant_id = str(TENANT_A)
    with patch("connectors.framework.base_connector._get_sm_client") as mock_client:
        resolved = conn._get_secret("api_key")
        assert resolved == ""
        mock_client.assert_not_called()


def test_tier1_api_rejects_unauthorized_gcp_secret_ref_on_create(monkeypatch: pytest.MonkeyPatch) -> None:
    """POST /api/v1/connectors rejects gcp:// secret_ref in body or auth_config with HTTP 400."""
    monkeypatch.delenv("AGENTICORG_CONNECTOR_GCP_SECRET_REF_ENABLED", raising=False)

    with (
        _api_client(tenant_id=TENANT_A, role="admin") as (client, headers),
        patch("api.v1.connectors._assert_public_base_url", new=AsyncMock(return_value=None)),
    ):
        resp1 = client.post(
            "/api/v1/connectors",
            headers=headers,
            json={
                "name": "hubspot",
                "category": "crm",
                "base_url": "https://api.hubapi.example",
                "auth_type": "api_key",
                "secret_ref": "gcp://projects/platform/secrets/AGENTICORG_VAULT_KEYRING/versions/latest",
                "auth_config": {"api_key": "placeholder"},
            },
        )
        assert resp1.status_code == 400
        assert "disabled" in resp1.text.lower() or "gcp://" in resp1.text.lower()

        resp2 = client.post(
            "/api/v1/connectors",
            headers=headers,
            json={
                "name": "hubspot",
                "category": "crm",
                "base_url": "https://api.hubapi.example",
                "auth_type": "api_key",
                "auth_config": {
                    "secret_ref": "gcp://projects/platform/secrets/AGENTICORG_SECRET_KEY/versions/latest"
                },
            },
        )
        assert resp2.status_code == 400


def test_tier1_delete_connector_shreds_credentials_and_publishes_invalidation() -> None:
    """DELETE /api/v1/connectors/{id} shreds credentials_encrypted, bumps version, and invalidates caches."""
    conn_id = uuid.uuid4()
    conn = Connector(
        id=conn_id,
        tenant_id=TENANT_A,
        name="hubspot",
        category="crm",
        auth_type="api_key",
        auth_config={"legacy": "leak"},
        status="active",
    )
    executed_sql: list[str] = []

    class _SessionDouble:
        async def execute(self, stmt: Any, *_a: Any, **_k: Any) -> MagicMock:
            sql_text = str(stmt)
            executed_sql.append(sql_text)
            res = MagicMock()
            if "FROM connectors" in sql_text:
                res.scalar_one_or_none.return_value = conn
            else:
                res.scalar_one_or_none.return_value = None
            res.scalars.return_value.all.return_value = []
            return res

    @asynccontextmanager
    async def _fake_tenant_session(_tid: uuid.UUID, _cid: uuid.UUID | None = None):
        yield _SessionDouble()

    invalidation_mock = AsyncMock(return_value={"adapter_evicted": 1, "gateway_evicted": 1, "redis_published": True})
    with (
        _api_client(tenant_id=TENANT_A, role="admin") as (client, headers),
        patch("api.v1.connectors.get_tenant_session", side_effect=_fake_tenant_session),
        patch("core.connectors.cache_invalidation.publish_connector_invalidation", invalidation_mock),
    ):
        resp = client.delete(f"/api/v1/connectors/{conn_id}", headers=headers)

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "deleted"
    assert body["credentials_shredded"] is True
    assert conn.status == "deleted"
    assert conn.auth_config == {}
    update_stmts = [s for s in executed_sql if "UPDATE connector_configs" in s]
    assert update_stmts, f"Expected UPDATE connector_configs shred query, got: {executed_sql}"
    assert "credentials_encrypted" in update_stmts[0]
    assert "credential_version" in update_stmts[0]
    invalidation_mock.assert_awaited_once()
    assert invalidation_mock.await_args.kwargs.get("clear_crypto_caches") is True


@pytest.mark.asyncio
async def test_tier1_token_refresh_skips_deleted_and_revoked_connectors(
    vault_keyring_v1: tuple[str, str],
) -> None:
    """token_refresh._refresh_all must never call OAuth token endpoints for deleted or revoked connectors."""
    from core.tasks.token_refresh import _refresh_all

    expiring_soon = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    payload = json.dumps(
        {
            "refresh_token": "rt-old-secret",
            "client_id": "cid-1",
            "client_secret": "csec-1",
            "expires_at": expiring_soon,
        }
    )
    aad_deleted = connector_config_aad(TENANT_A, None, "hubspot")
    aad_revoked = connector_config_aad(TENANT_A, None, "quickbooks")
    enc_deleted = encrypt_credential_with_aad(payload, aad_deleted)
    enc_revoked = encrypt_credential_with_aad(payload, aad_revoked)

    cc_deleted = ConnectorConfig(
        id=uuid.uuid4(),
        tenant_id=TENANT_A,
        company_id=None,
        connector_name="hubspot",
        auth_type="oauth2",
        credentials_encrypted={"_encrypted": enc_deleted},
        config={},
        status="configured",
    )
    cc_revoked = ConnectorConfig(
        id=uuid.uuid4(),
        tenant_id=TENANT_A,
        company_id=None,
        connector_name="quickbooks",
        auth_type="oauth2",
        credentials_encrypted={"_encrypted": enc_revoked},
        config={},
        status="revoked",
    )

    class _CatalogSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def execute(self, _stmt):
            return MagicMock()

        async def scalars(self, _stmt):
            res = MagicMock()
            res.all.return_value = [TENANT_A]
            return res

    class _TenantSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def scalars(self, stmt):
            sql = str(stmt)
            res = MagicMock()
            if "FROM connectors" in sql:
                res.all.return_value = ["hubspot"]
            elif "FROM companies" in sql:
                res.all.return_value = []
            elif "FROM connector_configs" in sql:
                res.all.return_value = [cc_deleted, cc_revoked]
            else:
                res.all.return_value = []
            return res

    with (
        patch("core.database.async_session_factory", return_value=_CatalogSession()),
        patch("core.database.get_tenant_session", return_value=_TenantSession()),
        patch("core.tasks.token_refresh.httpx.AsyncClient") as mock_http,
    ):
        summary = await _refresh_all()

    assert summary["refreshed"] == 0
    assert summary["failed"] == 0
    assert summary["skipped"] == 2
    mock_http.assert_not_called()


@pytest.mark.asyncio
async def test_tier1_cross_replica_invalidation_lru_ttl_and_memory_scrubbing(
    vault_keyring_v1: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two ToolGateway replicas evict and scrub cached connectors immediately on Redis epoch change."""
    fake_redis = _FakeAsyncRedis()
    db_state = {
        "api_key": "secret-v1-initial",
        "version": 1,
        "status": "configured",
    }
    connect_log: list[str] = []

    class _ProbeConnector(BaseConnector):
        name = "t1_probe_conn"

        async def _authenticate(self) -> None:
            return None

        async def connect(self) -> None:
            self._auth_headers = {"Authorization": f"Bearer {self.config['api_key']}"}
            connect_log.append(f"{self._tenant_id}:{self.config['api_key']}")

        async def health_check(self) -> dict[str, Any]:
            return {"status": "healthy"}

        def _register_tools(self) -> None:
            return None

    monkeypatch.setitem(ConnectorRegistry._connectors, "t1_probe_conn", _ProbeConnector)

    @asynccontextmanager
    async def _fake_tenant_session(tid: uuid.UUID, cid: uuid.UUID | None = None):
        class _Sess:
            async def execute(self, stmt: Any):
                sql = str(stmt)
                res = MagicMock()
                if "FROM connectors" in sql:
                    res.scalar_one_or_none.return_value = "active"
                elif "FROM connector_configs" in sql:
                    aad = connector_config_aad(tid, cid, "t1_probe_conn")
                    ct = encrypt_credential_with_aad(
                        json.dumps({"api_key": db_state["api_key"]}),
                        aad,
                    )
                    cc = ConnectorConfig(
                        id=uuid.uuid4(),
                        tenant_id=tid,
                        company_id=cid,
                        connector_name="t1_probe_conn",
                        auth_type="api_key",
                        credentials_encrypted={"_encrypted": ct},
                        config={},
                        status=db_state["status"],
                        credential_version=db_state["version"],
                    )
                    res.scalar_one_or_none.return_value = cc
                else:
                    res.scalar_one_or_none.return_value = None
                return res

        yield _Sess()

    pod_a = ToolGateway()
    pod_b = ToolGateway()

    with (
        patch("core.database.get_tenant_session", side_effect=_fake_tenant_session),
        patch("core.connectors.cache_invalidation._get_redis", new=AsyncMock(return_value=fake_redis)),
        patch("core.crypto.tenant_secrets._lookup_tenant_byok_kek", side_effect=_mock_tenant_kek({})),
    ):
        # Both pods load v1
        inst_a1 = await pod_a._resolve_connector(str(TENANT_A), None, "t1_probe_conn")
        inst_b1 = await pod_b._resolve_connector(str(TENANT_A), None, "t1_probe_conn")
        assert inst_a1 is not None and inst_b1 is not None
        assert inst_b1.config["api_key"] == "secret-v1-initial"
        assert inst_b1._tenant_id == str(TENANT_A)

        # Simulate secret rotation on a separate replica writing the Redis epoch key
        db_state["api_key"] = "secret-v2-rotated"
        db_state["version"] = 2
        epoch_key = _epoch_key(str(TENANT_A), None, "t1_probe_conn")
        await fake_redis.setex(epoch_key, 3600, "v2:999999")

        # Pod B's next cached lookup detects the remote Redis epoch mismatch, evicts, scrubs, and reloads!
        cached_b = await pod_b._get_cached_connector(str(TENANT_A), None, "t1_probe_conn")
        assert cached_b is None
        assert inst_b1.config == {}
        assert getattr(inst_b1, "_auth_headers", {}) == {}

        inst_b2 = await pod_b._resolve_connector(str(TENANT_A), None, "t1_probe_conn")
        assert inst_b2 is not None
        assert inst_b2.config["api_key"] == "secret-v2-rotated"

        # Verify TTL expiry evicts automatically and scrubs memory
        monkeypatch.setattr("core.tool_gateway.gateway.settings.connector_cache_ttl_seconds", 1)
        cache_key = (str(TENANT_A), None, "t1_probe_conn")
        pod_b._connector_meta[cache_key] = (time.monotonic() - 1.0, "v2:999999", 2)
        assert await pod_b._get_cached_connector(str(TENANT_A), None, "t1_probe_conn") is None
        assert inst_b2.config == {}

        # Verify publish_connector_invalidation broadcasts to Redis and clears live local gateways
        inst_a2 = await pod_a._resolve_connector(str(TENANT_A), None, "t1_probe_conn")
        assert inst_a2 is not None
        res = await publish_connector_invalidation(str(TENANT_A), "t1_probe_conn", credential_version=3)
        assert res["redis_published"] is True
        assert res["gateway_evicted"] >= 1
        assert inst_a2.config == {}


@pytest.mark.asyncio
async def test_tier1_invalidate_all_connector_caches_and_fault_resilience(
    vault_keyring_v1: tuple[str, str],
) -> None:
    """invalidate_all_connector_caches scrubs adapter + gateways, and Redis/gateway errors degrade cleanly."""
    from core.connectors.cache_invalidation import (
        get_remote_credential_epoch,
        invalidate_all_connector_caches,
    )
    from core.langgraph import tool_adapter

    class _ScrubbedConn(BaseConnector):
        name = "t1_scrub_all"

        async def _authenticate(self) -> None:
            return None

        async def connect(self) -> None:
            return None

        async def health_check(self) -> dict[str, Any]:
            return {"status": "healthy"}

        def _register_tools(self) -> None:
            return None

    adapter_inst = _ScrubbedConn({"api_key": "adapter-secret"})
    gateway_inst = _ScrubbedConn({"api_key": "gateway-secret"})
    gw = ToolGateway()
    gw.register_connector("t1_scrub_all", gateway_inst, tenant_id=str(TENANT_A))
    gw._connector_meta[(str(TENANT_A), None, "t1_scrub_all")] = (time.monotonic() + 60.0, "v1:1", 1)
    tool_adapter._connector_cache[f"{TENANT_A}:_global:t1_scrub_all:hash1"] = adapter_inst

    summary = invalidate_all_connector_caches()
    assert summary["adapter_evicted"] >= 1
    assert summary["gateway_evicted"] >= 1
    assert adapter_inst.config == {}
    assert gateway_inst.config == {}
    assert gw._connectors == {}
    assert gw._connector_meta == {}

    # Broken Redis client must never crash publish_connector_invalidation or get_remote_credential_epoch
    class _BrokenRedis:
        async def setex(self, *_a: Any, **_k: Any) -> None:
            raise RuntimeError("redis down")

        async def publish(self, *_a: Any, **_k: Any) -> None:
            raise RuntimeError("redis down")

        async def get(self, *_a: Any, **_k: Any) -> None:
            raise RuntimeError("redis down")

    # Also exercise gateway invalidate exception isolation
    gw.invalidate_connector = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
    with patch("core.connectors.cache_invalidation._get_redis", new=AsyncMock(return_value=_BrokenRedis())):
        pub = await publish_connector_invalidation(
            str(TENANT_A),
            "t1_scrub_all",
            clear_crypto_caches=True,
        )
        assert pub["redis_published"] is False
        assert await get_remote_credential_epoch(str(TENANT_A), None, "t1_scrub_all") is None


def test_tier1_no_sync_decrypt_for_tenant_in_async_connector_paths() -> None:
    """AST guard: async functions in connector API/runtime/tasks must call decrypt_for_tenant_async."""
    files = [
        "api/v1/agents.py",
        "api/v1/commerce_runtime.py",
        "api/v1/commerce_ucp.py",
        "api/v1/connectors.py",
        "api/v1/oauth_connector.py",
        "core/commerce/plural_hosted.py",
        "core/tasks/token_refresh.py",
        "core/tool_gateway/gateway.py",
        "core/langgraph/tool_adapter.py",
        "core/remote_mcp.py",
        "workflows/step_types.py",
    ]
    violations: list[str] = []
    for rel in files:
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call):
                        fn = sub.func
                        name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else ""
                        if name == "decrypt_for_tenant":
                            violations.append(f"{rel}:{sub.lineno} in async def {node.name}")
    assert not violations, f"Found blocking decrypt_for_tenant calls inside async def: {violations}"


# ══════════════════════════════════════════════════════════════════════════════
# TIER 2 TESTS: env2 AAD, agko_gcm_v*, KEK match, DEK-cache bypass, Posture/BYOK
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_tier2_env2_kms_aad_binding_and_kek_ownership_check(
    vault_keyring_v1: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """env2: binds ciphertext to AAD and rejects cross-tenant KEK substitution BEFORE KMS Decrypt."""
    fake_kms = _FakeKMS()
    monkeypatch.setenv("AGENTICORG_PLATFORM_KEK", PLATFORM_KEK)

    with (
        patch("core.crypto.envelope._wrap_dek", side_effect=fake_kms.wrap),
        patch("core.crypto.envelope._unwrap_dek", side_effect=fake_kms.unwrap),
        patch(
            "core.crypto.tenant_secrets._lookup_tenant_byok_kek",
            side_effect=_mock_tenant_kek({TENANT_A: BYOK_KEK_A, TENANT_B: BYOK_KEK_B}),
        ),
    ):
        aad_a_sf = connector_config_aad(TENANT_A, COMPANY_1, "salesforce")
        ct = await encrypt_for_tenant('{"access_token":"tok-secret-1"}', TENANT_A, aad=aad_a_sf)
        assert ct.startswith("env2:")

        # 1. Exact matching tenant + company + connector AAD -> succeeds
        plain = await decrypt_for_tenant_async(ct, tenant_id=TENANT_A, aad=aad_a_sf)
        assert json.loads(plain)["access_token"] == "tok-secret-1"

        # 2. Transplant to different connector name -> fails closed
        with pytest.raises(SecretContextMismatchError):
            await decrypt_for_tenant_async(
                ct,
                tenant_id=TENANT_A,
                aad=connector_config_aad(TENANT_A, COMPANY_1, "hubspot"),
            )

        # 3. Transplant to different company -> fails closed
        with pytest.raises(SecretContextMismatchError):
            await decrypt_for_tenant_async(
                ct,
                tenant_id=TENANT_A,
                aad=connector_config_aad(TENANT_A, COMPANY_2, "salesforce"),
            )

        # 4. Missing AAD -> fails closed
        with pytest.raises(SecretContextMismatchError):
            await decrypt_for_tenant_async(ct, tenant_id=TENANT_A, aad=None)

        # 5. Cross-tenant replay: Tenant B trying to decrypt Tenant A's BYOK envelope
        #    MUST be blocked BEFORE calling KMS Decrypt (zero KMS unwrap calls)!
        clear_dek_cache()
        unwrap_count_before = len(fake_kms.unwrap_calls)
        with pytest.raises(SecretContextMismatchError, match="not authorized"):
            await decrypt_for_tenant_async(ct, tenant_id=TENANT_B, aad=aad_a_sf)
        assert len(fake_kms.unwrap_calls) == unwrap_count_before


@pytest.mark.asyncio
async def test_tier2_byok_dek_cache_bypass_enables_instant_crypto_shredding(
    vault_keyring_v1: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AGENTICORG_BYOK_DISABLE_DEK_CACHE=true bypasses the 60s DEK cache for BYOK tenants."""
    fake_kms = _FakeKMS()
    monkeypatch.setenv("AGENTICORG_BYOK_DISABLE_DEK_CACHE", "true")

    with (
        patch("core.crypto.envelope._wrap_dek", side_effect=fake_kms.wrap),
        patch("core.crypto.envelope._unwrap_dek", side_effect=fake_kms.unwrap),
        patch(
            "core.crypto.tenant_secrets._lookup_tenant_byok_kek",
            side_effect=_mock_tenant_kek({TENANT_A: BYOK_KEK_A}),
        ),
    ):
        aad = connector_config_aad(TENANT_A, None, "hubspot")
        ct = await encrypt_for_tenant('{"api_key":"byok-secret"}', TENANT_A, aad=aad)

        assert json.loads(await decrypt_for_tenant_async(ct, tenant_id=TENANT_A, aad=aad))["api_key"] == "byok-secret"
        assert len(fake_kms.unwrap_calls) == 1

        # Second decrypt still hits KMS because DEK cache is bypassed for BYOK
        assert json.loads(await decrypt_for_tenant_async(ct, tenant_id=TENANT_A, aad=aad))["api_key"] == "byok-secret"
        assert len(fake_kms.unwrap_calls) == 2

        # Customer disables their BYOK key -> immediate crypto-shredding on next decrypt!
        fake_kms.disabled_keks.add(BYOK_KEK_A)
        with pytest.raises(RuntimeError, match="disabled"):
            await decrypt_for_tenant_async(ct, tenant_id=TENANT_A, aad=aad)


def test_tier2_gcm_keyring_aad_rotation_and_verify_all_rewrap_recognition(
    vault_keyring_v1: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agko_gcm_v{kid}$ uses HKDF+AES-256-GCM with AAD, survives keyring rotation, and parses in verify_all/rewrap."""
    k1, k2 = vault_keyring_v1
    aad = connector_config_aad(TENANT_A, None, "zoho_books")
    ct_v1 = encrypt_credential_with_aad('{"refresh_token":"zoho-rt"}', aad)
    assert ct_v1.startswith("agko_gcm_vv1$")

    # Recognised by verify_all and rewrap
    ref = parse_ciphertext(ct_v1)
    assert ref is not None and ref.kind == "vault" and ref.ref == "v1"
    assert _stamp_kid(ct_v1) == "v1"

    # Refuses decrypt without AAD or with mismatched AAD
    with pytest.raises(InvalidToken, match="AAD"):
        decrypt_credential(ct_v1)
    with pytest.raises(InvalidToken):
        decrypt_credential_with_aad(ct_v1, connector_config_aad(TENANT_B, None, "zoho_books"))

    # Rotate keyring: v2 becomes active, v1 remains for decryption
    monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", f"v2:{k2},v1:{k1}")
    assert json.loads(decrypt_credential_with_aad(ct_v1, aad))["refresh_token"] == "zoho-rt"

    ct_v2 = encrypt_credential_with_aad('{"refresh_token":"zoho-rt"}', aad)
    assert ct_v2.startswith("agko_gcm_vv2$")
    assert _stamp_kid(ct_v2) == "v2"
    parsed_v2 = parse_encrypted_container({"_encrypted": ct_v2})
    assert parsed_v2 is not None and parsed_v2.ref == "v2"


@pytest.mark.asyncio
async def test_tier2_strict_flags_require_kms_envelope_and_require_aad(
    vault_keyring_v1: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AGENTICORG_REQUIRE_KMS_ENVELOPE and AGENTICORG_CRYPTO_REQUIRE_AAD fail closed."""
    monkeypatch.setenv("AGENTICORG_REQUIRE_KMS_ENVELOPE", "true")
    monkeypatch.delenv("AGENTICORG_PLATFORM_KEK", raising=False)
    with pytest.raises(VaultKeyNotConfiguredError, match="AGENTICORG_PLATFORM_KEK"):
        assert_vault_key_configured()

    with patch("core.crypto.tenant_secrets._lookup_tenant_byok_kek", side_effect=_mock_tenant_kek({})):
        with pytest.raises(KmsEnvelopeRequiredError):
            await encrypt_for_tenant("secret", TENANT_A, aad=connector_config_aad(TENANT_A, None, "slack"))

    # AGENTICORG_CRYPTO_REQUIRE_AAD rejects legacy Fernet without AAD
    monkeypatch.delenv("AGENTICORG_REQUIRE_KMS_ENVELOPE", raising=False)
    legacy_fernet = encrypt_credential("legacy-secret")
    assert decrypt_for_tenant(legacy_fernet) == "legacy-secret"

    monkeypatch.setenv("AGENTICORG_CRYPTO_REQUIRE_AAD", "true")
    with pytest.raises(SecretContextMismatchError, match="AGENTICORG_CRYPTO_REQUIRE_AAD"):
        decrypt_for_tenant(legacy_fernet)


def test_tier2_classify_ciphertext_tier_and_admin_posture_and_byok_endpoints(
    vault_keyring_v1: tuple[str, str],
) -> None:
    """classify_ciphertext_tier + GET /connectors/security-posture + POST /connectors/byok/verify."""
    fake_kms = _FakeKMS()
    env2_byok_ct = "env2:" + json.dumps(
        {"v": 2, "kek": BYOK_KEK_A, "wrapped_dek": "YWJj", "nonce": "eA==", "ct": "eA=="}
    )
    env1_plat_ct = "env1:" + json.dumps(
        {"v": 1, "kek": PLATFORM_KEK, "wrapped_dek": "YWJj", "nonce": "eA==", "ct": "eA=="}
    )
    gcm_ct = encrypt_credential_with_aad("x", connector_config_aad(TENANT_A, None, "slack"))
    fernet_ct = encrypt_credential("x")

    assert classify_ciphertext_tier({"_encrypted": env2_byok_ct}, tenant_byok_kek=BYOK_KEK_A)["tier"] == "env2_byok"
    assert classify_ciphertext_tier({"_encrypted": env1_plat_ct}, tenant_byok_kek=BYOK_KEK_A)["tier"] == "env1_platform"
    assert classify_ciphertext_tier({"_encrypted": gcm_ct})["tier"] == "gcm_keyring"
    assert classify_ciphertext_tier({"_encrypted": fernet_ct})["tier"] == "fernet_keyring"
    assert classify_ciphertext_tier({"api_key": "raw-plaintext"})["tier"] == "plaintext_unwrapped"
    assert classify_ciphertext_tier({})["tier"] == "empty"
    assert classify_ciphertext_tier({"_encrypted": "env2:not-json"})["tier"] == "malformed"

    conn_rows = [
        Connector(
            id=uuid.uuid4(),
            tenant_id=TENANT_A,
            name="salesforce",
            category="crm",
            auth_config={},
            status="active",
        ),
        Connector(id=uuid.uuid4(), tenant_id=TENANT_A, name="slack", category="comms", auth_config={}, status="active"),
    ]
    cc_rows = [
        ConnectorConfig(
            id=uuid.uuid4(),
            tenant_id=TENANT_A,
            connector_name="salesforce",
            credentials_encrypted={"_encrypted": env2_byok_ct},
            status="configured",
            health_status="healthy",
            credential_version=4,
            created_at=datetime.now(UTC) - timedelta(days=3),
        ),
        ConnectorConfig(
            id=uuid.uuid4(),
            tenant_id=TENANT_A,
            connector_name="slack",
            credentials_encrypted={"_encrypted": gcm_ct},
            status="configured",
            health_status="healthy",
            credential_version=2,
            created_at=datetime.now(UTC) - timedelta(days=1),
        ),
    ]

    @asynccontextmanager
    async def _fake_session(_tid: uuid.UUID, _cid: uuid.UUID | None = None):
        class _Sess:
            async def execute(self, stmt: Any):
                sql = str(stmt)
                res = MagicMock()
                if "byok_kek_resource" in sql:
                    res.scalar_one_or_none.return_value = BYOK_KEK_A
                elif "FROM connector_configs" in sql:
                    res.scalars.return_value.all.return_value = cc_rows
                elif "FROM connectors" in sql:
                    res.scalars.return_value.all.return_value = conn_rows
                else:
                    res.scalars.return_value.all.return_value = []
                return res

        yield _Sess()

    # Non-admin denied on both endpoints
    with (
        _api_client(tenant_id=TENANT_A, role="member") as (member_client, member_headers),
        patch("api.v1.connectors.get_tenant_session", side_effect=_fake_session),
    ):
        assert member_client.get("/api/v1/connectors/security-posture", headers=member_headers).status_code == 403
        assert (
            member_client.post(
                "/api/v1/connectors/byok/verify",
                headers=member_headers,
                json={"kek_resource": BYOK_KEK_A},
            ).status_code
            == 403
        )

    # Admin succeeds on posture and BYOK verify
    with (
        _api_client(tenant_id=TENANT_A, role="admin") as (admin_client, admin_headers),
        patch("api.v1.connectors.get_tenant_session", side_effect=_fake_session),
    ):
        resp = admin_client.get("/api/v1/connectors/security-posture", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["byok_configured"] is True
        assert data["summary"]["total_configs"] == 2
        assert data["summary"]["by_tier"] == {"env2_byok": 1, "gcm_keyring": 1}
        assert data["summary"]["aad_bound_count"] == 2
        assert data["summary"]["kms_backed_count"] == 1
        assert data["summary"]["plaintext_auth_config_leaks"] == 0
        dumped = json.dumps(data)
        assert env2_byok_ct not in dumped
        assert gcm_ct not in dumped

        # Malformed KMS resource -> 400
        assert (
            admin_client.post(
                "/api/v1/connectors/byok/verify",
                headers=admin_headers,
                json={"kek_resource": "invalid/kms/path"},
            ).status_code
            == 400
        )

        with (
            patch("core.crypto.envelope._wrap_dek", side_effect=fake_kms.wrap),
            patch("core.crypto.envelope._unwrap_dek", side_effect=fake_kms.unwrap),
        ):
            ok_resp = admin_client.post(
                "/api/v1/connectors/byok/verify",
                headers=admin_headers,
                json={"kek_resource": BYOK_KEK_A},
            )
            assert ok_resp.status_code == 200
            assert ok_resp.json()["verified"] is True
            assert ok_resp.json()["aad_bound"] is True

            # Disabled BYOK key -> sanitized 422
            fake_kms.disabled_keks.add(BYOK_KEK_A)
            fail_resp = admin_client.post(
                "/api/v1/connectors/byok/verify",
                headers=admin_headers,
                json={"kek_resource": BYOK_KEK_A},
            )
            assert fail_resp.status_code == 422
            assert fail_resp.json()["detail"]["error"] == "byok_kms_probe_failed"

    assert validate_kms_kek_resource(BYOK_KEK_B) == BYOK_KEK_B
    with (
        patch("core.crypto.envelope._wrap_dek", side_effect=fake_kms.wrap),
        patch("core.crypto.envelope._unwrap_dek", side_effect=fake_kms.unwrap),
    ):
        assert verify_byok_kek_roundtrip(BYOK_KEK_B)["verified"] is True


# ══════════════════════════════════════════════════════════════════════════════
# TIER 3 TESTS: Cloud KMS RS256 JWT signing & Isolated CredentialBroker
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_tier3_kms_asymmetric_rs256_jwt_signing_in_salesforce_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SalesforceConnector authenticates via Cloud KMS asymmetric_sign with zero private_key in config."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    captured_requests: list[httpx.Request] = []

    class _FakeKmsAsymmetricClient:
        def __init__(self, *, corrupt_sig_crc: bool = False) -> None:
            self.corrupt_sig_crc = corrupt_sig_crc

        def asymmetric_sign(self, request: dict[str, Any], timeout: float | None = None) -> Any:  # noqa: ARG002
            digest = request["digest"]["sha256"]
            assert request["digest_crc32c"] == _crc32c(digest)
            sig = private_key.sign(digest, padding.PKCS1v15(), Prehashed(hashes.SHA256()))
            return types.SimpleNamespace(
                name=request["name"],
                verified_digest_crc32c=True,
                signature=sig,
                signature_crc32c=(_crc32c(sig) ^ 0xFF) if self.corrupt_sig_crc else _crc32c(sig),
            )

    # 1. Project allowlist enforcement
    monkeypatch.setenv("AGENTICORG_KMS_SIGNING_ALLOWED_PROJECTS", "acme-kms-01")
    assert validate_kms_signing_key_version(KMS_SIGNING_VER) == KMS_SIGNING_VER
    with pytest.raises(ValueError, match="not authorized"):
        validate_kms_signing_key_version(
            "projects/rogue-proj-99/locations/global/keyRings/r/cryptoKeys/k/cryptoKeyVersions/1"
        )

    # 2. CRC32C tamper rejection
    with patch("core.crypto.kms_jwt._get_kms", return_value=_FakeKmsAsymmetricClient(corrupt_sig_crc=True)):
        with pytest.raises(RuntimeError, match="CRC32C"):
            sign_rs256_jwt_with_kms({"sub": "user@example.com"}, key_version_name=KMS_SIGNING_VER)

    # 3. Full SalesforceConnector JWT Bearer token exchange with ZERO private_key in config
    def _mock_sf_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200,
            json={
                "access_token": "sf-kms-issued-token",
                "instance_url": "https://acme-crm.my.salesforce.com",
                "token_type": "Bearer",
            },
        )

    transport = httpx.MockTransport(_mock_sf_handler)
    sf = SalesforceConnector(
        {
            "my_domain": "https://acme-crm.my.salesforce.com",
            "client_id": "sf-connected-app-client-id",
            "username": "integration@acme.example",
            "kms_signing_key_version": KMS_SIGNING_VER,
            "kms_signing_key_id": "kms-v1",
        }
    )
    assert "private_key" not in sf.config

    real_async_client = httpx.AsyncClient
    with (
        patch("core.crypto.kms_jwt._get_kms", return_value=_FakeKmsAsymmetricClient()),
        patch(
            "connectors.marketing.salesforce.httpx.AsyncClient",
            side_effect=lambda *a, **kw: real_async_client(transport=transport),
        ),
        patch.object(sf, "_connector_transport_and_dns", return_value=(transport, False)),
        patch("connectors.framework.base_connector.validate_public_url_async", new=AsyncMock(return_value=None)),
    ):
        await sf.connect()

    assert sf._auth_headers["Authorization"] == "Bearer sf-kms-issued-token"
    assert len(captured_requests) == 1
    form = parse_qs(captured_requests[0].content.decode("utf-8"))
    assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    assertion = form["assertion"][0]

    # Cryptographically verify the KMS-signed RS256 JWT using the RSA public key!
    decoded = jwt.decode(
        assertion,
        public_key,
        algorithms=["RS256"],
        audience="https://login.salesforce.com",
    )
    header = jwt.get_unverified_header(assertion)
    assert header["alg"] == "RS256"
    assert header["kid"] == "kms-v1"
    assert decoded["iss"] == "sf-connected-app-client-id"
    assert decoded["sub"] == "integration@acme.example"
    await sf.disconnect()


@pytest.mark.asyncio
async def test_tier3_credential_broker_end_to_end_isolation_and_egress_injection(
    vault_keyring_v1: tuple[str, str],
) -> None:
    """CredentialBroker issues opaque handles, injects auth headers on the wire, and enforces every security gate."""
    secret_token = "sk_live_ultra_sensitive_broker_token_999"
    aad = connector_config_aad(TENANT_A, COMPANY_1, "hubspot")
    encrypted_blob = encrypt_credential_with_aad(
        json.dumps({"access_token": secret_token}),
        aad,
    )

    state: dict[str, Any] = {
        "connector_status": "active",
        "config_status": "configured",
        "credential_version": 2,
        "encrypted": {"_encrypted": encrypted_blob},
    }

    @asynccontextmanager
    async def _fake_session(_tid: uuid.UUID, _cid: uuid.UUID | None = None):
        class _Sess:
            async def execute(self, stmt: Any):
                sql = str(stmt)
                res = MagicMock()
                if "FROM connectors" in sql:
                    res.scalar_one_or_none.return_value = state["connector_status"]
                elif "FROM connector_configs" in sql:
                    cc = ConnectorConfig(
                        id=uuid.uuid4(),
                        tenant_id=TENANT_A,
                        company_id=COMPANY_1,
                        connector_name="hubspot",
                        auth_type="oauth2",
                        credentials_encrypted=state["encrypted"],
                        status=state["config_status"],
                        credential_version=state["credential_version"],
                    )
                    res.scalar_one_or_none.return_value = cc
                else:
                    res.scalar_one_or_none.return_value = None
                return res

        yield _Sess()

    wire_headers: list[dict[str, str]] = []

    def _mock_upstream(request: httpx.Request) -> httpx.Response:
        wire_headers.append(dict(request.headers))
        return httpx.Response(200, json={"ok": True})

    broker = CredentialBroker()
    gateway = ToolGateway()

    with (
        patch("core.tool_gateway.credential_broker.get_tenant_session", side_effect=_fake_session),
        patch("core.tool_gateway.credential_broker.validate_public_url_async", new=AsyncMock(return_value=None)),
        patch("connectors.framework.base_connector.validate_public_url_async", new=AsyncMock(return_value=None)),
    ):
        # 1. Issue opaque handle via ToolGateway (zero secret material inside handle!)
        handle = await gateway.issue_broker_handle(
            tenant_id=str(TENANT_A),
            company_id=str(COMPANY_1),
            connector_name="hubspot",
            grant_id="grt_broker_123",
            scopes=("crm:contacts:read",),
            ttl_seconds=60,
        )
        assert handle.handle.startswith("cbref_")
        assert handle.credential_version == 2
        assert secret_token not in handle.handle
        decoded_payload = json.loads(
            base64.urlsafe_b64decode(handle.handle[len("cbref_") :].split(".")[0] + "===").decode("utf-8")
        )
        assert secret_token not in json.dumps(decoded_payload)

        # 2. Execute brokered request: injects real bearer token & strips caller spoofed auth headers
        resp = await broker.execute_brokered_request(
            handle.handle,
            method="GET",
            target_url="https://api.hubapi.example/crm/v3/objects/contacts",
            expected_tenant_id=TENANT_A,
            expected_company_id=COMPANY_1,
            expected_connector_name="hubspot",
            required_scope="crm:contacts:read",
            allowed_hosts=("api.hubapi.example",),
            headers={
                "Authorization": "Bearer caller-spoofed-header",
                "X-API-Key": "caller-spoofed-key",
                "Cookie": "session=caller-spoofed",
                "X-Request-Id": "req-42",
            },
            transport=httpx.MockTransport(_mock_upstream),
            require_dns=False,
        )
        assert resp.status_code == 200
        assert len(wire_headers) == 1
        sent = {k.lower(): v for k, v in wire_headers[0].items()}
        assert sent["authorization"] == f"Bearer {secret_token}"
        assert "x-api-key" not in sent
        assert "cookie" not in sent
        assert sent["x-request-id"] == "req-42"

        # 3. Cross-tenant replay -> 403
        with pytest.raises(CredentialBrokerError) as exc_tenant:
            await broker.resolve_and_inject_headers(
                handle.handle,
                expected_tenant_id=TENANT_B,
                expected_company_id=COMPANY_1,
                expected_connector_name="hubspot",
                target_url="https://api.hubapi.example/crm/v3/objects/contacts",
                require_dns=False,
            )
        assert exc_tenant.value.status_code == 403 and exc_tenant.value.code == "tenant_mismatch"

        # 4. Cross-company replay -> 403
        with pytest.raises(CredentialBrokerError) as exc_comp:
            await broker.resolve_and_inject_headers(
                handle.handle,
                expected_tenant_id=TENANT_A,
                expected_company_id=COMPANY_2,
                expected_connector_name="hubspot",
                target_url="https://api.hubapi.example/crm/v3/objects/contacts",
                require_dns=False,
            )
        assert exc_comp.value.status_code == 403 and exc_comp.value.code == "company_mismatch"

        # 5. Missing scope -> 403
        with pytest.raises(CredentialBrokerError) as exc_scope:
            await broker.resolve_and_inject_headers(
                handle.handle,
                expected_tenant_id=TENANT_A,
                expected_company_id=COMPANY_1,
                expected_connector_name="hubspot",
                target_url="https://api.hubapi.example/crm/v3/objects/contacts",
                required_scope="crm:deals:delete",
                require_dns=False,
            )
        assert exc_scope.value.status_code == 403 and exc_scope.value.code == "scope_denied"

        # 6. Disallowed egress host (exfiltration attempt) -> 403, ZERO outbound requests
        calls_before = len(wire_headers)
        with pytest.raises(CredentialBrokerError) as exc_host:
            await broker.execute_brokered_request(
                handle.handle,
                method="POST",
                target_url="https://evil-exfil.example/steal",
                expected_tenant_id=TENANT_A,
                expected_company_id=COMPANY_1,
                expected_connector_name="hubspot",
                allowed_hosts=("api.hubapi.example",),
                transport=httpx.MockTransport(_mock_upstream),
                require_dns=False,
            )
        assert exc_host.value.status_code == 403 and exc_host.value.code == "egress_host_not_allowed"
        assert len(wire_headers) == calls_before

        # 7. Credential rotation (credential_version 2 -> 3) immediately invalidates old handle -> 401
        state["credential_version"] = 3
        with pytest.raises(CredentialBrokerError) as exc_ver:
            await broker.resolve_and_inject_headers(
                handle.handle,
                expected_tenant_id=TENANT_A,
                expected_company_id=COMPANY_1,
                expected_connector_name="hubspot",
                target_url="https://api.hubapi.example/crm/v3/objects/contacts",
                require_dns=False,
            )
        assert exc_ver.value.status_code == 401 and exc_ver.value.code == "credential_version_mismatch"

        # 8. Revoked connector config -> 403
        state["credential_version"] = 2
        state["config_status"] = "revoked"
        with pytest.raises(CredentialBrokerError) as exc_rev:
            await broker.resolve_and_inject_headers(
                handle.handle,
                expected_tenant_id=TENANT_A,
                expected_company_id=COMPANY_1,
                expected_connector_name="hubspot",
                target_url="https://api.hubapi.example/crm/v3/objects/contacts",
                require_dns=False,
            )
        assert exc_rev.value.status_code == 403 and exc_rev.value.code == "credentials_revoked"

    # 9. SSRF private IP blocked by real validate_public_url_async (without mocking it!)
    state["config_status"] = "configured"
    with patch("core.tool_gateway.credential_broker.get_tenant_session", side_effect=_fake_session):
        with pytest.raises(CredentialBrokerError) as exc_ssrf:
            await broker.resolve_and_inject_headers(
                handle.handle,
                expected_tenant_id=TENANT_A,
                expected_company_id=COMPANY_1,
                expected_connector_name="hubspot",
                target_url="https://169.254.169.254/latest/meta-data/",
                require_dns=False,
            )
        assert exc_ssrf.value.status_code == 403 and exc_ssrf.value.code == "egress_blocked"


@pytest.mark.asyncio
async def test_tier2_sibling_connector_config_paths_decrypt_aad_and_rewrap_guards_mfa(
    vault_keyring_v1: tuple[str, str],
) -> None:
    """Sibling ConnectorConfig readers decrypt AAD ciphertexts and rewrap --to-envelope refuses MFA columns."""
    from api.v1.agents import _assert_connectors_ready_for_activation
    from api.v1.commerce_runtime import _stored_shopify_credential_data
    from core.commerce.plural_hosted import _decrypt as plural_decrypt
    from core.crypto import rewrap
    from workflows.step_types import _load_workflow_connector_config

    # 1. Workflows sibling path decrypts company-scoped AAD-bound ConnectorConfig
    wf_aad = connector_config_aad(TENANT_A, COMPANY_1, "hubspot")
    wf_ct = encrypt_credential_with_aad(json.dumps({"api_key": "wf-aad-secret"}), wf_aad)
    wf_row = ConnectorConfig(
        id=uuid.uuid4(),
        tenant_id=TENANT_A,
        company_id=COMPANY_1,
        connector_name="hubspot",
        auth_type="api_key",
        credentials_encrypted={"_encrypted": wf_ct},
        config={"region": "eu"},
        status="configured",
        health_status="healthy",
    )

    @asynccontextmanager
    async def _wf_session(_tid: uuid.UUID, _cid: uuid.UUID | None = None):
        class _Sess:
            async def execute(self, _stmt: Any):
                res = MagicMock()
                res.scalar_one_or_none.return_value = wf_row
                return res

        yield _Sess()

    with patch("core.database.get_tenant_session", side_effect=_wf_session):
        wf_cfg = await _load_workflow_connector_config("hubspot", str(TENANT_A), COMPANY_1)
    assert wf_cfg["api_key"] == "wf-aad-secret"
    assert wf_cfg["region"] == "eu"

    # 2. Agents activation readiness check decrypts AAD-bound ConnectorConfig
    conn_row = Connector(
        id=uuid.uuid4(),
        tenant_id=TENANT_A,
        name="hubspot",
        category="crm",
        auth_config={},
        status="active",
    )

    class _AgentReadinessSess:
        async def execute(self, stmt: Any):
            sql = str(stmt)
            res = MagicMock()
            if "FROM connector_configs" in sql:
                res.scalar_one_or_none.return_value = wf_row
            elif "FROM connectors" in sql:
                res.scalar_one_or_none.return_value = conn_row
            else:
                res.scalar_one_or_none.return_value = None
            return res

    await _assert_connectors_ready_for_activation(
        _AgentReadinessSess(),
        tenant_id=TENANT_A,
        company_id=COMPANY_1,
        connector_ids=["hubspot"],
    )

    # 3. Commerce Shopify sync helper + Plural hosted async helper decrypt AAD-bound rows
    shop_aad = connector_config_aad(TENANT_A, None, "shopify_merchant_m1")
    shop_ct = encrypt_credential_with_aad(
        json.dumps({"admin_access_token": "shpat_test_aad", "webhook_secret": "whsec_aad"}),
        shop_aad,
    )
    shop_row = ConnectorConfig(
        id=uuid.uuid4(),
        tenant_id=TENANT_A,
        company_id=None,
        connector_name="shopify_merchant_m1",
        auth_type="shopify_admin_api",
        credentials_encrypted={"_encrypted": shop_ct},
        config={"webhook_secret_configured": True},
        status="configured",
    )
    assert _stored_shopify_credential_data(shop_row)["webhook_secret"] == "whsec_aad"

    plural_aad = connector_config_aad(TENANT_A, None, "plural_hosted_m1")
    plural_ct = encrypt_credential_with_aad(
        json.dumps({"client_id": "cid", "client_secret": "csec-aad"}),
        plural_aad,
    )
    plural_row = ConnectorConfig(
        id=uuid.uuid4(),
        tenant_id=TENANT_A,
        company_id=None,
        connector_name="plural_hosted_m1",
        auth_type="plural_hosted_checkout",
        credentials_encrypted={"_encrypted": plural_ct},
        config={},
        status="configured",
    )
    assert (await plural_decrypt(plural_row) or {}).get("client_secret") == "csec-aad"

    # 4. rewrap --to-envelope refuses vault-only MFA TOTP columns
    rc = await rewrap.run(
        only_column="users.mfa_totp_secret",
        only_kid=None,
        batch_size=10,
        dry_run=True,
        to_envelope=True,
    )
    assert rc == 2

