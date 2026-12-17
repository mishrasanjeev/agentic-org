"""Workflow endpoints."""

from __future__ import annotations

import asyncio
import functools
import uuid as _uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from api.deps import get_current_tenant, get_user_domains, require_tenant_admin
from api.route_metadata import route_meta
from auth.run_grants import (
    CALLER_GRANT_KEY,
    NO_CALLER,
    CallerGrant,
    bind_caller_grant,
    caller_grant_from_request,
)
from core.config import settings
from core.database import get_tenant_session
from core.governance.operator_override import check as check_operator_override
from core.models.company import Company
from core.models.workflow import StepExecution, WorkflowDefinition, WorkflowRun
from core.ownership import Caller, caller_from_request, can_view_agent
from core.schemas.api import PaginatedResponse, WorkflowCreate, WorkflowRunTrigger
from core.workflows import graph as workflow_graph

router = APIRouter()
_log = structlog.get_logger()
PAUSED_WORKFLOW_STATUSES = {"waiting_hitl", "waiting_delay", "waiting_event"}
# How often a run held by an operator override re-checks the override.
TERMINAL_WORKFLOW_STATUSES = {"completed", "failed", "timed_out", "cancelled"}


# ── NL-to-Workflow schemas ──────────────────────────────────────────────────


class WorkflowGenerateRequest(BaseModel):
    """Request body for POST /workflows/generate."""

    description: str = Field(
        ...,
        min_length=5,
        max_length=2000,
        description="Plain English description of the workflow to generate",
    )
    deploy: bool = Field(
        default=False,
        description="If true, automatically create and activate the workflow",
    )


def _wf_to_dict(wf: WorkflowDefinition) -> dict:
    return {
        "id": str(wf.id),
        "company_id": str(wf.company_id) if getattr(wf, "company_id", None) else None,
        "name": wf.name,
        "version": wf.version,
        "description": wf.description,
        "domain": wf.domain,
        "trigger_type": wf.trigger_type,
        "trigger_config": wf.trigger_config,
        "is_active": wf.is_active,
        "created_at": wf.created_at.isoformat() if wf.created_at else None,
    }


def _step_error_payload(error: object) -> dict | None:
    if not error:
        return None
    if isinstance(error, dict):
        return error
    return {"message": str(error)}


def _step_error_message(error: object) -> str | None:
    payload = _step_error_payload(error)
    if not payload:
        return None
    message = payload.get("message") or payload.get("error")
    if message:
        return str(message)
    code = payload.get("code")
    return str(code) if code else None


def _step_error_code(error: object) -> str | None:
    payload = _step_error_payload(error)
    if not payload:
        return None
    code = payload.get("code") or payload.get("error")
    return str(code) if code else None


def _step_result_error(step_result: dict) -> dict | None:
    error = step_result.get("error")
    if not error:
        return None
    if isinstance(error, dict):
        return error
    return {"message": str(error)}


def _run_steps_completed(state: dict) -> int:
    raw = state.get("steps_completed")
    if isinstance(raw, int):
        return raw
    return len(state.get("step_results", {}))


def _run_steps_total(state: dict, fallback: int | None) -> int | None:
    raw = state.get("steps_total")
    if isinstance(raw, int):
        return raw
    return fallback


def _step_to_dict(step: StepExecution) -> dict:
    error_payload = _step_error_payload(step.error)
    return {
        "id": str(step.id),
        "step_id": step.step_id,
        "step_type": step.step_type,
        "agent_id": str(step.agent_id) if step.agent_id else None,
        "status": step.status,
        "input": step.input,
        "output": step.output,
        "confidence": float(step.confidence) if step.confidence is not None else None,
        "error": error_payload,
        "error_message": _step_error_message(error_payload),
        "error_code": _step_error_code(error_payload),
        "error_details": error_payload.get("details") if isinstance(error_payload, dict) else None,
        "retry_count": step.retry_count,
        "latency_ms": step.latency_ms,
        "started_at": step.started_at.isoformat() if step.started_at else None,
        "completed_at": step.completed_at.isoformat() if step.completed_at else None,
    }


def _run_to_dict(run: WorkflowRun, include_steps: bool = False) -> dict:
    d = {
        "run_id": str(run.id),
        "workflow_def_id": str(run.workflow_def_id),
        "company_id": str(run.company_id) if getattr(run, "company_id", None) else None,
        "status": run.status,
        "trigger_payload": run.trigger_payload,
        "context": run.context,
        "result": run.result,
        "error": run.error,
        "steps_total": run.steps_total,
        "steps_completed": run.steps_completed,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "created_at": run.created_at.isoformat() if run.created_at else None,
    }
    if include_steps:
        d["steps"] = [_step_to_dict(s) for s in (run.steps or [])]
    return d


def _parse_company_id(company_id: str | None) -> _uuid.UUID | None:
    if company_id in (None, ""):
        return None
    if isinstance(company_id, _uuid.UUID):
        return company_id
    if not isinstance(company_id, str):
        return None
    try:
        return _uuid.UUID(company_id)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, "Invalid company_id format") from exc


def _step_agent_id(step_def: dict) -> _uuid.UUID | None:
    raw_agent = step_def.get("agent_id")
    if not raw_agent:
        return None
    try:
        return _uuid.UUID(str(raw_agent))
    except (ValueError, TypeError):
        return None


