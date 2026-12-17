# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Admin endpoints for Custom OpenAPI 3.1 & Signed HTTP Webhook Tools (``api/v1/tool_registry_custom.py``).

Provides:
- ``PUT  /api/v1/tools/registry-http/{name:path}`` — attach or update an encrypted HTTPS webhook
  endpoint on a tool registration.
- ``GET  /api/v1/tools/registry-http/{name:path}`` — inspect masked endpoint configuration.
- ``POST /api/v1/tools/registry-openapi/import`` — parse an OpenAPI 3.0 / 3.1 JSON specification
  and register its operations as governed custom HTTP tools.
- ``POST /api/v1/tools/registry-http/{name:path}/invoke`` — execute a governed admin test invocation.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from api.deps import get_current_tenant, get_current_user, require_tenant_admin
from api.route_metadata import route_meta
from api.v1.agents import _user_uuid_from_claims
from core.config import settings
from core.database import get_tenant_session
from core.models.tool_registration import ToolRegistration
from core.tool_gateway import registry
from core.tool_gateway.custom_http import (
    CustomHttpToolError,
    execute_custom_http_tool,
    mask_endpoint_config,
    parse_openapi_operations,
    unseal_endpoint_config,
    validate_and_seal_endpoint_config,
)

router = APIRouter()


class HttpEndpointBindingIn(BaseModel):
    model_config = {"extra": "forbid"}

    description: str = Field("", max_length=500)
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "additionalProperties": True})
    output_schema: dict[str, Any] | None = None
    risk: str = Field("read", max_length=16)
    timeout_seconds: int = Field(30, ge=1, le=registry.MAX_TIMEOUT_SECONDS)
    max_output_bytes: int = Field(registry.DEFAULT_MAX_OUTPUT_BYTES, ge=1_000, le=registry.MAX_OUTPUT_BYTES)
    untrusted_output: bool = True
    enabled: bool = True
    url: str = Field(..., min_length=8, max_length=2048)
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "POST"
    headers: dict[str, str] = Field(default_factory=dict)
    auth_header: str = Field("Authorization", max_length=64)
    auth_secret: str = Field("", max_length=4096)
    hmac_signing_secret: str = Field("", max_length=4096)


class OpenAPIImportIn(BaseModel):
    model_config = {"extra": "forbid"}

    spec: dict[str, Any]
    base_url_override: str | None = Field(default=None, max_length=2048)
    name_prefix: str = Field(default="custom_http", min_length=2, max_length=48)
    auth_header: str = Field(default="Authorization", max_length=64)
    auth_secret: str = Field(default="", max_length=4096)
    hmac_signing_secret: str = Field(default="", max_length=4096)


class InvokeCustomToolIn(BaseModel):
    model_config = {"extra": "forbid"}

    params: dict[str, Any] = Field(default_factory=dict)


def _ensure_enabled() -> None:
    if not (registry.enabled() and getattr(settings, "custom_http_tools_enabled", False)):
        raise HTTPException(
            404,
            detail={
                "error": "custom_http_tools_disabled",
                "message": (
                    "Custom HTTP tools require AGENTICORG_TOOL_REGISTRY_ENABLED=true and "
                    "AGENTICORG_CUSTOM_HTTP_TOOLS_ENABLED=true."
                ),
            },
        )


