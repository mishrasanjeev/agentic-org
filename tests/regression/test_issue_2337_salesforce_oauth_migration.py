# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for Issue #2337: Salesforce OAuth 2.0 password-grant retirement.

Replays the retired Username-Password flow (disabled globally by Salesforce on
February 20, 2027) and verifies the supported replacements:
- OAuth 2.0 Client Credentials flow against a validated org My Domain URL
- OAuth 2.0 JWT Bearer flow (RFC 7523 Section 2.1 & Section 3, RS256)
- OAuth 2.0 Refresh Token flow (including background token refresh & API canonical URLs)
- 401 token-expiry retry forcing re-authentication instead of reusing static access_token
- Secret isolation & endpoint retarget/rotation hygiene
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from connectors.marketing import salesforce as sf_module
from connectors.marketing.salesforce import (
    SALESFORCE_JWT_EXPIRY_SECONDS,
    SALESFORCE_JWT_GRANT_TYPE,
    SALESFORCE_LOGIN_URLS,
    SalesforceConnector,
    normalize_salesforce_my_domain,
    salesforce_token_url_for_config,
)


def _generate_rsa_keypair(
    *, passphrase: bytes | None = None
) -> tuple[str, rsa.RSAPublicKey]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    encryption = (
        serialization.BestAvailableEncryption(passphrase)
        if passphrase
        else serialization.NoEncryption()
    )
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=encryption,
    ).decode("ascii")
    return private_pem, private_key.public_key()


class _FakeResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            req = httpx.Request("POST", "https://acme.my.salesforce.com/services/oauth2/token")
            raise httpx.HTTPStatusError(
                "oauth error",
                request=req,
                response=httpx.Response(self.status_code, request=req),
            )

    def json(self) -> dict[str, Any]:
        return self._payload


class _RecordingAsyncClient:
    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.payload = payload or {
            "instance_url": "https://acme.my.salesforce.com",
            "access_token": "sf-fresh-token",
        }
        self.posts: list[tuple[str, dict[str, str]]] = []

    async def __aenter__(self) -> _RecordingAsyncClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def post(self, url: str, data: dict[str, str] | None = None, **_kwargs: Any) -> _FakeResponse:
        self.posts.append((url, dict(data or {})))
        return _FakeResponse(self.payload)


def _patch_httpx_client(monkeypatch: pytest.MonkeyPatch, client: _RecordingAsyncClient) -> None:
    def _factory(*_args: Any, **_kwargs: Any) -> _RecordingAsyncClient:
        return client

    monkeypatch.setattr(sf_module.httpx, "AsyncClient", _factory)


# ---------------------------------------------------------------------------
# 1. Retired Username-Password flow fails closed with 0 outbound HTTP calls
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        {
            "client_id": "cid-legacy",
            "client_secret": "csec-legacy",
            "username": "integration@acme.example",
            "password": "legacy-password-plus-token",
        },
        {
            "client_id": "cid-legacy",
            "client_secret": "csec-legacy",
            "username": "integration@acme.example",
            "password": "legacy-password-plus-token",
            "instance_url": "https://acme.my.salesforce.com",
        },
        {
            "client_id": "cid-legacy",
            "client_secret": "csec-legacy",
            "my_domain": "https://acme.my.salesforce.com",
            "grant_type": "password",
        },
        {
            "client_id": "cid-legacy",
            "client_secret": "csec-legacy",
            "my_domain": "https://acme.my.salesforce.com",
            "auth_flow": "password",
        },
    ],
)
async def test_retired_password_grant_fails_closed_without_network_call(
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
) -> None:
    client = _RecordingAsyncClient()
    _patch_httpx_client(monkeypatch, client)

    connector = SalesforceConnector(config)
    with pytest.raises(ValueError, match="February 20, 2027"):
        await connector._authenticate()

    assert client.posts == []
    assert connector._auth_headers == {}


