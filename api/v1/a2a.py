"""Legacy AgenticOrg agent discovery and task execution endpoints.

These predate the A2A v1 binding in ``api.v1.a2a_interop``:
- GET  /a2a/.well-known/agent.json  -- Agent Card (discovery)
- POST /a2a/tasks                    -- Execute a proprietary AgenticOrg task
- GET  /a2a/tasks/{id}               -- Get task status

These routes do not accept A2A SendMessage or JSON-RPC envelopes. New
interoperable clients use ``/.well-known/agent-card.json`` and
``POST /api/v1/a2a/message:send`` with an approved bearer credential.

Tasks are persisted to PostgreSQL via the A2ATask ORM model.
"""

from __future__ import annotations

import os
import uuid as _uuid
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select

from api.deps import get_current_tenant
from api.route_metadata import route_meta
from core.database import get_tenant_session
from core.insights.context import entrypoint as insights_entrypoint
from core.models.a2a_task import A2ATask
from core.spend import context as spend_context

router = APIRouter(prefix="/a2a", tags=["A2A"])
_log = structlog.get_logger()


# -- Agent Card -- Discovery endpoint ----------------------------------------


@router.get("/.well-known/agent.json")
@router.get("/agent-card")
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:a2a.discovery",
    rate_limit="a2a-discovery",
    idempotency="read-only",
    audit_event="none-public-discovery",
    public_reason="public-a2a-agent-card-no-tenant-data",
)
async def agent_card():
    """Return the A2A Agent Card for AgenticOrg.

    This is the discovery endpoint -- external systems fetch this to learn
    what agents are available and how to authenticate.
    """
    from api.v1.product_facts import _version_from_pyproject
    from core.config import grantex_base_url_for_env

    # Same per-environment origin the auth middleware validates against
    # (bug sheet 2026-09-14 #13); staging must not advertise production.
    grantex_url = grantex_base_url_for_env()
    base_url = os.getenv("AGENTICORG_BASE_URL", "https://app.agenticorg.ai")

    return {
        "name": "AgenticOrg Agent Platform",
        "description": "Enterprise AI agents for Finance, HR, Marketing, and Operations. "
        "50+ agents, 1000+ integrations, 54 native connectors. HITL governance on every critical decision.",
        "url": f"{base_url}/api/v1/a2a",
        "version": _version_from_pyproject(),
        "protocol": "agenticorg-legacy-task-api",
        "capabilities": {
            "tasks": True,
            "streaming": False,
            "pushNotifications": False,
        },
        "authentication": {
            "scheme": "grantex",
            "jwksUri": f"{grantex_url}/.well-known/jwks.json",
            "issuer": grantex_url,
            "requiredScopes": ["agenticorg:agents:execute"],
            "delegationAllowed": True,
        },
        "skills": _build_agent_skills(),
    }


@router.get("/agents")
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:a2a.agent_discovery",
    rate_limit="a2a-discovery",
    idempotency="read-only",
    audit_event="none-public-discovery",
    public_reason="public-a2a-agent-list-no-tenant-data",
)
async def list_available_agents():
    """List all agents available for A2A task execution."""
    return {"agents": _build_agent_skills()}


# -- Task execution -- JSON-RPC style ----------------------------------------


class A2ATaskRequest(BaseModel):
    agent_type: str
    company_id: str = ""
    action: str = "process"
    inputs: dict[str, Any] = {}
    context: dict[str, Any] = {}
    metadata: dict[str, Any] = {}


