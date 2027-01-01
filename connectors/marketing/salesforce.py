# ruff: noqa: S608 -- SOQL is sent to Salesforce API, not a SQL database
"""Salesforce connector for native CRM operations."""

from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx
import jwt
import structlog
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from connectors.framework.base_connector import BaseConnector
from connectors.framework.url_security import require_https_origin

logger = structlog.get_logger()

SALESFORCE_LOGIN_URLS = {
    "production": "https://login.salesforce.com/services/oauth2/token",
    "login": "https://login.salesforce.com/services/oauth2/token",
    "sandbox": "https://test.salesforce.com/services/oauth2/token",
    "test": "https://test.salesforce.com/services/oauth2/token",
}
SALESFORCE_AUDIENCE_ORIGINS = {
    "production": "https://login.salesforce.com",
    "login": "https://login.salesforce.com",
    "sandbox": "https://test.salesforce.com",
    "test": "https://test.salesforce.com",
}
# RFC 7523 Section 2.1: JWT Bearer Token Grant Type URI.
SALESFORCE_JWT_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:jwt-bearer"
# Salesforce OAuth 2.0 JWT Bearer Flow enforces a 3-minute assertion expiry window.
SALESFORCE_JWT_EXPIRY_SECONDS = 180
_SALESFORCE_SHARED_LOGIN_HOSTS = frozenset({"login.salesforce.com", "test.salesforce.com"})
_SALESFORCE_SANDBOX_DOMAIN_SUFFIXES = (
    ".sandbox.my.salesforce.com",
    ".scratch.my.salesforce.com",
)
_SUPPORTED_AUTH_FLOWS = ("jwt_bearer", "refresh_token", "client_credentials")
_PASSWORD_FLOW_RETIREMENT_ERROR = (
    "Salesforce OAuth 2.0 Username-Password flow (grant_type=password) is retired "
    "(blocked on new orgs and disabled globally by Salesforce on February 20, 2027) "
    "and is not supported. Configure an External Client App using one of: "
    "(1) Client Credentials (client_id, client_secret, my_domain), "
    "(2) JWT Bearer (client_id, username, private_key), or "
    "(3) Refresh Token (client_id, refresh_token[, client_secret])."
)
_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")


def validate_salesforce_instance_url(
    value: Any,
    *,
    field: str = "Salesforce instance_url",
) -> str:
    """Validate a Salesforce API/instance HTTPS origin against allowed provider hosts."""
    return require_https_origin(
        str(value or "").strip(),
        field=field,
        allowed_exact_hosts=("login.salesforce.com", "test.salesforce.com"),
        allowed_host_suffixes=(".salesforce.com", ".force.com"),
    )


