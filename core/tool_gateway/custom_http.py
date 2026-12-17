# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Executable Custom OpenAPI 3.1 & Signed HTTP Webhook Tools (``core/tool_gateway/custom_http.py``).

Enables tenant administrators to register zero-code custom tools backed by
HTTPS endpoints or imported OpenAPI 3.0 / 3.1 specifications while preserving
every AgenticOrg security invariant:
1. SSRF & DNS-rebinding defense via ``validate_public_url_async`` and
   ``build_pinned_async_transport``.
2. Tenant-KEK encryption of bearer tokens, API keys, custom headers, and
   HMAC-SHA256 webhook signing secrets (``endpoint_config_ciphertext``).
3. Strict input & output JSON Schema validation and timeout/byte envelopes
   from ``core.tool_gateway.registry``.
4. Untrusted external output screening via ``guard_retrieval_texts``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import uuid
from typing import Any

import httpx
from jsonschema import Draft202012Validator
from sqlalchemy import select

from core.config import settings
from core.crypto.tenant_secrets import decrypt_for_tenant, encrypt_for_tenant
from core.database import get_tenant_session
from core.governance.guardrails.hooks import guard_retrieval_texts
from core.models.tool_registration import ToolRegistration
from core.security.egress import build_pinned_async_transport, validate_public_url_async
from core.tool_gateway import registry

ALLOWED_HTTP_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_OP_NAME_CLEAN_RE = re.compile(r"[^a-z0-9_.-]+")
_DISALLOWED_HEADER_NAMES: frozenset[str] = frozenset({"host", "content-length", "transfer-encoding", "connection"})


class CustomHttpToolError(ValueError):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