@router.put("/tools/registry-http/{name:path}", dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="tools.registry.http.sensitive.write",
    rate_limit="standard",
    idempotency="idempotent-upsert-by-tenant-and-name",
    audit_event="tools.registry.http.upsert",
)
async def upsert_custom_http_tool(
    name: str,
    body: HttpEndpointBindingIn,
    tenant_id: str = Depends(get_current_tenant),
    user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    """Create or update a schema-validated custom HTTPS/webhook tool with tenant-KEK encrypted secrets."""
    _ensure_enabled()
    tid = uuid.UUID(tenant_id)
    actor = _user_uuid_from_claims(user)

    try:
        reg_fields = registry.parse_fields(
            {
                "name": name,
                "description": body.description,
                "input_schema": body.input_schema,
                "output_schema": body.output_schema,
                "risk": body.risk,
                "timeout_seconds": body.timeout_seconds,
                "max_output_bytes": body.max_output_bytes,
                "untrusted_output": body.untrusted_output,
                "enabled": body.enabled,
            }
        )
        ciphertext, masked_ep = await validate_and_seal_endpoint_config(
            tid,
            {
                "url": body.url,
                "method": body.method,
                "headers": body.headers,
                "auth_header": body.auth_header,
                "auth_secret": body.auth_secret,
                "hmac_signing_secret": body.hmac_signing_secret,
            },
        )
    except registry.RegistryError as exc:
        raise HTTPException(exc.status, detail={"error": exc.code, "message": exc.message}) from None
    except CustomHttpToolError as exc:
        raise HTTPException(exc.status, detail={"error": exc.code, "message": exc.message}) from None

    async with get_tenant_session(tid) as session:
        existing = (
            await session.execute(
                select(ToolRegistration).where(
                    ToolRegistration.tenant_id == tid,
                    ToolRegistration.name == reg_fields["name"],
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            row = ToolRegistration(
                tenant_id=tid,
                created_by=actor,
                updated_by=actor,
                endpoint_config_ciphertext=ciphertext,
                **reg_fields,
            )
            session.add(row)
            await session.flush()
        else:
            for k, v in reg_fields.items():
                setattr(existing, k, v)
            existing.endpoint_config_ciphertext = ciphertext
            existing.updated_by = actor
            row = existing
            await session.flush()
        reg_dict = registry.registration_of(row).to_dict()
        row_id = str(row.id)

    registry.invalidate(tid)
    return {
        "id": row_id,
        **reg_dict,
        "http_endpoint": masked_ep,
    }


@router.get("/tools/registry-http/{name:path}", dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="tools.registry.http.sensitive.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="tools.registry.http.read",
)
async def get_custom_http_tool(
    name: str,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Return masked HTTP endpoint metadata for a registered tool without exposing raw secrets."""
    _ensure_enabled()
    tid = uuid.UUID(tenant_id)
    try:
        clean_name = registry.normalise_name(name)
    except registry.RegistryError as exc:
        raise HTTPException(exc.status, detail={"error": exc.code, "message": exc.message}) from None

    async with get_tenant_session(tid) as session:
        row = (
            await session.execute(
                select(ToolRegistration).where(
                    ToolRegistration.tenant_id == tid,
                    ToolRegistration.name == clean_name,
                )
            )
        ).scalar_one_or_none()

    if row is None or not row.endpoint_config_ciphertext:
        raise HTTPException(404, detail={"error": "not_found", "message": "No HTTP endpoint configured for tool"})

    cfg = unseal_endpoint_config(tid, row.endpoint_config_ciphertext)
    return {
        "id": str(row.id),
        **registry.registration_of(row).to_dict(),
        "http_endpoint": mask_endpoint_config(cfg),
    }


@router.post("/tools/registry-openapi/import", dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="tools.registry.openapi.sensitive.write",
    rate_limit="standard",
    idempotency="idempotent-upsert-by-operation-id",
    audit_event="tools.registry.openapi.import",
)
async def import_openapi_tools(
    body: OpenAPIImportIn,
    tenant_id: str = Depends(get_current_tenant),
    user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    """Import an OpenAPI 3.0 / 3.1 specification and register its operations as governed custom HTTP tools."""
    _ensure_enabled()
    tid = uuid.UUID(tenant_id)
    actor = _user_uuid_from_claims(user)

    try:
        operations = parse_openapi_operations(
            body.spec,
            base_url_override=body.base_url_override,
            name_prefix=body.name_prefix,
        )
    except CustomHttpToolError as exc:
        raise HTTPException(exc.status, detail={"error": exc.code, "message": exc.message}) from None

    imported: list[dict[str, Any]] = []
    async with get_tenant_session(tid) as session:
        for op in operations:
            try:
                reg_fields = registry.parse_fields(
                    {
                        "name": op["name"],
                        "description": op["description"],
                        "input_schema": op["input_schema"],
                        "risk": op["risk"],
                    }
                )
                ciphertext, masked_ep = await validate_and_seal_endpoint_config(
                    tid,
                    {
                        "url": op["endpoint"]["url"],
                        "method": op["endpoint"]["method"],
                        "auth_header": body.auth_header,
                        "auth_secret": body.auth_secret,
                        "hmac_signing_secret": body.hmac_signing_secret,
                    },
                )
            except (registry.RegistryError, CustomHttpToolError) as exc:
                raise HTTPException(exc.status, detail={"error": exc.code, "message": exc.message}) from None

            existing = (
                await session.execute(
                    select(ToolRegistration).where(
                        ToolRegistration.tenant_id == tid,
                        ToolRegistration.name == reg_fields["name"],
                    )
                )
            ).scalar_one_or_none()
            if existing is None:
                row = ToolRegistration(
                    tenant_id=tid,
                    created_by=actor,
                    updated_by=actor,
                    endpoint_config_ciphertext=ciphertext,
                    **reg_fields,
                )
                session.add(row)
                await session.flush()
            else:
                for k, v in reg_fields.items():
                    setattr(existing, k, v)
                existing.endpoint_config_ciphertext = ciphertext
                existing.updated_by = actor
                row = existing
                await session.flush()
            imported.append({"name": row.name, "risk": row.risk, "http_endpoint": masked_ep})

    registry.invalidate(tid)
    return {"imported_count": len(imported), "tools": imported}


@router.post("/tools/registry-http/{name:path}/invoke", dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="tools.registry.http.invoke.write",
    rate_limit="standard",
    idempotency="not_idempotent-custom-tool-invoke",
    audit_event="tools.registry.http.invoke",
)
async def invoke_custom_http_tool_endpoint(
    name: str,
    body: InvokeCustomToolIn,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Execute a governed test invocation of a registered custom HTTP tool."""
    _ensure_enabled()
    tid = uuid.UUID(tenant_id)
    try:
        result = await execute_custom_http_tool(tid, name, body.params)
    except CustomHttpToolError as exc:
        raise HTTPException(exc.status, detail={"error": exc.code, "message": exc.message}) from None
    return {"ok": True, "tool": name, "result": result}