def normalize_salesforce_my_domain(
    value: Any,
    *,
    field: str = "Salesforce my_domain",
) -> str:
    """Validate and normalize a Salesforce org My Domain HTTPS origin.

    Accepts either an HTTPS origin (``https://acme.my.salesforce.com``) or a bare
    My Domain hostname (``acme.my.salesforce.com``). Rejects shared login hosts
    (``login.salesforce.com`` and ``test.salesforce.com``) as well as untrusted
    hosts.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError(f"{field} is required")

    if "://" not in raw and "/" not in raw and "@" not in raw and not any(ch.isspace() for ch in raw):
        candidate = f"https://{raw}"
    else:
        candidate = raw

    parsed = urlparse(candidate)
    host = (parsed.hostname or "").rstrip(".").lower()
    if parsed.scheme == "https" and host in _SALESFORCE_SHARED_LOGIN_HOSTS:
        raise ValueError(
            f"{field} must be your org's My Domain URL "
            "(https://<org>.my.salesforce.com); login.salesforce.com and "
            "test.salesforce.com are not supported for My Domain OAuth flows"
        )

    return require_https_origin(
        candidate,
        field=field,
        allowed_host_suffixes=(".my.salesforce.com",),
    )


def salesforce_token_url_for_config(
    config: dict[str, Any] | None,
    *,
    require_my_domain: bool = False,
    default_environment: str = "production",
) -> str:
    """Resolve the canonical Salesforce OAuth 2.0 token endpoint for a config."""
    cfg = config or {}
    raw_my_domain = str(cfg.get("my_domain") or "").strip()
    if raw_my_domain:
        origin = normalize_salesforce_my_domain(raw_my_domain)
        return f"{origin}/services/oauth2/token"

    raw_instance_url = str(cfg.get("instance_url") or "").strip()
    if raw_instance_url:
        if require_my_domain:
            origin = normalize_salesforce_my_domain(
                raw_instance_url,
                field="Salesforce instance_url",
            )
            return f"{origin}/services/oauth2/token"
        origin = validate_salesforce_instance_url(raw_instance_url)
        if origin.endswith(".salesforce.com"):
            return f"{origin}/services/oauth2/token"

    if require_my_domain:
        raise ValueError(
            "Salesforce OAuth 2.0 Client Credentials flow requires your org's "
            "My Domain URL in 'my_domain' (e.g. https://<org>.my.salesforce.com); "
            "login.salesforce.com and test.salesforce.com are not supported."
        )

    environment = str(
        cfg.get("environment") or cfg.get("login_domain") or default_environment
    ).strip().lower()
    return SALESFORCE_LOGIN_URLS.get(environment, SALESFORCE_LOGIN_URLS["production"])


class SalesforceConnector(BaseConnector):
    name = "salesforce"
    category = "marketing"
    auth_type = "oauth2"
    base_url = "https://org.my.salesforce.com/services/data/v60.0"
    rate_limit_rpm = 300
    tools = [
        "query",
        "validate_crm_access",
        "create_lead",
        "list_accounts",
        "search_accounts",
        "get_account",
        "create_account",
        "update_account",
        "delete_account",
        "list_contacts",
        "search_contacts",
        "get_contact",
        "create_contact",
        "update_contact",
        "delete_contact",
        "list_opportunities",
        "search_opportunities",
        "get_opportunity",
        "create_opportunity",
        "update_opportunity",
        "delete_opportunity",
        "create_task",
        "create_note",
        "create_opportunity_contact_role",
    ]

    def __init__(self, config: dict[str, Any] | None = None):
        safe_config = dict(config or {})
        safe_config.pop("base_url", None)
        super().__init__(safe_config)
        self._instance_url = ""

    def _register_tools(self):
        self._tool_registry["query"] = self.query
        self._tool_registry["validate_crm_access"] = self.validate_crm_access
        self._tool_registry["create_lead"] = self.create_lead
        self._tool_registry["list_accounts"] = self.list_accounts
        self._tool_registry["search_accounts"] = self.search_accounts
        self._tool_registry["get_account"] = self.get_account
        self._tool_registry["create_account"] = self.create_account
        self._tool_registry["update_account"] = self.update_account
        self._tool_registry["delete_account"] = self.delete_account
        self._tool_registry["list_contacts"] = self.list_contacts
        self._tool_registry["search_contacts"] = self.search_contacts
        self._tool_registry["get_contact"] = self.get_contact
        self._tool_registry["create_contact"] = self.create_contact
        self._tool_registry["update_contact"] = self.update_contact
        self._tool_registry["delete_contact"] = self.delete_contact
        self._tool_registry["list_opportunities"] = self.list_opportunities
        self._tool_registry["search_opportunities"] = self.search_opportunities
        self._tool_registry["get_opportunity"] = self.get_opportunity
        self._tool_registry["create_opportunity"] = self.create_opportunity
        self._tool_registry["update_opportunity"] = self.update_opportunity
        self._tool_registry["delete_opportunity"] = self.delete_opportunity
        self._tool_registry["create_task"] = self.create_task
        self._tool_registry["create_note"] = self.create_note
        self._tool_registry["create_opportunity_contact_role"] = (
            self.create_opportunity_contact_role
        )

    def _get_named_secret(self, key: str) -> str:
        """Retrieve a specific named secret without falling back to api_key/access_token."""
        direct = self.config.get(key)
        if direct is not None and str(direct).strip():
            return str(direct).strip()

        env_key = f"{self.name.upper()}_{key.upper()}"
        env_val = self.config.get(env_key)
        if env_val is not None and str(env_val).strip():
            return str(env_val).strip()

        per_key_ref = str(self.config.get(f"secret_ref_{key}") or "").strip()
        global_ref = str(self.config.get("secret_ref") or "").strip()
        secret_ref = per_key_ref or global_ref
        if secret_ref:
            resolved = self._resolve_gcp_secret(secret_ref, key)
            if resolved and str(resolved).strip():
                return str(resolved).strip()

        return ""

    def _has_credentials(self) -> bool:
        if super()._has_credentials():
            return True
        if not self.config:
            return False
        for key in (
            "kms_signing_key_version",
            "private_key",
            "private_key_pem",
            "access_token",
            "client_id",
            "client_secret",
            "refresh_token",
            "password",
        ):
            if self._get_named_secret(key):
                return True
        return False

    def _jwt_audience(self) -> str:
        explicit_aud = str(self.config.get("jwt_audience") or "").strip()
        if explicit_aud:
            return require_https_origin(
                explicit_aud,
                field="Salesforce jwt_audience",
                allowed_exact_hosts=("login.salesforce.com", "test.salesforce.com"),
                allowed_host_suffixes=(".my.salesforce.com", ".salesforce.com", ".force.com", ".site.com"),
            )

        explicit_env = str(
            self.config.get("environment") or self.config.get("login_domain") or ""
        ).strip().lower()
        if explicit_env:
            return SALESFORCE_AUDIENCE_ORIGINS.get(
                explicit_env,
                SALESFORCE_AUDIENCE_ORIGINS["production"],
            )

        for key in ("my_domain", "instance_url"):
            raw = str(self.config.get(key) or "").strip()
            if not raw:
                continue
            candidate = raw if "://" in raw else f"https://{raw}"
            host = (urlparse(candidate).hostname or "").rstrip(".").lower()
            if host.endswith(_SALESFORCE_SANDBOX_DOMAIN_SUFFIXES):
                return SALESFORCE_AUDIENCE_ORIGINS["sandbox"]

        return SALESFORCE_AUDIENCE_ORIGINS["production"]

    def _jwt_claims(self, *, client_id: str, username: str) -> dict[str, Any]:
        now = int(time.time())
        return {
            "iss": client_id,
            "sub": username,
            "aud": self._jwt_audience(),
            "iat": now,
            "exp": now + SALESFORCE_JWT_EXPIRY_SECONDS,
        }

    def _build_jwt_assertion(
        self,
        *,
        client_id: str,
        username: str,
        private_key_pem: str,
    ) -> str:
        """Build an RS256-signed JWT Bearer assertion (RFC 7523 Sections 2.1 and 3)."""
        pem_text = private_key_pem.strip()
        if "-----BEGIN" in pem_text and "\n" not in pem_text and "\\n" in pem_text:
            pem_text = pem_text.replace("\\n", "\n")

        passphrase = self._get_named_secret("private_key_passphrase")
        passphrase_bytes = passphrase.encode("utf-8") if passphrase else None
        try:
            loaded_key = serialization.load_pem_private_key(
                pem_text.encode("utf-8"),
                password=passphrase_bytes,
            )
        except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
            raise ValueError(
                "Salesforce private_key must be a valid RSA private key in PEM format"
            ) from exc

        if not isinstance(loaded_key, rsa.RSAPrivateKey):
            raise ValueError(
                "Salesforce JWT Bearer private_key must be an RSA private key (RS256)"
            )

        claims = self._jwt_claims(client_id=client_id, username=username)
        encoded = jwt.encode(claims, loaded_key, algorithm="RS256")
        return encoded if isinstance(encoded, str) else encoded.decode("ascii")

    async def _build_kms_jwt_assertion(
        self,
        *,
        client_id: str,
        username: str,
        kms_key_version: str,
    ) -> str:
        """Sign an RFC 7523 RS256 JWT Bearer assertion directly inside Cloud KMS / HSM."""
        from core.crypto.kms_jwt import sign_rs256_jwt_with_kms_async

        claims = self._jwt_claims(client_id=client_id, username=username)
        kid = str(self.config.get("kms_signing_key_id") or "").strip() or None
        return await sign_rs256_jwt_with_kms_async(
            claims,
            key_version_name=kms_key_version,
            kid=kid,
        )

    async def _resolve_auth_request_async(self) -> tuple[str, dict[str, str], str]:
        """Select a supported Salesforce OAuth 2.0 flow and build its token request."""
        raw_flow = str(
            self.config.get("auth_flow") or self.config.get("grant_type") or ""
        ).strip().lower()
        normalized_flow = raw_flow.replace("-", "_")
        if raw_flow == SALESFORCE_JWT_GRANT_TYPE or normalized_flow in {
            "urn:ietf:params:oauth:grant_type:jwt_bearer",
            "jwt",
        }:
            normalized_flow = "jwt_bearer"

        if normalized_flow == "password":
            raise ValueError(_PASSWORD_FLOW_RETIREMENT_ERROR)
        if normalized_flow and normalized_flow not in _SUPPORTED_AUTH_FLOWS:
            raise ValueError(
                f"Unsupported Salesforce auth_flow '{raw_flow}'. "
                f"Supported flows: {', '.join(_SUPPORTED_AUTH_FLOWS)}."
            )

        client_id = self._get_named_secret("client_id")
        client_secret = self._get_named_secret("client_secret")
        refresh_token = self._get_named_secret("refresh_token")
        kms_key_version = self._get_named_secret("kms_signing_key_version")
        private_key = self._get_named_secret("private_key") or self._get_named_secret("private_key_pem")
        username = self._get_named_secret("username")
        legacy_password = self._get_named_secret("password")
        has_my_domain = bool(str(self.config.get("my_domain") or "").strip())

        if normalized_flow:
            flow = normalized_flow
        elif kms_key_version or private_key:
            flow = "jwt_bearer"
        elif refresh_token:
            flow = "refresh_token"
        elif has_my_domain and client_id and client_secret:
            flow = "client_credentials"
        elif legacy_password:
            raise ValueError(_PASSWORD_FLOW_RETIREMENT_ERROR)
        elif client_id and client_secret:
            flow = "client_credentials"
        else:
            raise ValueError(
                "Salesforce connector requires credentials for one of the supported "
                "OAuth 2.0 flows: Client Credentials (client_id, client_secret, my_domain), "
                "JWT Bearer (client_id, username, private_key or kms_signing_key_version), "
                "Refresh Token (client_id, refresh_token[, client_secret]), or a pre-issued "
                "access_token with instance_url."
            )

        if legacy_password:
            logger.warning("salesforce_legacy_password_ignored", flow=flow)

        if flow == "jwt_bearer":
            missing = [
                name
                for name, val in (
                    ("client_id", client_id),
                    ("username", username),
                    ("private_key or kms_signing_key_version", kms_key_version or private_key),
                )
                if not val
            ]
            if missing:
                raise ValueError(
                    f"Salesforce JWT Bearer flow requires {', '.join(missing)}"
                )
            token_url = salesforce_token_url_for_config(self.config, require_my_domain=False)
            if kms_key_version:
                assertion = await self._build_kms_jwt_assertion(
                    client_id=client_id,
                    username=username,
                    kms_key_version=kms_key_version,
                )
            else:
                assertion = self._build_jwt_assertion(
                    client_id=client_id,
                    username=username,
                    private_key_pem=private_key,
                )
            return (
                token_url,
                {
                    "grant_type": SALESFORCE_JWT_GRANT_TYPE,
                    "assertion": assertion,
                },
                flow,
            )

        if flow == "refresh_token":
            missing = [
                name
                for name, val in (
                    ("client_id", client_id),
                    ("refresh_token", refresh_token),
                )
                if not val
            ]
            if missing:
                raise ValueError(
                    f"Salesforce Refresh Token flow requires {', '.join(missing)}"
                )
            token_url = salesforce_token_url_for_config(self.config, require_my_domain=False)
            data: dict[str, str] = {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
            }
            if client_secret:
                data["client_secret"] = client_secret
            return token_url, data, flow

        # Client Credentials flow (RFC 6749 Section 4.4; Salesforce requires My Domain)
        missing = [
            name
            for name, val in (
                ("client_id", client_id),
                ("client_secret", client_secret),
            )
            if not val
        ]
        if missing:
            raise ValueError(
                f"Salesforce Client Credentials flow requires {', '.join(missing)}"
            )
        token_url = salesforce_token_url_for_config(self.config, require_my_domain=True)
        return (
            token_url,
            {
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
            },
            flow,
        )

    async def _authenticate(self, *, force_refresh: bool = False):
        access_token = self._get_named_secret("access_token")
        instance_url = str(self.config.get("instance_url") or "").strip()
        if not force_refresh and access_token and instance_url:
            self._instance_url = validate_salesforce_instance_url(instance_url)
            self.base_url = f"{self._instance_url}/services/data/v60.0"
            self._auth_headers = {"Authorization": f"Bearer {access_token}"}
            return

        if force_refresh and access_token and not any(
            (
                self._get_named_secret("kms_signing_key_version"),
                self._get_named_secret("private_key"),
                self._get_named_secret("private_key_pem"),
                self._get_named_secret("refresh_token"),
                self._get_named_secret("client_id") and self._get_named_secret("client_secret"),
                self.config.get("auth_flow"),
                self.config.get("grant_type"),
            )
        ):
            raise ValueError(
                "Salesforce access_token was rejected (401) and no renewable OAuth "
                "flow (jwt_bearer, refresh_token, or client_credentials) is configured."
            )

        token_url, data, _flow = await self._resolve_auth_request_async()

        async with httpx.AsyncClient(timeout=self.timeout_ms / 1000) as client:
            resp = await client.post(token_url, data=data)
            resp.raise_for_status()
            body = resp.json()

        token = str(body.get("access_token") or "").strip()
        if not token:
            raise ValueError("Salesforce OAuth token response missing access_token")

        response_instance_url = str(body.get("instance_url") or "").strip()
        if response_instance_url:
            self._instance_url = validate_salesforce_instance_url(response_instance_url)
        elif str(self.config.get("my_domain") or "").strip():
            self._instance_url = normalize_salesforce_my_domain(self.config["my_domain"])
        elif instance_url:
            self._instance_url = validate_salesforce_instance_url(instance_url)
        else:
            raise ValueError("Salesforce OAuth token response missing instance_url")

        self.base_url = f"{self._instance_url}/services/data/v60.0"
        self._auth_headers = {"Authorization": f"Bearer {token}"}

    def _login_url(self) -> str:
        environment = str(
            self.config.get("environment")
            or self.config.get("login_domain")
            or "production"
        ).strip().lower()
        return SALESFORCE_LOGIN_URLS.get(environment, SALESFORCE_LOGIN_URLS["production"])

    def _limit(self, params: dict[str, Any], default: int = 100) -> int:
        try:
            value = int(params.get("limit", default))
        except (TypeError, ValueError):
            value = default
        return max(1, min(value, 200))

    def _soql_literal(self, value: Any) -> str:
        escaped = str(value).replace("\\", "\\\\").replace("'", "\\'")
        return f"'{escaped}'"

    def _fields(self, params: dict[str, Any], default: str) -> str:
        raw = params.get("fields", default)
        if isinstance(raw, list | tuple):
            candidates = [str(field).strip() for field in raw]
        else:
            candidates = [field.strip() for field in str(raw or default).split(",")]
        fields = [field for field in candidates if _FIELD_RE.match(field)]
        return ",".join(fields) if fields else default

    async def _delete_sobject(self, object_name: str, object_id: Any) -> dict[str, Any]:
        if not object_id:
            return {"error": f"{object_name.lower()}_id is required"}
        if not self._client:
            raise RuntimeError("Connector not connected")
        resp = await self._client.delete(f"/sobjects/{object_name}/{object_id}")
        resp.raise_for_status()
        return {"status": "deleted", "object": object_name, "id": str(object_id)}

    async def _query_records(self, soql: str) -> dict[str, Any]:
        return await self._get("/query", {"q": soql})

    async def execute_tool(self, tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
        """Execute tool with automatic 401 retry (re-authenticates and retries once).

        The connector instance is cached per tenant, so a token obtained in
        ``_authenticate`` eventually expires mid-session. Re-auth + rebuild the
        HTTP client so fresh headers are used, then retry exactly once.
        """
        try:
            return await super().execute_tool(tool_name, params)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 401:
                raise
            logger.info("salesforce_401_retry", tool=tool_name)
            await self._authenticate(force_refresh=True)
            await self._rebuild_http_client()
            return await super().execute_tool(tool_name, params)

    async def health_check(self) -> dict[str, Any]:
        try:
            result = await self._get("/limits")
            return {
                "status": "healthy",
                "limits": len(result) if isinstance(result, dict) else 0,
            }
        # enterprise-gate: broad-except-ok reason=salesforce-health-probe-failure-returns-unhealthy
        except Exception as exc:  # noqa: BLE001
            return {"status": "unhealthy", "error": type(exc).__name__}

    async def query(self, **params) -> dict[str, Any]:
        """Run a SOQL query against Salesforce."""
        if not params.get("q"):
            return {"error": "q is required"}
        return await self._get("/query", params)

    async def validate_crm_access(self, **_params) -> dict[str, Any]:
        """Validate read access to core Salesforce CRM objects."""
        checks: dict[str, dict[str, Any]] = {}
        for object_name in ("Account", "Contact", "Opportunity", "Task"):
            try:
                data = await self._query_records(
                    f"SELECT Id FROM {object_name} LIMIT 1"  # nosec B608
                )
                checks[object_name] = {
                    "status": "ready",
                    "total_size": data.get("totalSize", 0),
                }
            except httpx.HTTPStatusError as exc:
                checks[object_name] = {
                    "status": "blocked",
                    "http_status": exc.response.status_code,
                }
            # enterprise-gate: broad-except-ok reason=salesforce-object-access-probe-reports-blocked
            except Exception as exc:  # noqa: BLE001
                checks[object_name] = {
                    "status": "blocked",
                    "error_type": type(exc).__name__,
                }
        ready = all(row.get("status") == "ready" for row in checks.values())
        return {"status": "healthy" if ready else "unhealthy", "objects": checks}

    async def create_lead(self, **params) -> dict[str, Any]:
        """Create a Lead in Salesforce."""
        if not params.get("LastName"):
            return {"error": "LastName is required"}
        if not params.get("Company"):
            return {"error": "Company is required"}
        return await self._post("/sobjects/Lead", params)

    async def list_accounts(self, **params) -> dict[str, Any]:
        """List Salesforce Accounts."""
        fields = self._fields(params, "Id,Name,Industry,AnnualRevenue,NumberOfEmployees")
        soql = (
            f"SELECT {fields} FROM Account ORDER BY LastModifiedDate DESC "  # nosec B608
            f"LIMIT {self._limit(params)}"
        )
        return await self._query_records(soql)

    async def search_accounts(self, **params) -> dict[str, Any]:
        """Search Salesforce Accounts by Name."""
        query = params.get("query") or params.get("name")
        if not query:
            return {"error": "query is required"}
        fields = self._fields(params, "Id,Name,Industry,AnnualRevenue,NumberOfEmployees")
        like = self._soql_literal(f"%{query}%")
        soql = (
            f"SELECT {fields} FROM Account WHERE Name LIKE {like} "  # nosec B608
            f"LIMIT {self._limit(params)}"
        )
        return await self._query_records(soql)

    async def get_account(self, **params) -> dict[str, Any]:
        """Get an Account by ID."""
        account_id = params.get("account_id") or params.get("id")
        if not account_id:
            return {"error": "account_id is required"}
        fields = self._fields(params, "Id,Name,Industry,AnnualRevenue,NumberOfEmployees")
        return await self._get(f"/sobjects/Account/{account_id}", {"fields": fields})

    async def create_account(self, **params) -> dict[str, Any]:
        """Create a Salesforce Account."""
        if not params.get("Name"):
            return {"error": "Name is required"}
        return await self._post("/sobjects/Account", params)

    async def update_account(self, **params) -> dict[str, Any]:
        """Update a Salesforce Account."""
        account_id = params.pop("account_id", None) or params.pop("id", None)
        if not account_id:
            return {"error": "account_id is required"}
        return await self._patch(f"/sobjects/Account/{account_id}", params)

    async def delete_account(self, **params) -> dict[str, Any]:
        """Delete a Salesforce Account."""
        return await self._delete_sobject(
            "Account",
            params.get("account_id") or params.get("id"),
        )

    async def list_contacts(self, **params) -> dict[str, Any]:
        """List Salesforce Contacts."""
        fields = self._fields(params, "Id,FirstName,LastName,Email,Phone,AccountId,Title")
        soql = (
            f"SELECT {fields} FROM Contact ORDER BY LastModifiedDate DESC "  # nosec B608
            f"LIMIT {self._limit(params)}"
        )
        return await self._query_records(soql)

    async def search_contacts(self, **params) -> dict[str, Any]:
        """Search Salesforce Contacts by name or email."""
        query = params.get("query") or params.get("email") or params.get("name")
        if not query:
            return {"error": "query is required"}
        fields = self._fields(params, "Id,FirstName,LastName,Email,Phone,AccountId,Title")
        like = self._soql_literal(f"%{query}%")
        soql = (
            f"SELECT {fields} FROM Contact WHERE Email LIKE {like} "  # nosec B608
            f"OR LastName LIKE {like} LIMIT {self._limit(params)}"
        )
        return await self._query_records(soql)

    async def get_contact(self, **params) -> dict[str, Any]:
        """Get a Salesforce Contact by ID."""
        contact_id = params.get("contact_id") or params.get("id")
        if not contact_id:
            return {"error": "contact_id is required"}
        fields = self._fields(params, "Id,FirstName,LastName,Email,Phone,AccountId,Title")
        return await self._get(f"/sobjects/Contact/{contact_id}", {"fields": fields})

    async def create_contact(self, **params) -> dict[str, Any]:
        """Create a Salesforce Contact."""
        if not params.get("LastName"):
            return {"error": "LastName is required"}
        return await self._post("/sobjects/Contact", params)

    async def update_contact(self, **params) -> dict[str, Any]:
        """Update a Salesforce Contact."""
        contact_id = params.pop("contact_id", None) or params.pop("id", None)
        if not contact_id:
            return {"error": "contact_id is required"}
        return await self._patch(f"/sobjects/Contact/{contact_id}", params)

    async def delete_contact(self, **params) -> dict[str, Any]:
        """Delete a Salesforce Contact."""
        return await self._delete_sobject(
            "Contact",
            params.get("contact_id") or params.get("id"),
        )

    async def list_opportunities(self, **params) -> dict[str, Any]:
        """List Opportunities via SOQL."""
        fields = self._fields(params, "Id,Name,Amount,StageName,CloseDate,AccountId")
        stage_filter = ""
        if params.get("stage"):
            stage_filter = f" WHERE StageName={self._soql_literal(params['stage'])}"
        soql = (
            f"SELECT {fields} FROM Opportunity{stage_filter} "  # nosec B608
            f"ORDER BY CloseDate DESC LIMIT {self._limit(params)}"
        )
        return await self._query_records(soql)

    async def search_opportunities(self, **params) -> dict[str, Any]:
        """Search Salesforce Opportunities by Name."""
        query = params.get("query") or params.get("name")
        if not query:
            return {"error": "query is required"}
        fields = self._fields(params, "Id,Name,Amount,StageName,CloseDate,AccountId")
        like = self._soql_literal(f"%{query}%")
        soql = (
            f"SELECT {fields} FROM Opportunity WHERE Name LIKE {like} "  # nosec B608
            f"LIMIT {self._limit(params)}"
        )
        return await self._query_records(soql)

    async def get_opportunity(self, **params) -> dict[str, Any]:
        """Get a Salesforce Opportunity by ID."""
        opp_id = params.get("opportunity_id") or params.get("id")
        if not opp_id:
            return {"error": "opportunity_id is required"}
        fields = self._fields(params, "Id,Name,Amount,StageName,CloseDate,AccountId")
        return await self._get(f"/sobjects/Opportunity/{opp_id}", {"fields": fields})

    async def create_opportunity(self, **params) -> dict[str, Any]:
        """Create a Salesforce Opportunity."""
        for required in ("Name", "StageName", "CloseDate"):
            if not params.get(required):
                return {"error": f"{required} is required"}
        return await self._post("/sobjects/Opportunity", params)

    async def update_opportunity(self, **params) -> dict[str, Any]:
        """Update an Opportunity."""
        opp_id = params.pop("opportunity_id", None) or params.pop("id", None)
        if not opp_id:
            return {"error": "opportunity_id is required"}
        return await self._patch(f"/sobjects/Opportunity/{opp_id}", params)

    async def delete_opportunity(self, **params) -> dict[str, Any]:
        """Delete a Salesforce Opportunity."""
        return await self._delete_sobject(
            "Opportunity",
            params.get("opportunity_id") or params.get("id"),
        )

    async def create_task(self, **params) -> dict[str, Any]:
        """Create a Task (follow-up, call, meeting)."""
        if not params.get("Subject"):
            return {"error": "Subject is required"}
        return await self._post("/sobjects/Task", params)

    async def create_note(self, **params) -> dict[str, Any]:
        """Create a Salesforce Note attached to a parent record."""
        parent_id = params.get("ParentId") or params.get("parent_id")
        title = params.get("Title") or params.get("title")
        body = params.get("Body") or params.get("body")
        if not parent_id:
            return {"error": "ParentId is required"}
        if not title:
            return {"error": "Title is required"}
        payload = {"ParentId": parent_id, "Title": title}
        if body:
            payload["Body"] = body
        return await self._post("/sobjects/Note", payload)

    async def create_opportunity_contact_role(self, **params) -> dict[str, Any]:
        """Associate a contact to an opportunity using OpportunityContactRole."""
        opportunity_id = params.get("OpportunityId") or params.get("opportunity_id")
        contact_id = params.get("ContactId") or params.get("contact_id")
        if not opportunity_id:
            return {"error": "OpportunityId is required"}
        if not contact_id:
            return {"error": "ContactId is required"}
        payload = {
            "OpportunityId": opportunity_id,
            "ContactId": contact_id,
            "Role": params.get("Role") or params.get("role", "Decision Maker"),
            "IsPrimary": bool(params.get("IsPrimary") or params.get("is_primary", False)),
        }
        return await self._post("/sobjects/OpportunityContactRole", payload)