def _definition_agent_ids(node: object) -> set[_uuid.UUID]:
    """Every well-formed ``agent_id`` referenced anywhere in a definition."""
    found: set[_uuid.UUID] = set()
    if isinstance(node, dict):
        parsed = _step_agent_id(node)
        if parsed is not None:
            found.add(parsed)
        for value in node.values():
            found |= _definition_agent_ids(value)
    elif isinstance(node, list):
        for value in node:
            found |= _definition_agent_ids(value)
    return found


async def _require_definition_agents_visible(session, tid: _uuid.UUID, definition: dict, caller: Caller) -> None:
    """403 when a definition references an agent the caller cannot view.

    Bug sheet 2026-09-14 row 30: a workflow must not become a way to run
    another user's personal agent. The run-time check in
    ``workflows.step_types`` still requires the run initiator to own it.
    """
    from core.models.agent import Agent

    agent_ids = _definition_agent_ids(definition)
    if not agent_ids:
        return
    agents = (
        (await session.execute(select(Agent).where(Agent.tenant_id == tid, Agent.id.in_(agent_ids)))).scalars().all()
    )
    if any(not can_view_agent(agent, caller) for agent in agents):
        raise HTTPException(403, "Workflow references an agent you do not have access to")


def _step_completed_at(step_status: str, existing: datetime | None) -> datetime | None:
    if step_status != "waiting_hitl" and step_status not in {
        "pending",
        "running",
        "waiting_delay",
        "waiting_event",
    }:
        return existing or datetime.now(UTC)
    if step_status in PAUSED_WORKFLOW_STATUSES or step_status in {"pending", "running"}:
        return None
    return existing


async def _upsert_step_execution(
    session,
    *,
    tenant_id: _uuid.UUID,
    workflow_run_id: _uuid.UUID,
    step_id: str,
    step_result: dict,
    step_def: dict,
) -> tuple[StepExecution, bool]:
    """Persist the latest engine result for a workflow step."""
    result = await session.execute(
        select(StepExecution).where(
            StepExecution.workflow_run_id == workflow_run_id,
            StepExecution.step_id == step_id,
        )
    )
    row = result.scalar_one_or_none()
    created = row is None
    now = datetime.now(UTC)
    step_status = str(step_result.get("status") or "completed")

    if row is None:
        row = StepExecution(
            tenant_id=tenant_id,
            workflow_run_id=workflow_run_id,
            step_id=step_id,
            step_type=step_def.get("type", "agent"),
            started_at=now,
        )
        session.add(row)

    row.step_type = step_def.get("type", row.step_type or "agent")
    row.agent_id = _step_agent_id(step_def)
    row.status = step_status
    row.input = step_result.get("input") or step_def.get("inputs") or step_def.get("params")
    row.output = step_result.get("output")
    row.confidence = step_result.get("confidence")
    row.error = _step_result_error(step_result)
    row.completed_at = (
        _step_completed_at(step_status, row.completed_at)
        if step_status != "waiting_hitl"
        else None
    )  # fmt: skip
    if row.started_at is None:
        row.started_at = now
    return row, created


# ── POST /workflows/generate ─────────────────────────────────────────────────
@router.post("/workflows/generate")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.generate",
    rate_limit="ai-generation",
    idempotency="not-idempotent-ai-generation-may-deploy",
    audit_event="workflows.generate",
)
async def generate_workflow_endpoint(
    body: WorkflowGenerateRequest,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
    _admin_check=require_tenant_admin,
):
    """Generate a workflow from a plain English description using LLM.

    Optionally deploys the workflow immediately if ``deploy`` is True.
    Returns the generated definition, deployment status, and workflow ID.
    """
    from core.workflow_generator import generate_workflow

    try:
        definition = await generate_workflow(body.description, tenant_id)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from None
    except ImportError as exc:
        _log.error("workflow_generation_import_error", error=str(exc))
        raise HTTPException(
            503,
            detail="Workflow generation is not available. LLM backend may not be configured.",
        ) from None
    # enterprise-gate: broad-except-ok reason=llm-generation-route-maps-provider-errors-to-http-failures
    except Exception as exc:
        error_msg = str(exc)
        if "API key" in error_msg or "authentication" in error_msg.lower():
            _log.error("workflow_generation_auth_error", error=error_msg[:200])
            raise HTTPException(
                503,
                detail="Workflow generation requires LLM configuration. Please ensure API keys are set.",
            ) from None
        _log.exception("workflow_generation_failed", description=body.description[:100])
        raise HTTPException(
            502,
            detail=f"Workflow generation failed: {type(exc).__name__}: {exc}",
        ) from None

    workflow_id: str | None = None
    deployed = False

    if body.deploy:
        tid = _uuid.UUID(tenant_id)
        async with get_tenant_session(tid) as session:
            await _require_definition_agents_visible(session, tid, definition, caller_from_request(request))
            wf = WorkflowDefinition(
                tenant_id=tid,
                company_id=None,
                name=definition.get("name", "Generated Workflow"),
                version=definition.get("version", "1.0"),
                description=definition.get("description", ""),
                domain=definition.get("domain", "ops"),
                definition=definition,
                trigger_type=definition.get("trigger_type", "manual"),
                trigger_config=definition.get("trigger_config", {}),
                is_active=True,
            )
            session.add(wf)
            await session.flush()
            workflow_id = str(wf.id)
            deployed = True

        _log.info(
            "workflow_generated_and_deployed",
            workflow_id=workflow_id,
            tenant_id=tenant_id,
        )

    return {
        "workflow": definition,
        "deployed": deployed,
        "workflow_id": workflow_id,
    }