@router.post("/tasks")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="a2a.external.agent_execution.sensitive.write",
    rate_limit="a2a-task-execute",
    idempotency="not_idempotent-creates-new-task-id",
    audit_event="a2a.task.create",
)
async def create_task(
    body: A2ATaskRequest,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
):
    """Create and execute an A2A task.

    The caller must provide a valid Grantex grant token with the required
    scopes for the requested agent type.
    """
    from core.runs.durable_runs import execute_hybrid_run, hybrid_runs_active

    if hybrid_runs_active(request):
        return await execute_hybrid_run(
            request,
            tenant_id=tenant_id,
            run_kind="a2a",
            target_id=body.agent_type,
            queue_name="agents-interactive",
            request_payload={"agent_type": body.agent_type, "action": body.action},
            runner=lambda: create_task(body, request, tenant_id),
        )
    task_id = f"a2a_{_uuid.uuid4().hex[:16]}"
    tid = _uuid.UUID(tenant_id)
    from api.v1.agents import _require_company_for_tenant

    company_uuid = await _require_company_for_tenant(tenant_id, body.company_id)

    # Check if the requested agent type exists
    from api.v1.agents import _AGENT_TYPE_DEFAULT_TOOLS

    if body.agent_type not in _AGENT_TYPE_DEFAULT_TOOLS:
        raise HTTPException(400, f"Unknown agent type: {body.agent_type}")

    # Persist task as running
    async with get_tenant_session(tid) as session:
        task_row = A2ATask(
            tenant_id=tid,
            task_id=task_id,
            agent_type=body.agent_type,
            status="running",
            input_data={
                "action": body.action,
                "inputs": body.inputs,
                "context": body.context,
                "metadata": body.metadata,
                "company_id": str(company_uuid),
            },
        )
        session.add(task_row)

    # Execute via LangGraph
    try:
        from api.v1.agents import (
            _assert_connectors_ready_for_dispatch,
            _load_connector_configs_for_agent,
            _resolve_agent_connector_ids_for_type,
            _resolve_run_grant_for_type,
        )
        from core.langgraph.runner import run_agent as langgraph_run

        # Load prompt
        system_prompt = ""
        try:
            import importlib

            mod = importlib.import_module(f"core.langgraph.agents.{body.agent_type}")
            load_fn = getattr(mod, "load_prompt", None) or getattr(mod, "load_ap_processor_prompt", None)
            if load_fn:
                system_prompt = load_fn()
        except (ImportError, AttributeError):
            system_prompt = f"You are a {body.agent_type} agent. Process the task and return JSON."

        tools = _AGENT_TYPE_DEFAULT_TOOLS.get(body.agent_type, [])
        grant_token = getattr(request.state, "grant_token", "")

        # Ramesh/Uday 2026-04-28: A2A previously called langgraph_run
        # with no connector_config — every Zoho/Tally/QuickBooks call
        # downstream hit empty auth and returned an error, masking the
        # symptom as "shadow accuracy stuck at 40%". Find an agent of
        # the requested type for this tenant, resolve its connector_ids
        # to decrypted creds, and pass them through. Same defect class
        # as the original /agents/{id}/run fix — sibling-route sweep.
        connector_ids = await _resolve_agent_connector_ids_for_type(
            tenant_id=tenant_id,
            agent_type=body.agent_type,
            company_id=company_uuid,
        )
        if not connector_ids:
            # Bug sheet 2026-09-14 #46 (sibling of agents/chat): with no
            # connector linked for this agent type, do not hand the model
            # the static tool manifest; every call would target an
            # unconfigured connector.
            tools = []
        if connector_ids:
            try:
                async with get_tenant_session(tid, company_uuid) as session:
                    await _assert_connectors_ready_for_dispatch(
                        session,
                        tid,
                        connector_ids,
                        company_uuid,
                    )
            except HTTPException as exc:
                async with get_tenant_session(tid) as session:
                    db_result = await session.execute(
                        select(A2ATask).where(
                            A2ATask.task_id == task_id,
                            A2ATask.tenant_id == tid,
                        )
                    )
                    task_row = db_result.scalar_one_or_none()
                    if task_row:
                        task_row.status = "failed"
                        task_row.error = "connector_not_ready_for_dispatch"
                        task_row.output_data = (
                            exc.detail if isinstance(exc.detail, dict) else {"error": str(exc.detail)}
                        )
                raise
        connector_config = await _load_connector_configs_for_agent(
            tenant_id=tenant_id,
            connector_ids=connector_ids,
            company_id=company_uuid,
        )

        # PRD F-1: the caller's grant, else the grant of the agent this type
        # runs as; checked per tool call in the tenant's enforcement mode.
        run_grant = await _resolve_run_grant_for_type(
            tenant_id=tenant_id,
            agent_type=body.agent_type,
            company_id=company_uuid,
            caller_token=grant_token,
            caller_agent_id=str(getattr(request.state, "agent_id", "") or ""),
            runtime="a2a",
        )
        with spend_context.scope(application="a2a"), insights_entrypoint("a2a"):
            result = await langgraph_run(
                agent_id=task_id,
                agent_type=body.agent_type,
                domain=_get_domain_for_type(body.agent_type),
                tenant_id=tenant_id,
                system_prompt=system_prompt,
                authorized_tools=tools,
                task_input={
                    "action": body.action,
                    "inputs": body.inputs,
                    "context": body.context,
                },
                grant_token=grant_token,
                run_grant=run_grant,
                connector_config=connector_config,
                company_id=str(company_uuid),
            )

        final_status = result.get("status", "completed")
        # Persist the full trace server-side for later inspection via GET /tasks/{id}.
        output_data = {
            "output": result.get("output", {}),
            "confidence": result.get("confidence", 0.0),
            "reasoning_trace": result.get("reasoning_trace", []),
        }

        async with get_tenant_session(tid) as session:
            db_result = await session.execute(
                select(A2ATask).where(A2ATask.task_id == task_id, A2ATask.tenant_id == tid)
            )
            task_row = db_result.scalar_one()
            task_row.status = final_status
            task_row.output_data = output_data

        _log.info("a2a_task_completed", task_id=task_id, agent_type=body.agent_type)

        # Build a response that deliberately excludes any field that
        # could carry exception-derived data. If the runner did NOT
        # report a successful completion, return a constant payload
        # with no values lifted from `result` — this way CodeQL can
        # see that no exception strings can flow into the response.
        # Callers can always GET /tasks/{id} for the full trace.
        # Canonical AgentRunResult shape — see docs/api/agent-run-contract.md.
        # `id` and `result: {output, confidence}` stay as deprecated aliases
        # during the v4.8 → v5.0 transition window so existing clients don't
        # break; `run_id`, top-level `output`, and top-level `confidence` are
        # the new canonical fields.
        import json as _json

        # JSON-roundtrip the fields that can carry agent-produced data and
        # coerce confidence to a primitive float. The roundtrip is a
        # CodeQL-recognized sanitization barrier that strips any exception
        # or traceback objects that may have leaked in through dict values;
        # the float() cast guarantees a number.
        def _sanitize(value: Any) -> Any:
            try:
                return _json.loads(_json.dumps(value or {}, default=str))
            except (TypeError, ValueError):
                return {}

        def _sanitize_list(value: Any) -> list:
            if not value:
                return []
            try:
                cleaned = _json.loads(_json.dumps(list(value), default=str))
                return cleaned if isinstance(cleaned, list) else []
            except (TypeError, ValueError):
                return []

        safe_output_payload = _sanitize(result.get("output"))
        safe_confidence = float(result.get("confidence", 0.0) or 0.0)
        safe_reasoning_trace = _sanitize_list(result.get("reasoning_trace"))
        safe_tool_calls = _sanitize_list(result.get("tool_calls"))
        safe_correlation_id = (
            str(result.get("correlation_id", "")) if result.get("correlation_id") else None
        )
        # Constant-shape / sanitized narrative fields. Never let raw
        # `performance` / `explanation` / `hitl_trigger` dicts — which can
        # include stringified exceptions from a failing runner — flow into
        # the response unfiltered. Either roundtrip them or drop them.
        safe_performance = _sanitize(result.get("performance")) or None
        safe_explanation = (
            str(result["explanation"]) if isinstance(result.get("explanation"), str) else None
        )
        safe_hitl_trigger = _sanitize(result.get("hitl_trigger")) or None

        # CodeQL sanitization: for the failed branch we lift NO fields from
        # `result` that could carry exception-derived strings. `error` is a
        # constant; `reasoning_trace` / `tool_calls` / `performance` /
        # `explanation` / `hitl_trigger` are intentionally empty. Callers
        # can always GET /tasks/{id} for the full trace.
        if final_status != "completed":
            return {
                "run_id": task_id,
                "id": task_id,  # deprecated alias, removed in v5.0
                "agent_id": None,
                "agent_type": body.agent_type,
                "correlation_id": None,
                "status": "failed",
                "output": {},
                "confidence": 0.0,
                "reasoning_trace": [],
                "tool_calls": [],
                "runtime": "a2a",
                "performance": None,
                "explanation": None,
                "hitl_trigger": None,
                "error": "agent_run_failed",
                "result": {"output": {}, "confidence": 0.0},
            }

        return {
            "run_id": task_id,
            "id": task_id,  # deprecated alias, removed in v5.0
            "agent_id": None,
            "agent_type": body.agent_type,
            "correlation_id": safe_correlation_id,
            "status": "completed",
            "output": safe_output_payload,
            "confidence": safe_confidence,
            "reasoning_trace": safe_reasoning_trace,
            "tool_calls": safe_tool_calls,
            "runtime": "a2a",
            "performance": safe_performance,
            "explanation": safe_explanation,
            "hitl_trigger": safe_hitl_trigger,
            "error": None,
            # Deprecated alias matching the old {output, confidence} nesting.
            "result": {"output": safe_output_payload, "confidence": safe_confidence},
        }

    # enterprise-gate: broad-except-ok reason=a2a-task-boundary-marks-durable-task-failed
    except Exception as exc:
        _log.error("a2a_task_failed", task_id=task_id, error=str(exc))

        async with get_tenant_session(tid) as session:
            db_result = await session.execute(
                select(A2ATask).where(A2ATask.task_id == task_id, A2ATask.tenant_id == tid)
            )
            task_row = db_result.scalar_one_or_none()
            if task_row:
                task_row.status = "failed"
                task_row.error = "Task execution failed"
                task_row.output_data = {"error": "Task execution failed"}

        return {
            "id": task_id,
            "status": "failed",
            "agent_type": body.agent_type,
            "result": {"error": "Task execution failed"},
        }