# ---------------------------------------------------------------------------
# 2. Client Credentials flow requires and validates org My Domain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("domain_key", "domain_value", "expected_url"),
    [
        ("my_domain", "https://acme.my.salesforce.com", "https://acme.my.salesforce.com/services/oauth2/token"),
        ("my_domain", "acme.my.salesforce.com", "https://acme.my.salesforce.com/services/oauth2/token"),
        (
            "my_domain",
            "https://acme--uat.sandbox.my.salesforce.com/",
            "https://acme--uat.sandbox.my.salesforce.com/services/oauth2/token",
        ),
        (
            "my_domain",
            "acme-dev-ed.develop.my.salesforce.com",
            "https://acme-dev-ed.develop.my.salesforce.com/services/oauth2/token",
        ),
        (
            "instance_url",
            "https://acme.my.salesforce.com",
            "https://acme.my.salesforce.com/services/oauth2/token",
        ),
    ],
)
async def test_client_credentials_posts_to_my_domain_token_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    domain_key: str,
    domain_value: str,
    expected_url: str,
) -> None:
    client = _RecordingAsyncClient(
        {"instance_url": "https://acme.my.salesforce.com", "access_token": "sf-cc-token"}
    )
    _patch_httpx_client(monkeypatch, client)

    connector = SalesforceConnector(
        {
            "client_id": "cid-123",
            "client_secret": "csec-456",
            domain_key: domain_value,
        }
    )
    await connector._authenticate()

    assert len(client.posts) == 1
    url, form = client.posts[0]
    assert url == expected_url
    assert form == {
        "grant_type": "client_credentials",
        "client_id": "cid-123",
        "client_secret": "csec-456",
    }
    assert connector._auth_headers == {"Authorization": "Bearer sf-cc-token"}
    assert connector.base_url == "https://acme.my.salesforce.com/services/data/v60.0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "error_pattern"),
    [
        (
            {"client_id": "cid", "client_secret": "csec"},
            "My Domain",
        ),
        (
            {"client_id": "cid", "client_secret": "csec", "my_domain": "https://login.salesforce.com"},
            "login.salesforce.com and test.salesforce.com are not supported",
        ),
        (
            {"client_id": "cid", "client_secret": "csec", "my_domain": "test.salesforce.com"},
            "login.salesforce.com and test.salesforce.com are not supported",
        ),
        (
            {"client_id": "cid", "client_secret": "csec", "my_domain": "https://attacker.example"},
            "allowed provider host",
        ),
        (
            {"client_id": "cid", "client_secret": "csec", "my_domain": "https://acme.my.salesforce.com.evil.example"},
            "allowed provider host",
        ),
        (
            {"client_id": "cid", "client_secret": "csec", "my_domain": "http://acme.my.salesforce.com"},
            "HTTPS origin",
        ),
        (
            {"client_id": "cid", "client_secret": "csec", "my_domain": "https://acme.my.salesforce.com/evil"},
            "path, query, or fragment",
        ),
    ],
)
async def test_client_credentials_rejects_missing_shared_or_untrusted_my_domain(
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
    error_pattern: str,
) -> None:
    client = _RecordingAsyncClient()
    _patch_httpx_client(monkeypatch, client)

    connector = SalesforceConnector(config)
    with pytest.raises(ValueError, match=error_pattern):
        await connector._authenticate()

    assert client.posts == []


# ---------------------------------------------------------------------------
# 3. OAuth 2.0 JWT Bearer Flow (RFC 7523 Sections 2.1 & 3, RS256)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_jwt_bearer_flow_production_mints_verified_rs256_assertion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_pem, public_key = _generate_rsa_keypair()
    client = _RecordingAsyncClient(
        {"instance_url": "https://acme.my.salesforce.com", "access_token": "sf-jwt-token"}
    )
    _patch_httpx_client(monkeypatch, client)

    before = int(time.time())
    connector = SalesforceConnector(
        {
            "client_id": "3MVG9_consumer_key",
            "username": "bot@acme.example",
            "private_key": private_pem,
        }
    )
    assert connector._has_credentials() is True
    await connector._authenticate()
    after = int(time.time())

    assert len(client.posts) == 1
    url, form = client.posts[0]
    assert url == SALESFORCE_LOGIN_URLS["production"]
    assert set(form.keys()) == {"grant_type", "assertion"}
    assert form["grant_type"] == SALESFORCE_JWT_GRANT_TYPE

    header = jwt.get_unverified_header(form["assertion"])
    assert header["alg"] == "RS256"

    decoded = jwt.decode(
        form["assertion"],
        public_key,
        algorithms=["RS256"],
        audience="https://login.salesforce.com",
        issuer="3MVG9_consumer_key",
    )
    assert decoded["sub"] == "bot@acme.example"
    assert before <= decoded["iat"] <= after
    assert decoded["exp"] - decoded["iat"] == SALESFORCE_JWT_EXPIRY_SECONDS
    assert connector._auth_headers == {"Authorization": "Bearer sf-jwt-token"}