# ── GET /workflows/templates ────────────────────────────────────────────────
class WorkflowValidateIn(BaseModel):
    model_config = {"extra": "forbid"}

    definition: dict[str, Any]


@router.post("/workflows/validate")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.write",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="workflows.validate",
)
async def validate_workflow(body: WorkflowValidateIn, tenant_id: str = Depends(get_current_tenant)) -> dict[str, Any]:
    """Whether a definition can be drawn and run, every problem in plain words, and the graph the console draws."""
    problems = workflow_graph.validate(body.definition)
    return {"valid": not problems, "errors": problems, "graph": workflow_graph.to_graph(body.definition)}


@router.get("/workflows/builder")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="workflows.builder.read",
)
async def workflow_builder_status(tenant_id: str = Depends(get_current_tenant)) -> dict[str, Any]:
    """Whether the visual builder is on; the console shows the builder and the stored-workflow graph only then."""
    return {"enabled": workflow_graph.enabled()}


def _require_workflow_domain_access(
    domain: str | None,
    user_domains: object,
    *,
    detail: str = "Workflow not found",
) -> None:
    """Fail closed (404) when a domain-scoped caller accesses a workflow outside their domains."""
    if not isinstance(user_domains, list):
        return
    if domain not in user_domains:
        raise HTTPException(404, detail)


