"""MCP (Model Context Protocol) server endpoint.

Exposes AgenticOrg agents as MCP tools that ChatGPT, Claude, and other
AI interfaces can call. Each agent type becomes a callable tool with
typed input schema.

MCP flow:
1. Client fetches tool list via GET /mcp/tools
2. Client calls a tool via POST /mcp/call with tool name + arguments
3. Server executes the agent via LangGraph and returns the result

Authentication: Grantex grant token in Authorization header.
"""

from __future__ import annotations

import uuid as _uuid
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from api.deps import get_current_tenant
from api.route_metadata import route_meta
from core.database import get_tenant_session
from core.insights.context import entrypoint as insights_entrypoint
from core.spend import context as spend_context

router = APIRouter(prefix="/mcp", tags=["MCP"])
_log = structlog.get_logger()


# ── Tool List — Discovery ──────────────────────────────────────────────────

@router.get("/tools")
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:mcp.tool_discovery.read",
    rate_limit="mcp-discovery",
    idempotency="read-only",
    audit_event="none-public-mcp-tool-discovery",
    public_reason="public-tool-discovery-no-tenant-data",
)
async def list_tools():
    """List all available MCP tools (one per agent type).

    Each tool has a name, description, and input schema that MCP clients
    (ChatGPT, Claude) use to understand what they can call.
    """
    from api.v1.agents import _AGENT_TYPE_DEFAULT_TOOLS
    from core.commerce.discovery_gate import iter_public_discovery_agent_tools

    tools = []
    for agent_type, default_tools in iter_public_discovery_agent_tools(_AGENT_TYPE_DEFAULT_TOOLS):
        domain = _get_domain(agent_type)
        tools.append({
            "name": f"agenticorg_{agent_type}",
            "description": (
                f"Run the {agent_type.replace('_', ' ').title()} agent "
                f"({domain} domain, {len(default_tools)} tools). "
                f"Processes tasks with AI reasoning, tool calls, and HITL governance."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "The action to perform (e.g., 'process', 'analyze', 'validate')",
                        "default": "process",
                    },
                    "inputs": {
                        "type": "object",
                        "description": "Task-specific input data (e.g., invoice details, employee data)",
                    },
                    "context": {
                        "type": "object",
                        "description": "Additional context (e.g., org settings, thresholds)",
                    },
                    "company_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Company whose agents and connector credentials may be used",
                    },
                },
                "required": ["inputs", "company_id"],
            },
        })
    return {"tools": tools}


# ── Tool Call — Execution ──────────────────────────────────────────────────

class MCPCallRequest(BaseModel):
    name: str = ""  # e.g., "agenticorg_ap_processor"
    tool: str = ""  # MCP spec alias for name
    arguments: dict[str, Any] = {}
    company_id: str = ""

    def model_post_init(self, __context: Any) -> None:
        # Accept either 'name' or 'tool' — MCP spec uses 'tool'
        if self.tool and not self.name:
            self.name = self.tool
        elif self.name and not self.tool:
            self.tool = self.name