@pytest.mark.asyncio
async def test_jwt_bearer_flow_sandbox_infers_test_audience_and_supports_escaped_pem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    passphrase = b"ephemeral-test-passphrase"
    private_pem, public_key = _generate_rsa_keypair(passphrase=passphrase)
    single_line_pem = private_pem.replace("\n", "\\n")

    client = _RecordingAsyncClient(
        {"instance_url": "https://acme--uat.sandbox.my.salesforce.com", "access_token": "sf-sb-token"}
    )
    _patch_httpx_client(monkeypatch, client)

    connector = SalesforceConnector(
        {
            "client_id": "3MVG9_sandbox_key",
            "username": "bot@acme.example.uat",
            "private_key_pem": single_line_pem,
            "private_key_passphrase": passphrase.decode("ascii"),
            "my_domain": "acme--uat.sandbox.my.salesforce.com",
        }
    )
    await connector._authenticate()

    assert len(client.posts) == 1
    url, form = client.posts[0]
    assert url == "https://acme--uat.sandbox.my.salesforce.com/services/oauth2/token"
    assert form["grant_type"] == SALESFORCE_JWT_GRANT_TYPE

    decoded = jwt.decode(
        form["assertion"],
        public_key,
        algorithms=["RS256"],
        audience="https://test.salesforce.com",
        issuer="3MVG9_sandbox_key",
    )
    assert decoded["sub"] == "bot@acme.example.uat"


@pytest.mark.asyncio
async def test_jwt_bearer_rejects_non_rsa_or_corrupt_private_key_without_leaking_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _RecordingAsyncClient()
    _patch_httpx_client(monkeypatch, client)

    ec_key = ec.generate_private_key(ec.SECP256R1())
    ec_pem = ec_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")

    ec_connector = SalesforceConnector(
        {
            "client_id": "cid",
            "username": "bot@acme.example",
            "private_key": ec_pem,
        }
    )
    with pytest.raises(ValueError, match="RSA private key"):
        await ec_connector._authenticate()

    corrupt_secret = "not-a-pem-secret-material-marker-999"
    bad_connector = SalesforceConnector(
        {
            "client_id": "cid",
            "username": "bot@acme.example",
            "private_key": corrupt_secret,
        }
    )
    with pytest.raises(ValueError, match="valid RSA private key") as exc_info:
        await bad_connector._authenticate()
    assert corrupt_secret not in str(exc_info.value)
    assert client.posts == []


# ---------------------------------------------------------------------------
# 4. OAuth 2.0 Refresh Token Flow & 401 force_refresh behavior
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_token_flow_matches_cmo_sandbox_credentials_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _RecordingAsyncClient(
        {"instance_url": "https://acme.my.salesforce.com", "access_token": "sf-refreshed"}
    )
    _patch_httpx_client(monkeypatch, client)

    connector = SalesforceConnector(
        {
            "instance_url": "https://acme.my.salesforce.com",
            "refresh_token": "5Aep861_refresh_fixture",
            "client_id": "cid-cmo",
            "client_secret": "csec-cmo",
        }
    )
    await connector._authenticate()

    assert len(client.posts) == 1
    url, form = client.posts[0]
    assert url == "https://acme.my.salesforce.com/services/oauth2/token"
    assert form == {
        "grant_type": "refresh_token",
        "refresh_token": "5Aep861_refresh_fixture",
        "client_id": "cid-cmo",
        "client_secret": "csec-cmo",
    }
    assert connector._auth_headers == {"Authorization": "Bearer sf-refreshed"}