@router.get("/workflows/{wf_id}/graph")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="workflows.graph.read",
)
async def workflow_graph_view(
    wf_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
) -> dict[str, Any]:
    """A stored workflow as the graph the console draws, with any problems its definition has."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        row = (
            await session.execute(
                select(WorkflowDefinition).where(WorkflowDefinition.id == wf_id, WorkflowDefinition.tenant_id == tid)
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(404, "Workflow not found")
        _require_workflow_domain_access(getattr(row, "domain", None), user_domains)
        definition = dict(row.definition or {})
    return {
        "workflow_id": str(wf_id),
        "enabled": workflow_graph.enabled(),
        "graph": workflow_graph.to_graph(definition),
        "errors": workflow_graph.validate(definition),
    }


@router.get("/workflows/templates")
@route_meta(
    auth_required=True,
    tenant_required=False,
    scope="workflows.templates.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="workflows.templates.list",
)
async def list_workflow_templates(domain: str | None = None):
    """Return the workflow-template catalog, optionally filtered by domain.

    Source of truth is `core/workflows/template_catalog.py`. Before
    PR-C3 (Enterprise Readiness Phase 7.2) this catalog was a
    hardcoded array in `ui/src/pages/Workflows.tsx`; the UI now fetches
    from here so adding / renaming a template no longer needs a UI
    code change and a deploy.
    """
    from core.workflows.template_catalog import list_templates

    items = list_templates(domain=domain)
    return {"items": items, "total": len(items)}


# ── GET /workflows ───────────────────────────────────────────────────────────
@router.get("/workflows", response_model=PaginatedResponse)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.sensitive.list",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="workflows.list",
)
async def list_workflows(
    page: int = 1,
    per_page: int = 20,
    company_id: str | None = None,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
):
    if page < 1:
        raise HTTPException(422, "page must be >= 1")
    per_page = min(max(per_page, 1), 100)
    tid = _uuid.UUID(tenant_id)
    company_uuid = _parse_company_id(company_id)
    async with get_tenant_session(tid) as session:
        count_q = select(func.count()).select_from(WorkflowDefinition).where(WorkflowDefinition.tenant_id == tid)

        query = select(WorkflowDefinition).where(WorkflowDefinition.tenant_id == tid)

        # RBAC domain filtering
        if user_domains is not None:
            query = query.where(WorkflowDefinition.domain.in_(user_domains))
            count_q = count_q.where(WorkflowDefinition.domain.in_(user_domains))
        if company_uuid is not None:
            query = query.where(WorkflowDefinition.company_id == company_uuid)
            count_q = count_q.where(WorkflowDefinition.company_id == company_uuid)

        total = (await session.execute(count_q)).scalar() or 0

        query = query.order_by(WorkflowDefinition.created_at.desc()).offset((page - 1) * per_page).limit(per_page)
        result = await session.execute(query)
        workflows = result.scalars().all()

    pages = max(1, (total + per_page - 1) // per_page)
    return PaginatedResponse(
        items=[_wf_to_dict(wf) for wf in workflows],
        total=total,
        page=page,
        per_page=per_page,
        pages=pages,
    )


# ── GET /workflows/{wf_id} ──────────────────────────────────────────────────
@router.get("/workflows/{wf_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.sensitive.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="workflows.read",
)
async def get_workflow(
    wf_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
):
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(WorkflowDefinition).where(WorkflowDefinition.id == wf_id, WorkflowDefinition.tenant_id == tid)
        )
        wf = result.scalar_one_or_none()
    if not wf:
        raise HTTPException(404, "Workflow not found")
    _require_workflow_domain_access(getattr(wf, "domain", None), user_domains)
    return _wf_to_dict(wf)


@router.get("/workflows/{wf_id}/runs", response_model=PaginatedResponse)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.runs.sensitive.list",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="workflows.runs.list",
)
async def list_workflow_runs(
    wf_id: UUID,
    page: int = 1,
    per_page: int = 5,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
):
    """List recent runs for a workflow definition."""

    if page < 1:
        raise HTTPException(422, "page must be >= 1")
    per_page = min(max(per_page, 1), 50)
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        wf_row = (
            await session.execute(
                select(WorkflowDefinition.id, WorkflowDefinition.domain).where(
                    WorkflowDefinition.id == wf_id,
                    WorkflowDefinition.tenant_id == tid,
                )
            )
        ).first()
        if wf_row is None:
            raise HTTPException(404, "Workflow not found")
        _require_workflow_domain_access(wf_row[1], user_domains)

        filters = (
            WorkflowRun.workflow_def_id == wf_id,
            WorkflowRun.tenant_id == tid,
        )
        total = (await session.execute(select(func.count()).select_from(WorkflowRun).where(*filters))).scalar() or 0
        result = await session.execute(
            select(WorkflowRun)
            .where(*filters)
            .order_by(WorkflowRun.created_at.desc())
            .offset((page - 1) * per_page)
            .limit(per_page)
        )
        runs = result.scalars().all()

    pages = max(1, (total + per_page - 1) // per_page)
    return PaginatedResponse(
        items=[_run_to_dict(run, include_steps=False) for run in runs],
        total=total,
        page=page,
        per_page=per_page,
        pages=pages,
    )


# ── POST /workflows ─────────────────────────────────────────────────────────
@router.post("/workflows", status_code=201)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.write",
    rate_limit="workflow-write",
    idempotency="not-idempotent-definition-create",
    audit_event="workflows.create",
)
async def create_workflow(
    body: WorkflowCreate,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
    _admin_check=require_tenant_admin,
):
    # Validate definition structure
    if not body.definition or not isinstance(body.definition.get("steps"), list):
        raise HTTPException(400, "Workflow definition must contain a 'steps' array")
    if len(body.definition["steps"]) == 0:
        raise HTTPException(400, "Workflow must have at least one step")
    # Visual builder: a definition that cannot be drawn and run is refused with every problem named.
    if workflow_graph.enabled():
        problems = workflow_graph.validate(body.definition)
        if problems:
            raise HTTPException(422, detail={"error": "workflow_definition", "errors": problems})

    tid = _uuid.UUID(tenant_id)
    company_uuid = _parse_company_id(body.company_id)

    # Inject replan_on_failure into the definition dict so the engine sees it
    definition = body.definition
    if body.replan_on_failure:
        definition = {**definition, "replan_on_failure": True}

    async with get_tenant_session(tid) as session:
        if company_uuid is not None:
            company_exists = await session.execute(
                select(Company.id).where(Company.id == company_uuid, Company.tenant_id == tid)
            )
            if company_exists.scalar_one_or_none() is None:
                raise HTTPException(404, "Company not found")

        await _require_definition_agents_visible(session, tid, definition, caller_from_request(request))

        wf = WorkflowDefinition(
            tenant_id=tid,
            company_id=company_uuid,
            name=body.name,
            version=body.version,
            description=body.description,
            domain=body.domain,
            definition=definition,
            trigger_type=body.trigger_type,
            trigger_config=body.trigger_config,
            is_active=True,
        )
        session.add(wf)
        await session.flush()

    return {
        "workflow_id": str(wf.id),
        "company_id": str(wf.company_id) if wf.company_id else None,
        "name": wf.name,
        "version": wf.version,
    }


# ── DELETE /workflows/{wf_id} ────────────────────────────────────────────────
@router.delete("/workflows/{wf_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.write",
    rate_limit="workflow-write",
    idempotency="idempotent-soft-delete",
    audit_event="workflows.delete",
)
async def delete_workflow(
    wf_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    _admin_check=require_tenant_admin,
):
    """Soft-delete a workflow by setting is_active=False."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(WorkflowDefinition).where(
                WorkflowDefinition.id == wf_id,
                WorkflowDefinition.tenant_id == tid,
            )
        )
        wf = result.scalar_one_or_none()
        if not wf:
            raise HTTPException(404, "Workflow not found")
        _require_workflow_domain_access(getattr(wf, "domain", None), user_domains)
        wf.is_active = False
        await session.commit()
    return {"status": "deleted", "workflow_id": str(wf_id)}


# ── Background workflow execution ──────────────────────────────────────────


def _bound_to_run_caller(
    execute: Callable[[_uuid.UUID, _uuid.UUID, dict, dict | None, CallerGrant], Awaitable[None]],
) -> Callable[..., Awaitable[None]]:
    """Run the background execution bound to the caller grant it is given.

    PRD F-1: ``caller`` is the Grantex token the run was started with, if
    any. It is held in memory for this execution only; the run's state
    records the binding, so a later resume without it refuses tool calls.
    """

    @functools.wraps(execute)
    async def _bound(
        tenant_id: _uuid.UUID,
        run_id: _uuid.UUID,
        definition: dict,
        trigger_payload: dict | None,
        caller: CallerGrant = NO_CALLER,
        **kwargs: Any,
    ) -> None:
        with bind_caller_grant(caller):
            await execute(tenant_id, run_id, definition, trigger_payload, caller, **kwargs)

    return _bound


