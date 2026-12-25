# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""MCP Streamable HTTP JSON-RPC 2.0 Transport (``api/v1/mcp_stream.py``).

Implements the Model Context Protocol Streamable HTTP specification on
``POST /api/v1/mcp/stream`` behind ``AGENTICORG_MCP_STREAMABLE_HTTP_ENABLED``:
- ``initialize`` — negotiates MCP protocol version ``2025-03-26`` and capabilities.
- ``tools/list`` — returns tenant-visible governed platform tools with JSON Schemas.
- ``tools/call`` — dispatches tool execution through ``ToolGateway`` / ``_execute_connector_tool``
  bound strictly to the authenticated server-side ``tenant_id`` and Grantex scopes.
- ``resources/list`` & ``prompts/list`` — exposes governed tenant knowledge & prompt catalogs.
- Supports both ``application/json`` and ``text/event-stream`` (SSE) Accept modes.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from api.deps import get_current_tenant, get_current_user
from api.route_metadata import route_meta
from core.config import settings
from core.langgraph.builtin_tools import (
    KNOWLEDGE_TOOL_SCHEMAS,
    MEMORY_TOOL_SCHEMAS,
    dispatch_builtin_connector_tool,
)

router = APIRouter()

MCP_PROTOCOL_VERSION = "2025-03-26"
_MCP_SSE_HEARTBEAT_SECONDS = 15.0


def _mcp_exposed_tools() -> dict[str, tuple[str, str]]:
    """Return built-in tools safe for remote MCP Streamable HTTP exposure (never code/SQL sandbox)."""
    exposed: dict[str, tuple[str, str]] = {}
    for name, fn in KNOWLEDGE_TOOL_SCHEMAS.items():
        exposed[name] = ("knowledge", (fn.__doc__ or "").strip().split("\n")[0])
    for name, fn in MEMORY_TOOL_SCHEMAS.items():
        exposed[name] = ("memory", (fn.__doc__ or "").strip().split("\n")[0])
    return exposed


class JsonRpcRequest(BaseModel):
    jsonrpc: str = Field(default="2.0")
    id: str | int | None = None
    method: str = Field(..., min_length=1, max_length=128)
    params: dict[str, Any] | None = None


def _rpc_result(req_id: str | int | None, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: str | int | None, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


async def _handle_mcp_rpc(
    rpc: JsonRpcRequest,
    *,
    tenant_id: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    if rpc.jsonrpc != "2.0":
        return _rpc_error(rpc.id, -32600, "Invalid JSON-RPC version; expected '2.0'")

    method = rpc.method.strip()
    params = rpc.params or {}

    if method == "initialize":
        return _rpc_result(
            rpc.id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "serverInfo": {"name": "agenticorg-mcp-streamable", "version": "4.8.0"},
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                },
            },
        )

    if method == "notifications/initialized":
        return _rpc_result(rpc.id, {"acknowledged": True})

    if method == "tools/list":
        exposed = _mcp_exposed_tools()
        tools_payload = [
            {
                "name": name,
                "description": desc or f"Execute {name} ({conn})",
                "inputSchema": {"type": "object", "additionalProperties": True},
            }
            for name, (conn, desc) in sorted(exposed.items())
        ]
        return _rpc_result(rpc.id, {"tools": tools_payload})

    if method == "tools/call":
        tool_name = str(params.get("name") or "").strip()
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if not tool_name:
            return _rpc_error(rpc.id, -32602, "Missing required tool 'name'")

        exposed = _mcp_exposed_tools()
        match = exposed.get(tool_name)
        if match is None:
            return _rpc_error(rpc.id, -32601, f"Tool {tool_name!r} is not exposed on MCP Streamable HTTP")
        connector_name, _ = match
        out = await dispatch_builtin_connector_tool(
            connector_name,
            tool_name,
            arguments,
            tenant_id=tenant_id,
            company_id=None,
            domain=None,
        )
        is_error = isinstance(out, dict) and bool(out.get("error"))
        return _rpc_result(
            rpc.id,
            {
                "content": [{"type": "text", "text": json.dumps(out, default=str)}],
                "isError": is_error,
            },
        )

    if method == "resources/list":
        return _rpc_result(
            rpc.id,
            {
                "resources": [
                    {
                        "uri": f"agenticorg://tenant/{tenant_id}/knowledge",
                        "name": "Governed Tenant Knowledge Base",
                        "mimeType": "application/json",
                    }
                ]
            },
        )

    if method == "prompts/list":
        return _rpc_result(
            rpc.id,
            {
                "prompts": [
                    {
                        "name": "enterprise_grounded_analysis",
                        "description": "Cite verified tenant Knowledge Base chunks and flag uncertainty explicitly.",
                        "arguments": [{"name": "question", "required": True}],
                    }
                ]
            },
        )

    return _rpc_error(rpc.id, -32601, f"Method not found: {method}")


@router.post("/mcp/stream")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="mcp.stream.execute",
    rate_limit="standard",
    idempotency="jsonrpc-request-id",
    audit_event="mcp.stream.rpc",
)
async def mcp_streamable_http(
    body: JsonRpcRequest,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
    user: dict[str, Any] = Depends(get_current_user),
) -> Any:
    """Spec-compliant JSON-RPC 2.0 MCP Streamable HTTP endpoint supporting JSON and SSE responses."""
    if not getattr(settings, "mcp_streamable_http_enabled", False):
        raise HTTPException(
            404,
            detail={
                "error": "mcp_streamable_http_disabled",
                "message": "MCP Streamable HTTP is off (AGENTICORG_MCP_STREAMABLE_HTTP_ENABLED=false).",
            },
        )
    # Validate tenant UUID format fail-closed
    uuid.UUID(tenant_id)
    session_hdr = request.headers.get("Mcp-Session-Id") or f"mcp_{uuid.uuid4().hex[:20]}"

    accept = (request.headers.get("accept") or "").lower()
    if "text/event-stream" in accept:

        async def _sse_gen() -> AsyncIterator[str]:
            task = asyncio.create_task(_handle_mcp_rpc(body, tenant_id=tenant_id, user=user))
            try:
                while not task.done():
                    done, _ = await asyncio.wait({task}, timeout=_MCP_SSE_HEARTBEAT_SECONDS)
                    if done:
                        break
                    if await request.is_disconnected():
                        task.cancel()
                        return
                    yield ": keepalive\n\n"
                response_payload = await task
                yield f"event: message\ndata: {json.dumps(response_payload, separators=(',', ':'))}\n\n"
            except asyncio.CancelledError:
                if not task.done():
                    task.cancel()
                raise
            finally:
                if not task.done():
                    task.cancel()

        return StreamingResponse(
            _sse_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "Mcp-Session-Id": session_hdr,
            },
        )

    response_payload = await _handle_mcp_rpc(body, tenant_id=tenant_id, user=user)
    return JSONResponse(content=response_payload, headers={"Mcp-Session-Id": session_hdr})