@pytest.mark.asyncio
async def test_execute_tool_401_forces_fresh_token_instead_of_reusing_static_access_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _RecordingAsyncClient(
        {"instance_url": "https://acme.my.salesforce.com", "access_token": "sf-new-after-401"}
    )
    _patch_httpx_client(monkeypatch, client)

    connector = SalesforceConnector(
        {
            "access_token": "sf-expired-initial",
            "instance_url": "https://acme.my.salesforce.com",
            "refresh_token": "5Aep861_refresh_fixture",
            "client_id": "cid-1",
            "client_secret": "csec-1",
        }
    )
    await connector._authenticate()
    assert connector._auth_headers == {"Authorization": "Bearer sf-expired-initial"}
    assert client.posts == []

    seen_headers: list[str] = []

    async def fake_query(**_params: Any) -> dict[str, Any]:
        seen_headers.append(connector._auth_headers["Authorization"])
        if len(seen_headers) == 1:
            req = httpx.Request("GET", "https://acme.my.salesforce.com/services/data/v60.0/query")
            raise httpx.HTTPStatusError("expired", request=req, response=httpx.Response(401, request=req))
        return {"records": [{"Id": "001"}]}

    async def fake_rebuild() -> None:
        return None

    connector._tool_registry["query"] = fake_query
    connector._rebuild_http_client = fake_rebuild  # type: ignore[method-assign]

    result = await connector.execute_tool("query", {"q": "SELECT Id FROM Account"})
    assert result == {"records": [{"Id": "001"}]}
    assert seen_headers == ["Bearer sf-expired-initial", "Bearer sf-new-after-401"]
    assert len(client.posts) == 1
    assert client.posts[0][1]["grant_type"] == "refresh_token"


@pytest.mark.asyncio
async def test_named_secret_lookup_does_not_leak_api_key_into_private_key_or_refresh_token() -> None:
    connector = SalesforceConnector(
        {
            "api_key": "unrelated-api-key",
            "access_token": "unrelated-access-token",
        }
    )
    assert connector._get_named_secret("private_key") == ""
    assert connector._get_named_secret("private_key_pem") == ""
    assert connector._get_named_secret("refresh_token") == ""
    assert connector._get_named_secret("client_secret") == ""
    assert connector._get_named_secret("password") == ""
    assert connector._get_named_secret("access_token") == "unrelated-access-token"


# ---------------------------------------------------------------------------
# 5. Sibling paths: background token_refresh + connectors API canonical URLs
# ---------------------------------------------------------------------------


def test_sibling_token_refresh_and_connectors_api_resolve_canonical_salesforce_urls() -> None:
    from api.v1 import connectors as connectors_api
    from core.tasks import token_refresh

    assert (
        token_refresh._canonical_refresh_token_url(
            "salesforce",
            {
                "my_domain": "https://acme.my.salesforce.com",
                "token_url": "https://attacker.example/token",
            },
        )
        == "https://acme.my.salesforce.com/services/oauth2/token"
    )
    assert (
        token_refresh._canonical_refresh_token_url(
            "salesforce",
            {"instance_url": "https://acme.my.salesforce.com"},
        )
        == "https://acme.my.salesforce.com/services/oauth2/token"
    )
    assert (
        token_refresh._canonical_refresh_token_url("salesforce_sandbox", {})
        == "https://test.salesforce.com/services/oauth2/token"
    )
    # Poisoned My Domain or instance_url must fail closed (None), never redirect or silently fallback.
    assert (
        token_refresh._canonical_refresh_token_url(
            "salesforce",
            {"my_domain": "https://attacker.example"},
        )
        is None
    )
    assert (
        token_refresh._canonical_refresh_token_url(
            "salesforce",
            {"instance_url": "https://169.254.169.254"},
        )
        is None
    )

    cleaned = connectors_api._canonicalize_connector_secret_urls(
        "salesforce",
        {
            "my_domain": "acme.my.salesforce.com",
            "refresh_token": "ref-fixture",
            "client_id": "cid",
            "client_secret": "csec",
            "token_url": "https://attacker.example/token",
        },
    )
    assert cleaned["token_url"] == "https://acme.my.salesforce.com/services/oauth2/token"

    # Private key markers & retarget keys are protected in connectors API.
    assert "private_key" in connectors_api._CMO_SECRET_KEY_MARKERS
    assert "private_key" in connectors_api._CONNECTOR_CREDENTIAL_ROTATION_KEYS
    assert "private_key_pem" in connectors_api._CONNECTOR_CREDENTIAL_ROTATION_KEYS
    assert "my_domain" in connectors_api._CONNECTOR_RETARGET_KEYS
    assert "instance_url" in connectors_api._CONNECTOR_RETARGET_KEYS
    assert connectors_api._cmo_safe_non_secret_config(
        {"my_domain": "acme.my.salesforce.com", "private_key": "SECRET_PEM", "private_key_pem": "SECRET_PEM"}
    ) == {"my_domain": "acme.my.salesforce.com"}

    # Sanity check direct helper normalization.
    assert normalize_salesforce_my_domain("acme.my.salesforce.com") == "https://acme.my.salesforce.com"
    assert (
        salesforce_token_url_for_config({"instance_url": "https://acme.lightning.force.com"})
        == "https://login.salesforce.com/services/oauth2/token"
    )