@_bound_to_run_caller
async def _execute_workflow_bg(
    tenant_id: _uuid.UUID,
    run_id: _uuid.UUID,
    definition: dict,
    trigger_payload: dict | None,
    caller: CallerGrant = NO_CALLER,
    workflow_id: str | None = None,
) -> None:
    """Execute workflow steps in background and sync each result to the DB."""
    from core.models.agent import Agent
    from core.models.hitl import HITLQueue
    from core.ownership import AGENT_VISIBILITY_TENANT, shared_agents_only_clause
    from workflows.engine import WorkflowEngine
    from workflows.run_sync import hitl_agent_push_scope, workflow_run_initiator
    from workflows.state_store import WorkflowStateStore

    state_store = WorkflowStateStore()
    await state_store.init(tenant_id=tenant_id)
    engine = WorkflowEngine(state_store)

    try:
        engine_run_id = await engine.start_run(
            definition,
            trigger_payload,
            tenant_id=str(tenant_id),
            workflow_run_id=str(run_id),
            caller_grant=caller.marker(),
            workflow_id=workflow_id,
        )

        # Persist engine_run_id so HITL resume can find it later
        async with get_tenant_session(tenant_id) as session:
            db_run = (await session.execute(select(WorkflowRun).where(WorkflowRun.id == run_id))).scalar_one()
            db_run.context = {**(db_run.context or {}), "_engine_run_id": engine_run_id}

        steps_def = {s["id"]: s for s in definition.get("steps", [])}

        while True:
            step_result = await engine.execute_next(engine_run_id)
            if isinstance(step_result, dict) and step_result.get("halted"):
                # An operator override holds the run. The retry is queued as a
                # worker task so a restart of this process cannot strand the
                # run; the durable status stays ``running`` until the override
                # is released or the run is cancelled.
                from workflows.run_sync import record_halt_retry, schedule_halted_workflow_retry

                # Publishing reaches the broker synchronously (and retries its
                # connection when the broker is down), so it runs off the event loop.
                if await asyncio.to_thread(schedule_halted_workflow_retry, engine_run_id):
                    break
                # The queue is unavailable: record the pending retry on the run
                # (durable; the recovery sweep re-queues it if this process goes
                # away), then keep retrying here and offer it to the queue again
                # on every pass, until the override is released, the run is
                # cancelled or the queue takes the retry.
                await record_halt_retry(tenant_id, run_id, engine_run_id, owner="api")
                _log.warning("workflow_halt_retry_in_process", run_id=str(run_id))
                await asyncio.sleep(max(1, int(settings.operator_halt_retry_seconds)))
                continue

            state = await state_store.load(engine_run_id)
            if not state:
                break

            # ---- sync new step results to DB ----
            async with get_tenant_session(tenant_id) as session:
                db_run = (await session.execute(select(WorkflowRun).where(WorkflowRun.id == run_id))).scalar_one()

                for step_id, step_result in state.get("step_results", {}).items():
                    step_def = steps_def.get(step_id, {})
                    step_row, created = await _upsert_step_execution(
                        session,
                        tenant_id=tenant_id,
                        workflow_run_id=run_id,
                        step_id=step_id,
                        step_result=step_result,
                        step_def=step_def,
                    )
                    step_status = step_row.status

                    # Create HITLQueue entry for approval steps
                    if created and step_status == "waiting_hitl":
                        from core.push.sender import notify_approval_created as _push_approval_created
                        from workflows.run_sync import hitl_timeout_hours, schedule_hitl_timeout

                        timeout_h = hitl_timeout_hours(step_result, step_def)
                        hitl_expires_at = datetime.now(UTC) + timedelta(hours=timeout_h)
                        hitl_agent_id = step_row.agent_id
                        push_scope: dict = {}
                        if hitl_agent_id:
                            push_scope = await hitl_agent_push_scope(session, tenant_id, hitl_agent_id)
                        else:
                            # Fallback attachment never lands on a personal agent (row 30).
                            hitl_agent_id = (
                                await session.execute(
                                    select(Agent.id)
                                    .where(Agent.tenant_id == tenant_id, shared_agents_only_clause(Agent))
                                    .limit(1)
                                )
                            ).scalar_one_or_none()
                            push_scope = {"agent_visibility": AGENT_VISIBILITY_TENANT, "agent_owner_user_id": None}
                        if hitl_agent_id:
                            hitl_item = HITLQueue(
                                tenant_id=tenant_id,
                                workflow_run_id=run_id,
                                agent_id=hitl_agent_id,
                                title=f"Approval required: {step_def.get('title', step_id)}",
                                trigger_type="workflow_step",
                                priority=step_def.get("priority", "normal"),
                                requested_by_user_id=workflow_run_initiator(db_run),
                                assignee_role=step_result.get(
                                    "assignee_role",
                                    step_def.get("assignee_role", "admin"),
                                ),
                                decision_options=step_def.get(
                                    "decision_options",
                                    {"options": ["approve", "reject"]},
                                ),
                                context={
                                    "workflow_run_id": str(run_id),
                                    "step_id": step_id,
                                    "engine_run_id": engine_run_id,
                                },
                                expires_at=hitl_expires_at,
                            )
                            session.add(hitl_item)
                            # HITLQueue.id is a Python-side default applied at
                            # flush; push must not carry approval_id="None".
                            await session.flush()
                            await asyncio.to_thread(schedule_hitl_timeout, engine_run_id, step_id, hitl_expires_at)
                            await _push_approval_created(
                                str(tenant_id), item_id=str(hitl_item.id), action=step_id, **push_scope
                            )

                db_run.steps_completed = _run_steps_completed(state)
                db_run.steps_total = _run_steps_total(state, db_run.steps_total)
                # A concurrent cancel already finalised the DB row; an in-flight
                # engine checkpoint must never downgrade a terminal status.
                db_status_terminal = db_run.status in TERMINAL_WORKFLOW_STATUSES
                if not db_status_terminal:
                    db_run.status = state.get("status", "running")
                    if state.get("status") in TERMINAL_WORKFLOW_STATUSES:
                        db_run.completed_at = datetime.now(UTC)
                    if state.get("status") == "completed":
                        db_run.result = state.get("step_results")

            if db_status_terminal or state.get("status") in TERMINAL_WORKFLOW_STATUSES | PAUSED_WORKFLOW_STATUSES:
                break

    # enterprise-gate: broad-except-ok reason=background-workflow-boundary-marks-db-run-failed
    except Exception as exc:
        _log.error("workflow_bg_failed", run_id=str(run_id), error=str(exc))
        try:
            async with get_tenant_session(tenant_id) as session:
                db_run = (await session.execute(select(WorkflowRun).where(WorkflowRun.id == run_id))).scalar_one()
                if db_run.status not in TERMINAL_WORKFLOW_STATUSES:
                    db_run.status = "failed"
                    db_run.error = {"message": str(exc)}
                    db_run.completed_at = datetime.now(UTC)
        # enterprise-gate: broad-except-ok reason=background-error-handler-logs-secondary-db-failure
        except Exception as inner:
            _log.error("workflow_bg_error_handler_failed", error=str(inner))
    finally:
        await state_store.close()
        # ── A/B variant outcome tracking ───────────────────────────────
        # If this run was routed via a variant, increment the variant's
        # success/failure counters so the operator can pick a winner.
        # Only terminal runs count; a paused (HITL/wait) run is recorded
        # by the resume path once it actually finishes.
        try:
            from workflows.run_sync import record_ab_outcome_if_terminal

            async with get_tenant_session(tenant_id) as session:
                db_run = (
                    await session.execute(select(WorkflowRun).where(WorkflowRun.id == run_id))
                ).scalar_one_or_none()
                await record_ab_outcome_if_terminal(db_run)
        # enterprise-gate: broad-except-ok reason=ab-outcome-recording-is-best-effort-after-run-terminal
        except Exception:
            _log.debug("workflow_ab_record_outcome_skipped", run_id=str(run_id))