@router.post("/call")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="mcp.external_agent_execution.sensitive.write",
    rate_limit="mcp-tool-call",
    idempotency="not_idempotent-executes-agent-tool",
    audit_event="mcp.call",
)
async def call_tool(
    body: MCPCallRequest,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
):
    """Execute an MCP tool call.

    The tool name maps to an agent type (strip the "agenticorg_" prefix).
    Arguments are passed as the task input.
    """
    from core.runs.durable_runs import execute_hybrid_run, hybrid_runs_active

    if hybrid_runs_active(request):
        return await execute_hybrid_run(
            request,
            tenant_id=tenant_id,
            run_kind="mcp",
            target_id=body.name or body.tool,
            queue_name="agents-interactive",
            request_payload={"tool": body.name or body.tool},
            runner=lambda: call_tool(body, request, tenant_id),
        )
    # Validate that name or tool was provided
    if not body.name:
        raise HTTPException(400, "Either 'name' or 'tool' field is required")

    # Unknown-tool contract (see docs/mcp-product-model.md). We return a
    # 404 with a structured body so MCP clients can programmatically
    # distinguish "typo" from "server error" and guide users toward the
    # supported discovery path.
    _unknown_payload = {
        "error": "unknown_tool",
        "name": body.name,
        "supported_prefix": "agenticorg_",
        "hint": "Call GET /api/v1/mcp/tools for the current catalog",
    }

    if not body.name.startswith("agenticorg_"):
        raise HTTPException(status_code=404, detail=_unknown_payload)

    agent_type = body.name.removeprefix("agenticorg_")

    from api.v1.agents import _AGENT_TYPE_DEFAULT_TOOLS

    if agent_type not in _AGENT_TYPE_DEFAULT_TOOLS:
        raise HTTPException(status_code=404, detail=_unknown_payload)

    # Load agent prompt and validate tools exist
    system_prompt = _load_agent_prompt(agent_type)
    tools = _AGENT_TYPE_DEFAULT_TOOLS[agent_type]
    if not tools:
        raise HTTPException(
            400,
            f"No tools configured for agent type '{agent_type}'. "
            "Check _AGENT_TYPE_DEFAULT_TOOLS configuration.",
        )
    grant_token = getattr(request.state, "grant_token", "")
    from api.v1.agents import _require_company_for_tenant

    requested_company_id = body.company_id or str(body.arguments.get("company_id") or "")
    company_uuid = await _require_company_for_tenant(tenant_id, requested_company_id)

    # Build connector config (Ramesh/Uday 2026-04-28). Previously MCP
    # only checked `request.state.connector_config`, but no middleware
    # ever sets it — so connector tool calls hit empty auth. Same
    # defect class as the original /agents/{id}/run sibling: resolve
    # via the canonical helper so MCP picks up real creds the same
    # way the explicit /run route does.
    connector_config: dict[str, Any] | None = None
    try:
        from api.v1.agents import (
            _assert_connectors_ready_for_dispatch,
            _load_connector_configs_for_agent,
            _resolve_agent_connector_ids_for_type,
        )

        connector_ids = await _resolve_agent_connector_ids_for_type(
            tenant_id=tenant_id,
            agent_type=agent_type,
            company_id=company_uuid,
        )
        if connector_ids:
            tid = _uuid.UUID(tenant_id)
            async with get_tenant_session(tid, company_uuid) as session:
                await _assert_connectors_ready_for_dispatch(
                    session,
                    tid,
                    connector_ids,
                    company_uuid,
                )
        connector_config = await _load_connector_configs_for_agent(
            tenant_id=tenant_id,
            connector_ids=connector_ids,
            company_id=company_uuid,
        )
    except (RuntimeError, TypeError, ValueError) as exc:
        _log.warning("mcp_connector_resolve_failed", agent_type=agent_type)
        return {
            "content": [
                {
                    "type": "text",
                    "text": "Connector configuration unavailable. Review agent configuration and retry.",
                }
            ],
            "isError": True,
            "error": type(exc).__name__,
        }

    # Execute via LangGraph
    from api.v1.agents import _resolve_run_grant_for_type
    from core.langgraph.runner import run_agent as langgraph_run

    # PRD F-1: the caller's grant, else the grant of the agent this type runs
    # as; checked per tool call in the tenant's enforcement mode.
    run_grant = await _resolve_run_grant_for_type(
        tenant_id=tenant_id,
        agent_type=agent_type,
        company_id=company_uuid,
        caller_token=grant_token,
        caller_agent_id=str(getattr(request.state, "agent_id", "") or ""),
        runtime="mcp",
    )

    try:
        with spend_context.scope(application="mcp"), insights_entrypoint("mcp"):
            result = await langgraph_run(
                agent_id=f"mcp_{_uuid.uuid4().hex[:12]}",
                agent_type=agent_type,
                domain=_get_domain(agent_type),
                tenant_id=tenant_id,
                system_prompt=system_prompt,
                authorized_tools=tools,
                task_input={
                    "action": body.arguments.get("action", "process"),
                    "inputs": body.arguments.get("inputs", body.arguments),
                    "context": body.arguments.get("context", {}),
                },
                grant_token=grant_token,
                run_grant=run_grant,
                connector_config=connector_config,
                company_id=str(company_uuid),
            )
    except (KeyError, RuntimeError, TypeError, ValueError) as exc:
        _log.error("mcp_call_failed", tool=body.name, error=str(exc))
        return {
            "content": [{"type": "text", "text": "Agent execution failed. Check logs for details."}],
            "isError": True,
        }

    _log.info("mcp_call_completed", tool=body.name, status=result.get("status"))

    # Format as MCP response
    output = result.get("output", {})
    confidence = result.get("confidence", 0.0)
    status = result.get("status", "completed")

    if status == "failed":
        return {
            "content": [{"type": "text", "text": "Agent task failed. Review configuration and retry."}],
            "isError": True,
        }

    # Build human-readable text from structured output
    import json

    text_parts = [f"Agent: {agent_type.replace('_', ' ').title()}"]
    text_parts.append(f"Status: {status}")
    text_parts.append(f"Confidence: {confidence:.0%}")
    if output:
        text_parts.append(f"Result: {json.dumps(output, indent=2, default=str)}")

    hitl_trigger = result.get("hitl_trigger", "")
    if hitl_trigger:
        text_parts.append(f"\nHITL Triggered: {hitl_trigger}")
        text_parts.append("A human reviewer needs to approve this action.")

    return {
        "content": [{"type": "text", "text": "\n".join(text_parts)}],
        "isError": False,
    }


# ── Helpers ─────────────────────────────────────────────────────────────────

# enterprise-gate: process-local-ok reason=static-agent-domain-routing-map
_DOMAIN_MAP = {
    "commerce_sales_agent": "commerce",
    "ap_processor": "finance", "ar_collections": "finance", "recon_agent": "finance",
    "tax_compliance": "finance", "close_agent": "finance", "fpa_agent": "finance",
    "treasury": "finance", "expense_manager": "finance", "rev_rec": "finance", "fixed_assets": "finance",
    "talent_acquisition": "hr", "onboarding_agent": "hr", "payroll_engine": "hr",
    "performance_coach": "hr", "ld_coordinator": "hr", "offboarding_agent": "hr",
    "content_factory": "marketing", "campaign_pilot": "marketing",
    "seo_strategist": "marketing", "crm_intelligence": "marketing", "brand_monitor": "marketing",
    "email_marketing": "marketing", "social_media": "marketing", "abm": "marketing", "competitive_intel": "marketing",
    "support_triage": "ops", "vendor_manager": "ops", "contract_intelligence": "ops",
    "compliance_guard": "ops", "it_operations": "ops",
    "legal_ops": "backoffice", "risk_sentinel": "backoffice", "facilities_agent": "backoffice",
    "email_agent": "comms", "notification_agent": "comms", "chat_agent": "comms",
}


def _get_domain(agent_type: str) -> str:
    return _DOMAIN_MAP.get(agent_type, "ops")


def _load_agent_prompt(agent_type: str) -> str:
    try:
        import importlib

        mod = importlib.import_module(f"core.langgraph.agents.{agent_type}")
        load_fn = getattr(mod, "load_prompt", None) or getattr(mod, "load_ap_processor_prompt", None)
        if load_fn:
            return load_fn()
    except (ImportError, AttributeError):
        pass
    return f"You are a {agent_type.replace('_', ' ')} agent. Process the task and return JSON."