@pytest.mark.asyncio
async def test_rolling_migration_and_fail_closed_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_pem, _ = _generate_rsa_keypair()

    # 1. Rolling migration: my_domain present alongside stale password uses client_credentials
    #    and never sends password/username on the wire.
    cc_client = _RecordingAsyncClient(
        {"instance_url": "https://acme.my.salesforce.com", "access_token": "sf-migrated"}
    )
    _patch_httpx_client(monkeypatch, cc_client)
    migrated = SalesforceConnector(
        {
            "client_id": "cid",
            "client_secret": "csec",
            "my_domain": "acme.my.salesforce.com",
            "username": "legacy@acme.example",
            "password": "stale-password",
        }
    )
    await migrated._authenticate()
    assert cc_client.posts[0][1] == {
        "grant_type": "client_credentials",
        "client_id": "cid",
        "client_secret": "csec",
    }

    # 2. Public-client refresh_token omits empty client_secret and falls back to my_domain
    #    when token response omits instance_url.
    pkce_client = _RecordingAsyncClient({"access_token": "sf-pkce-token"})
    _patch_httpx_client(monkeypatch, pkce_client)
    pkce = SalesforceConnector(
        {
            "client_id": "cid-pkce",
            "refresh_token": "rt-pkce",
            "my_domain": "acme.my.salesforce.com",
        }
    )
    await pkce._authenticate()
    assert pkce_client.posts[0] == (
        "https://acme.my.salesforce.com/services/oauth2/token",
        {
            "grant_type": "refresh_token",
            "refresh_token": "rt-pkce",
            "client_id": "cid-pkce",
        },
    )
    assert pkce.base_url == "https://acme.my.salesforce.com/services/data/v60.0"

    # 3. Untrusted jwt_audience fails closed before any HTTP call.
    no_call_client = _RecordingAsyncClient()
    _patch_httpx_client(monkeypatch, no_call_client)
    bad_aud = SalesforceConnector(
        {
            "client_id": "cid",
            "username": "bot@acme.example",
            "private_key": private_pem,
            "jwt_audience": "https://attacker.example",
        }
    )
    with pytest.raises(ValueError, match="allowed provider host"):
        await bad_aud._authenticate()

    # 4. Unsupported auth_flow and missing JWT required fields fail closed.
    with pytest.raises(ValueError, match="Unsupported Salesforce auth_flow"):
        await SalesforceConnector({"auth_flow": "implicit", "client_id": "cid"})._authenticate()
    with pytest.raises(ValueError, match="username"):
        await SalesforceConnector(
            {"auth_flow": "jwt_bearer", "client_id": "cid", "private_key": private_pem}
        )._authenticate()

    # 5. Static-only access_token fails closed on force_refresh (401) instead of looping.
    static_only = SalesforceConnector(
        {"access_token": "sf-static", "instance_url": "https://acme.my.salesforce.com"}
    )
    with pytest.raises(ValueError, match="no renewable OAuth flow"):
        await static_only._authenticate(force_refresh=True)
    assert no_call_client.posts == []

    # 6. Missing access_token in OAuth token response fails closed.
    empty_token_client = _RecordingAsyncClient({"instance_url": "https://acme.my.salesforce.com"})
    _patch_httpx_client(monkeypatch, empty_token_client)
    with pytest.raises(ValueError, match="missing access_token"):
        await SalesforceConnector(
            {"client_id": "cid", "client_secret": "csec", "my_domain": "acme.my.salesforce.com"}
        )._authenticate()