# ── POST /workflows/{wf_id}/run ─────────────────────────────────────────────
@router.post("/workflows/{wf_id}/run")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.run",
    rate_limit="workflow-execution",
    idempotency="not-idempotent-run-creation-requires-client-key",
    audit_event="workflows.run.create",
)
async def run_workflow(
    wf_id: UUID,
    background_tasks: BackgroundTasks,
    request: Request,
    body: WorkflowRunTrigger | None = None,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
):
    if body is None:
        body = WorkflowRunTrigger()
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        # Verify the workflow definition exists
        wf_result = await session.execute(
            select(WorkflowDefinition).where(
                WorkflowDefinition.id == wf_id,
                WorkflowDefinition.tenant_id == tid,
            )
        )
        wf = wf_result.scalar_one_or_none()
        if not wf:
            raise HTTPException(404, "Workflow definition not found")
        _require_workflow_domain_access(
            getattr(wf, "domain", None), user_domains, detail="Workflow definition not found"
        )
        if not wf.is_active:
            raise HTTPException(409, "Workflow definition is inactive")
        override = await check_operator_override(tenant_id, workflow_id=str(wf_id))
        if override.blocked:
            raise HTTPException(
                423,
                detail={
                    "error": "operator_override",
                    "message": override.reason,
                    "override": override.override.to_dict() if override.override else None,
                },
            )

        definition = wf.definition

        # BUG-18/19: Reject 0-step workflows at run time (defense in depth)
        steps = definition.get("steps") if isinstance(definition, dict) else None
        if not steps or not isinstance(steps, list) or len(steps) == 0:
            raise HTTPException(
                400,
                "Cannot run workflow with 0 steps. Add at least one step first.",
            )

        # ── A/B variant routing ────────────────────────────────────────
        # If variants exist for this workflow, deterministically pick one
        # by hashing (workflow_id, subject_id). The subject is the trigger
        # payload's `user_id` if present, else the tenant id, so the same
        # caller always sees the same variant within a campaign.
        variant_pick = None
        try:
            from core.workflow_ab import pick_variant

            subject = (body.payload or {}).get("user_id") or tenant_id
            # tenant_id binds the RLS context for workflow_variants.
            variant_pick = await pick_variant(wf.id, str(subject), tenant_id=tenant_id)
        # enterprise-gate: broad-except-ok reason=ab-variant-selection-falls-back-to-base-definition
        except Exception:
            _log.debug("workflow_ab_pick_variant_skipped", workflow_id=str(wf_id))

        ab_context: dict = {}
        if variant_pick is not None and variant_pick.definition:
            definition = variant_pick.definition
            ab_context = {
                "variant_id": str(variant_pick.variant_id),
                "variant_name": variant_pick.variant_name,
            }

        # Count steps from definition (after variant override)
        steps_list = definition.get("steps", [])
        steps_total = len(steps_list) if isinstance(steps_list, list) else None

        run_context: dict = {"ab": ab_context} if ab_context else {}
        # Bug sheet 2026-09-14 row 30: record the human initiator server-side
        # (never from the payload) so personal-agent steps and HITL items can
        # be bound to the user who started the run.
        initiator = caller_from_request(request)
        if initiator.is_human:
            from workflows.run_sync import WORKFLOW_RUN_INITIATOR_KEY

            run_context[WORKFLOW_RUN_INITIATOR_KEY] = str(initiator.user_id)
        # PRD F-1: a run started with a Grantex token is bound to it; every
        # agent and connector step checks its tool calls against it too.
        run_caller = caller_grant_from_request(request)
        caller_marker = run_caller.marker()
        if caller_marker is not None:
            run_context[CALLER_GRANT_KEY] = caller_marker

        run = WorkflowRun(
            tenant_id=tid,
            company_id=wf.company_id,
            workflow_def_id=wf.id,
            status="running",
            trigger_payload=body.payload,
            context=run_context,
            steps_total=steps_total,
            started_at=datetime.now(UTC),
        )
        session.add(run)
        await session.flush()

    # Execute workflow steps durably in Celery when enabled, else BackgroundTasks
    if settings.durable_workflow_dispatch_enabled and run_caller.token:
        from auth.caller_grant_envelope import stash_workflow_caller_grant

        await stash_workflow_caller_grant(tid, run.id, run_caller)

    from core.tasks.workflow_tasks import dispatch_durable_or_fallback, execute_workflow_run

    await dispatch_durable_or_fallback(
        background_tasks=background_tasks,
        celery_task=execute_workflow_run,
        celery_args=(
            str(tid),
            str(run.id),
            definition,
            body.payload,
            run_caller.marker(),
            str(wf_id),
        ),
        fallback_fn=_execute_workflow_bg,
        fallback_args=(tid, run.id, definition, body.payload, run_caller),
        fallback_kwargs={"workflow_id": str(wf_id)},
        task_label="execute_workflow_run",
    )

    return {
        "run_id": str(run.id),
        "workflow_def_id": str(wf_id),
        "company_id": str(run.company_id) if run.company_id else None,
        "status": "running",
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "variant": variant_pick.variant_name if variant_pick else None,
    }