async def validate_and_seal_endpoint_config(
    tenant_id: uuid.UUID,
    raw_cfg: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Validate an HTTP tool endpoint configuration, encrypt secrets under tenant KEK, and return masked view."""
    url = str(raw_cfg.get("url") or "").strip()
    if not url:
        raise CustomHttpToolError(422, "invalid_url", "Endpoint url is required")
    try:
        validated = await validate_public_url_async(url, allowed_schemes=("https",), require_dns=True)
    except ValueError as exc:
        raise CustomHttpToolError(422, "ssrf_blocked_url", str(exc)) from exc

    method = str(raw_cfg.get("method") or "POST").strip().upper()
    if method not in ALLOWED_HTTP_METHODS:
        raise CustomHttpToolError(422, "invalid_method", f"HTTP method must be one of {sorted(ALLOWED_HTTP_METHODS)}")

    raw_headers = raw_cfg.get("headers") or {}
    if not isinstance(raw_headers, dict) or len(raw_headers) > 20:
        raise CustomHttpToolError(422, "invalid_headers", "headers must be an object with at most 20 entries")
    clean_headers: dict[str, str] = {}
    for k, v in raw_headers.items():
        hk = str(k).strip()
        if not hk or hk.lower() in _DISALLOWED_HEADER_NAMES:
            continue
        clean_headers[hk[:64]] = str(v)[:512]

    auth_header_name = str(raw_cfg.get("auth_header") or "Authorization").strip()[:64] or "Authorization"
    auth_secret = str(raw_cfg.get("auth_secret") or "").strip()
    hmac_secret = str(raw_cfg.get("hmac_signing_secret") or "").strip()

    stored_payload = {
        "tenant_id": str(tenant_id),
        "url": validated.url,
        "method": method,
        "headers": clean_headers,
        "auth_header": auth_header_name,
        "auth_secret": auth_secret,
        "hmac_signing_secret": hmac_secret,
    }
    ciphertext = await encrypt_for_tenant(json.dumps(stored_payload, separators=(",", ":")), tenant_id)
    return ciphertext, mask_endpoint_config(stored_payload)


def unseal_endpoint_config(tenant_id: uuid.UUID, ciphertext: str) -> dict[str, Any]:
    """Decrypt and verify tenant binding on ``endpoint_config_ciphertext``."""
    parsed = json.loads(decrypt_for_tenant(ciphertext))
    if not isinstance(parsed, dict) or parsed.get("tenant_id") != str(tenant_id):
        raise CustomHttpToolError(403, "tenant_mismatch", "Endpoint config tenant binding mismatch")
    return parsed


def mask_endpoint_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return a secret-free summary safe for admin UI display."""
    auth_sec = str(cfg.get("auth_secret") or "")
    hmac_sec = str(cfg.get("hmac_signing_secret") or "")
    return {
        "url": str(cfg.get("url") or ""),
        "method": str(cfg.get("method") or "POST"),
        "header_keys": sorted((cfg.get("headers") or {}).keys()),
        "auth_header": str(cfg.get("auth_header") or "Authorization"),
        "has_auth_secret": bool(auth_sec),
        "has_hmac_signing_secret": bool(hmac_sec),
    }


def parse_openapi_operations(
    spec: dict[str, Any],
    *,
    base_url_override: str | None = None,
    name_prefix: str = "custom_http",
) -> list[dict[str, Any]]:
    """Convert an OpenAPI 3.0 / 3.1 JSON document into governed tool registration descriptors."""
    if not isinstance(spec, dict) or not isinstance(spec.get("paths"), dict):
        raise CustomHttpToolError(422, "invalid_openapi", "OpenAPI document must contain a paths object")

    servers = spec.get("servers")
    server_url = ""
    if base_url_override and base_url_override.strip():
        server_url = base_url_override.strip().rstrip("/")
    elif isinstance(servers, list) and servers and isinstance(servers[0], dict):
        server_url = str(servers[0].get("url") or "").strip().rstrip("/")
    if not server_url.startswith("https://"):
        raise CustomHttpToolError(422, "https_required", "OpenAPI base server URL must use https://")

    prefix = _OP_NAME_CLEAN_RE.sub("_", (name_prefix or "custom_http").strip().lower()).strip("_") or "custom_http"
    operations: list[dict[str, Any]] = []

    for path_key, path_item in spec["paths"].items():
        if not isinstance(path_item, dict) or not str(path_key).startswith("/"):
            continue
        for method_lower in ("get", "post", "put", "patch", "delete"):
            op = path_item.get(method_lower)
            if not isinstance(op, dict):
                continue
            raw_op_id = str(op.get("operationId") or f"{method_lower}_{path_key.strip('/')}")
            clean_op = _OP_NAME_CLEAN_RE.sub("_", raw_op_id.lower()).strip("_")[:90]
            if not clean_op:
                continue
            full_name = f"{prefix}:{clean_op}"

            properties: dict[str, Any] = {}
            required: list[str] = []

            for param in op.get("parameters") or []:
                if not isinstance(param, dict) or not param.get("name"):
                    continue
                pname = str(param["name"])
                pschema = param.get("schema") if isinstance(param.get("schema"), dict) else {"type": "string"}
                if not registry._references(pschema):
                    properties[pname] = pschema
                    if param.get("required") is True:
                        required.append(pname)

            req_body = op.get("requestBody")
            if isinstance(req_body, dict):
                content = req_body.get("content") or {}
                json_media = content.get("application/json") if isinstance(content, dict) else None
                body_schema = json_media.get("schema") if isinstance(json_media, dict) else None
                if isinstance(body_schema, dict) and not registry._references(body_schema):
                    if isinstance(body_schema.get("properties"), dict):
                        properties.update(body_schema["properties"])
                        for req_key in body_schema.get("required") or []:
                            if isinstance(req_key, str) and req_key not in required:
                                required.append(req_key)

            input_schema: dict[str, Any] = {
                "type": "object",
                "properties": properties,
                "additionalProperties": True,
            }
            if required:
                input_schema["required"] = required

            risk = (
                "read" if method_lower == "get" else ("destructive" if method_lower == "delete" else "customer-write")
            )
            desc = str(op.get("summary") or op.get("description") or f"{method_lower.upper()} {path_key}").strip()[:500]
            operations.append(
                {
                    "name": full_name,
                    "description": desc,
                    "input_schema": input_schema,
                    "risk": risk,
                    "endpoint": {
                        "url": f"{server_url}{path_key}",
                        "method": method_lower.upper(),
                    },
                }
            )
            if len(operations) >= 50:
                return operations
    return operations


def _interpolate_url_and_params(url_template: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    remaining = dict(params)

    def _repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in remaining:
            raise CustomHttpToolError(422, "missing_path_param", f"Missing required path parameter: {key}")
        val = str(remaining.pop(key))
        if "/" in val or ".." in val or "?" in val or "#" in val:
            raise CustomHttpToolError(422, "invalid_path_param", f"Path parameter {key!r} contains unsafe characters")
        return val

    interpolated = re.sub(r"\{([A-Za-z0-9_]+)\}", _repl, url_template)
    return interpolated, remaining


async def execute_custom_http_tool(
    tenant_id: uuid.UUID,
    tool_name: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Execute a tenant-registered custom HTTP/OpenAPI tool under JSON Schema, SSRF, and guardrail envelopes."""
    if not getattr(settings, "custom_http_tools_enabled", False):
        raise CustomHttpToolError(
            404,
            "custom_http_tools_disabled",
            "Custom HTTP tools are disabled (AGENTICORG_CUSTOM_HTTP_TOOLS_ENABLED=false)",
        )

    candidates = [tool_name.strip().lower()]
    if not candidates[0].startswith("custom_http:"):
        candidates.append(f"custom_http:{candidates[0]}")

    async with get_tenant_session(tenant_id) as session:
        row = (
            await session.execute(
                select(ToolRegistration).where(
                    ToolRegistration.tenant_id == tenant_id,
                    ToolRegistration.name.in_(candidates),
                    ToolRegistration.enabled.is_(True),
                )
            )
        ).scalar_one_or_none()

    if row is None or not row.endpoint_config_ciphertext:
        raise CustomHttpToolError(404, "tool_not_found", f"No enabled custom HTTP tool registered as {tool_name!r}")

    # 1. Validate inputs against registered Draft 2020-12 JSON Schema
    validator = Draft202012Validator(row.input_schema)
    errors = [e.message for e in validator.iter_errors(params or {})]
    if errors:
        raise CustomHttpToolError(422, "input_schema_violation", "; ".join(errors[:5]))

    # 2. Unseal encrypted endpoint config and re-validate final URL against SSRF & DNS rebinding
    cfg = unseal_endpoint_config(tenant_id, row.endpoint_config_ciphertext)
    final_url, remaining_params = _interpolate_url_and_params(str(cfg["url"]), params or {})
    try:
        validated = await validate_public_url_async(final_url, allowed_schemes=("https",), require_dns=True)
    except ValueError as exc:
        raise CustomHttpToolError(422, "ssrf_blocked_url", str(exc)) from exc

    method = str(cfg.get("method") or "POST").upper()
    headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "AgenticOrgCustomToolGateway/1.0",
        **(cfg.get("headers") or {}),
    }
    auth_secret = str(cfg.get("auth_secret") or "").strip()
    if auth_secret:
        auth_header = str(cfg.get("auth_header") or "Authorization")
        if auth_header.lower() == "authorization" and " " not in auth_secret:
            headers[auth_header] = f"Bearer {auth_secret}"
        else:
            headers[auth_header] = auth_secret

    body_bytes: bytes | None = None
    query_params: dict[str, Any] | None = None
    if method in {"GET", "DELETE"}:
        query_params = remaining_params or None
    else:
        body_bytes = json.dumps(remaining_params, separators=(",", ":"), default=str).encode("utf-8")
        headers["Content-Type"] = "application/json"

    hmac_secret = str(cfg.get("hmac_signing_secret") or "").strip()
    if hmac_secret:
        ts = str(int(time.time()))
        signed_payload = ts.encode("ascii") + b"." + (body_bytes or b"")
        digest = hmac.new(hmac_secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
        headers["X-AgenticOrg-Timestamp"] = ts
        headers["X-AgenticOrg-Signature-256"] = f"sha256={digest}"

    async with httpx.AsyncClient(
        timeout=float(max(1, min(300, row.timeout_seconds))),
        follow_redirects=False,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        resp = await client.request(
            method,
            validated.url,
            headers=headers,
            params=query_params,
            content=body_bytes,
        )

    raw_out = resp.content[: row.max_output_bytes]
    if len(resp.content) > row.max_output_bytes:
        raise CustomHttpToolError(
            502, "output_cap_exceeded", f"Upstream response exceeded {row.max_output_bytes} bytes"
        )
    if resp.status_code >= 400:
        raise CustomHttpToolError(
            502, "upstream_http_error", f"Upstream tool endpoint returned HTTP {resp.status_code}"
        )

    try:
        parsed_out: Any = json.loads(raw_out.decode("utf-8")) if raw_out else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        parsed_out = {"text": raw_out.decode("utf-8", errors="replace")}

    if row.output_schema and isinstance(parsed_out, dict):
        out_errors = [e.message for e in Draft202012Validator(row.output_schema).iter_errors(parsed_out)]
        if out_errors:
            raise CustomHttpToolError(502, "output_schema_violation", "; ".join(out_errors[:5]))

    if row.untrusted_output:
        serialized = json.dumps(parsed_out, default=str)
        screened = await guard_retrieval_texts(
            [serialized],
            tenant_id=str(tenant_id),
            use_case="custom_http_tool",
        )
        if not screened or screened[0] is None:
            raise CustomHttpToolError(422, "guardrail_blocked", "Tool output blocked by retrieval guardrail")
        if isinstance(parsed_out, dict):
            return {**parsed_out, "_untrusted": True}
        return {"data": parsed_out, "_untrusted": True}

    return parsed_out if isinstance(parsed_out, dict) else {"data": parsed_out}