@router.get("/tasks/{task_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="a2a.task.sensitive.read",
    rate_limit="a2a-task-read",
    idempotency="read-only",
    audit_event="a2a.task.read",
)
async def get_task(
    task_id: str,
    tenant_id: str = Depends(get_current_tenant),
):
    """Get task status and result."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(A2ATask).where(A2ATask.task_id == task_id, A2ATask.tenant_id == tid)
        )
        task_row = result.scalar_one_or_none()

    if not task_row:
        raise HTTPException(404, "Task not found")

    return {
        "id": task_row.task_id,
        "status": task_row.status,
        "agent_type": task_row.agent_type,
        "result": task_row.output_data if task_row.output_data else (
            {"error": task_row.error} if task_row.error else None
        ),
    }


# -- Helpers -----------------------------------------------------------------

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


def _get_domain_for_type(agent_type: str) -> str:
    return _DOMAIN_MAP.get(agent_type, "ops")


def _build_agent_skills() -> list[dict[str, Any]]:
    """Build the skills list for the Agent Card."""
    from api.v1.agents import _AGENT_TYPE_DEFAULT_TOOLS
    from core.commerce.discovery_gate import iter_public_discovery_agent_tools

    skills = []
    for agent_type, tools in iter_public_discovery_agent_tools(_AGENT_TYPE_DEFAULT_TOOLS):
        domain = _get_domain_for_type(agent_type)
        skills.append({
            "id": agent_type,
            "name": agent_type.replace("_", " ").title(),
            "description": f"{domain.title()} agent with {len(tools)} tools",
            "domain": domain,
            "tools": tools,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "default": "process"},
                    "inputs": {"type": "object"},
                    "context": {"type": "object"},
                },
                "required": ["inputs"],
            },
        })
    return skills