# ── GET /workflows/runs/{run_id} ────────────────────────────────────────────
@router.get("/workflows/runs/{run_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.runs.sensitive.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="workflows.runs.read",
)
async def get_workflow_run(
    run_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
):
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(WorkflowRun)
            .options(selectinload(WorkflowRun.steps))
            .where(WorkflowRun.id == run_id, WorkflowRun.tenant_id == tid)
        )
        run = result.scalar_one_or_none()
        if not run:
            raise HTTPException(404, "Workflow run not found")
        if isinstance(user_domains, list):
            wf_domain = (
                await session.execute(
                    select(WorkflowDefinition.domain).where(
                        WorkflowDefinition.id == run.workflow_def_id,
                        WorkflowDefinition.tenant_id == tid,
                    )
                )
            ).scalar_one_or_none()
            _require_workflow_domain_access(wf_domain, user_domains, detail="Workflow run not found")

    d = _run_to_dict(run, include_steps=True)

    # BUG-20: resolve workflow name so the UI doesn't show a UUID
    try:
        async with get_tenant_session(tid) as session:
            wf_result = await session.execute(
                select(WorkflowDefinition.name).where(WorkflowDefinition.id == run.workflow_def_id)
            )
            wf_name = wf_result.scalar_one_or_none()
            if wf_name:
                d["workflow_name"] = wf_name
    # enterprise-gate: broad-except-ok reason=workflow-name-enrichment-is-best-effort-read-model
    except Exception:
        _log.debug("workflow_name_lookup_failed", run_id=str(run_id))

    return d


# ── GET /workflows/runs/{run_id}/replan-history ────────────────────────────
@router.get("/workflows/runs/{run_id}/replan-history")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.runs.sensitive.replan-history",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="workflows.runs.replan_history",
)
async def get_replan_history(
    run_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
):
    """Return the list of re-planning events for a workflow run."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(WorkflowRun).where(WorkflowRun.id == run_id, WorkflowRun.tenant_id == tid)
        )
        run = result.scalar_one_or_none()
        if not run:
            raise HTTPException(404, "Workflow run not found")
        if isinstance(user_domains, list):
            wf_domain = (
                await session.execute(
                    select(WorkflowDefinition.domain).where(
                        WorkflowDefinition.id == run.workflow_def_id,
                        WorkflowDefinition.tenant_id == tid,
                    )
                )
            ).scalar_one_or_none()
            _require_workflow_domain_access(wf_domain, user_domains, detail="Workflow run not found")

    context = run.context or {}
    return {
        "run_id": str(run_id),
        "replan_count": context.get("replan_count", 0),
        "replan_history": context.get("replan_history", []),
    }


# ── POST /workflows/runs/{run_id}/cancel ──────────────────────────────────
#
# Phase 1 of the 2026-04-30 enterprise gap analysis: the UI's "Cancel"
# button on `ui/src/pages/WorkflowRun.tsx` was POST'ing to a route that
# didn't exist, so the button silently failed. The engine already ships
# a cancel primitive (`workflows/engine.py:WorkflowEngine.cancel`) — we
# just need a route that invokes it, persists the new status, and writes
# an audit trail.


@router.post("/workflows/runs/{run_id}/cancel")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.runs.cancel",
    rate_limit="workflow-control",
    idempotency="idempotent-terminal-status",
    audit_event="workflows.runs.cancel",
)
async def cancel_workflow_run(
    run_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
):
    """Cancel a running workflow run.

    Idempotent: cancelling a run that's already terminal (completed,
    failed, cancelled) is a 200 with the existing status — not a 409 —
    so the UI button can be clicked twice without surfacing a confusing
    error. The DB row + engine state both flip to ``cancelled`` for live
    runs; an audit log entry is written for compliance traceability.
    """
    tid = _uuid.UUID(tenant_id)

    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(WorkflowRun)
            .options(selectinload(WorkflowRun.steps))
            .where(WorkflowRun.id == run_id, WorkflowRun.tenant_id == tid)
        )
        run = result.scalar_one_or_none()
        if not run:
            raise HTTPException(404, "Workflow run not found")
        if isinstance(user_domains, list):
            wf_domain = (
                await session.execute(
                    select(WorkflowDefinition.domain).where(
                        WorkflowDefinition.id == run.workflow_def_id,
                        WorkflowDefinition.tenant_id == tid,
                    )
                )
            ).scalar_one_or_none()
            _require_workflow_domain_access(wf_domain, user_domains, detail="Workflow run not found")

        terminal_states = {"completed", "failed", "cancelled"}
        if run.status in terminal_states:
            # Idempotent: don't error, just return current state.
            return _run_to_dict(run, include_steps=True)

        # 1. Tell the engine to stop pumping further steps. The engine
        # holds its own state-store record keyed by ``engine_run_id``
        # which the request handler persisted in ``run.context`` at
        # start time.
        engine_run_id = (run.context or {}).get("_engine_run_id")
        if engine_run_id:
            state_store = None
            try:
                from workflows.engine import WorkflowEngine  # noqa: PLC0415
                from workflows.state_store import WorkflowStateStore  # noqa: PLC0415

                state_store = WorkflowStateStore()
                await state_store.init(tenant_id=tid)
                engine = WorkflowEngine(state_store)
                await engine.cancel(engine_run_id)
            # enterprise-gate: broad-except-ok reason=db-status-is-authoritative-when-engine-cancel-fails
            except Exception as exc:  # noqa: BLE001 — engine cancel is best-effort
                _log.warning(
                    "workflow_engine_cancel_failed",
                    run_id=str(run_id),
                    engine_run_id=engine_run_id,
                    error=str(exc),
                )
            finally:
                if state_store is not None:
                    try:
                        await state_store.close()
                    except (OSError, RuntimeError):
                        _log.debug("workflow_state_store_close_failed", run_id=str(run_id))

        # 2. Persist the new status on the DB row. Even if the engine
        # call failed, this is the authoritative status the UI reads,
        # so flip it now and let the engine reconcile lazily.
        run.status = "cancelled"
        run.error = run.error or "Cancelled by user request"
        # Mark any pending steps as cancelled too, so the run-detail
        # progress panel doesn't keep showing "running" cards.
        for step in run.steps or []:
            if step.status in ("pending", "running", "waiting_hitl"):
                step.status = "cancelled"
        await session.commit()
        await session.refresh(run)

    # 3. Audit log — control-plane action by a human user.
    try:
        from core.tool_gateway.audit_logger import AuditLogger  # noqa: PLC0415

        await AuditLogger(lambda: get_tenant_session(_uuid.UUID(str(tenant_id)))).log(
            tenant_id=tenant_id,
            workflow_run_id=str(run_id),
            action="workflow_run.cancel",
            outcome="success",
            actor_type="user",
            resource_type="workflow_run",
            resource_id=str(run_id),
            details={"run_id": str(run_id)},
        )
    # enterprise-gate: broad-except-ok reason=audit-log-failure-must-not-block-idempotent-cancel
    except Exception as exc:  # noqa: BLE001 — audit best-effort, must not block cancel
        _log.warning("workflow_cancel_audit_failed", run_id=str(run_id), error=str(exc))

    return _run_to_dict(run, include_steps=True)


# ── PUT /workflows/{wf_id}/replan-config ──────────────────────────────────


class ReplanConfigUpdate(BaseModel):
    replan_on_failure: bool = Field(..., description="Enable or disable adaptive re-planning")


@router.put("/workflows/{wf_id}/replan-config")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="workflows.write",
    rate_limit="workflow-write",
    idempotency="idempotent-replan-config-replace",
    audit_event="workflows.replan_config.update",
)
async def update_replan_config(
    wf_id: UUID,
    body: ReplanConfigUpdate,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    _admin_check=require_tenant_admin,
):
    """Toggle the replan_on_failure setting for a workflow definition."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(WorkflowDefinition).where(WorkflowDefinition.id == wf_id, WorkflowDefinition.tenant_id == tid)
        )
        wf = result.scalar_one_or_none()
        if not wf:
            raise HTTPException(404, "Workflow not found")
        _require_workflow_domain_access(getattr(wf, "domain", None), user_domains)

        definition = dict(wf.definition) if wf.definition else {}
        definition["replan_on_failure"] = body.replan_on_failure
        wf.definition = definition
        await session.commit()

    return {
        "workflow_id": str(wf_id),
        "replan_on_failure": body.replan_on_failure,
    }
