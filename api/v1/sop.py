"""SOP upload and agent generation endpoints."""

from __future__ import annotations

import os
import re

import structlog
from fastapi import APIRouter, Depends, HTTPException, UploadFile
from pydantic import BaseModel

from api.deps import get_current_tenant, get_user_domains, require_scope
from api.route_metadata import route_meta
from core.file_ingestion.limits import cleanup_tempfile, stream_to_tempfile
from core.ownership import Caller, caller_from_request

router = APIRouter()
_log = structlog.get_logger()

ALLOWED_EXTENSIONS = {".pdf", ".md", ".markdown", ".txt", ".docx"}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB


class SOPParseRequest(BaseModel):
    text: str
    domain_hint: str = ""
    llm_model: str = ""


# ── GET /sop — List uploaded SOPs ─────────────────────────────────────────
@router.get("/sop")
@route_meta(
    auth_required=True,
    tenant_required=False,
    scope="sop.placeholder.read",
    rate_limit="sop-read",
    idempotency="read-only",
    audit_event="none-read-only-placeholder",
)
async def list_sops():
    """List uploaded SOP documents. Returns an empty list if none exist."""
    # SOPs are stored as agent prompt amendments after parsing. The list
    # endpoint returns metadata about what was uploaded.
    return {"sops": [], "total": 0}


# ── POST /sop/upload — Upload a document and parse it ──────────────────────
@router.post("/sop/upload", dependencies=[require_scope("agents:write")])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="sop.external_input.sensitive.write",
    rate_limit="sop-upload",
    idempotency="not_idempotent-document-parse-produces-draft",
    audit_event="sop.upload_parse",
)
async def upload_and_parse_sop(
    file: UploadFile,
    domain_hint: str = "",
    llm_model: str = "",
    tenant_id: str = Depends(get_current_tenant),
):
    """Upload a PDF/markdown/text SOP document and parse it into agent config.

    Returns a draft agent configuration for human review.
    """
    # Validate file
    if not file.filename:
        raise HTTPException(400, "No file uploaded")

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            400, f"Unsupported file type '{ext}'. Allowed: {', '.join(ALLOWED_EXTENSIONS)}"
        )

    tmp_path, _ = await stream_to_tempfile(file, max_bytes=MAX_FILE_SIZE, suffix=ext)

    try:
        from core.langgraph.sop_parser import extract_text_from_document, parse_sop_document

        document_text = extract_text_from_document(str(tmp_path), file.content_type or "")
        if not document_text.strip():
            raise HTTPException(400, "Could not extract text from document")

        parsed = await parse_sop_document(
            document_text=document_text,
            llm_model=llm_model,
            domain_hint=domain_hint,
            tenant_id=tenant_id,
        )

        _log.info(
            "sop_parsed",
            tenant_id=tenant_id,
            filename=file.filename,
            agent_type=parsed.get("agent_type"),
            steps_count=len(parsed.get("steps", [])),
            tools_count=len(parsed.get("required_tools", [])),
        )

        return {
            "status": "draft",
            "filename": file.filename,
            "document_length": len(document_text),
            "config": parsed,
        }
    finally:
        cleanup_tempfile(tmp_path)


# ── POST /sop/parse-text — Parse plain text SOP ────────────────────────────
@router.post("/sop/parse-text", dependencies=[require_scope("agents:write")])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="sop.external_input.sensitive.write",
    rate_limit="sop-parse",
    idempotency="not_idempotent-llm-parse-produces-draft",
    audit_event="sop.parse_text",
)
async def parse_text_sop(
    body: SOPParseRequest,
    tenant_id: str = Depends(get_current_tenant),
):
    """Parse a plain-text SOP (pasted or typed) into agent config.

    Returns a draft agent configuration for human review.
    """
    if not body.text.strip():
        raise HTTPException(400, "SOP text is required")

    if len(body.text) > 50000:
        raise HTTPException(400, "Text too long (max 50,000 characters)")

    # TC-006: Validate SOP content has structured/meaningful text
    text = body.text.strip()
    # Must have at least 50 characters of actual letters (not just symbols)
    letter_count = sum(1 for c in text if c.isalpha())
    if letter_count < 50:
        raise HTTPException(
            422,
            "Invalid SOP content. Please provide structured process steps with actual text.",
        )
    # Must have at least 5 distinct words of 3+ letters
    words = re.findall(r"[a-zA-Z]{3,}", text)
    unique_words = {w.lower() for w in words}
    if len(unique_words) < 5:
        raise HTTPException(
            422, "SOP content too sparse. Please provide structured process steps."
        )

    from core.langgraph.sop_parser import parse_sop_document

    parsed = await parse_sop_document(
        document_text=body.text,
        llm_model=body.llm_model,
        domain_hint=body.domain_hint,
        tenant_id=tenant_id,
    )

    return {
        "status": "draft",
        "document_length": len(body.text),
        "config": parsed,
    }


# ── POST /sop/deploy — Deploy a reviewed SOP config as an agent ────────────
# Bug sheet 2026-09-14 rows 19/22: the ``sop`` scope family is unmapped in
# route enforcement, so this agent-creating route had no RBAC at all. It now
# needs agents:write (admin passes) and applies create_agent's ownership rules.
@router.post("/sop/deploy", status_code=201, dependencies=[require_scope("agents:write")])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="sop.agent_deployment.high_risk.write",
    rate_limit="sop-deploy",
    idempotency="not_idempotent-creates-agent",
    audit_event="sop.deploy_agent",
)
async def deploy_sop_agent(
    body: dict,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Deploy a reviewed/edited SOP config as a new agent.

    Expects the config dict from parse response (possibly edited by human).
    Creates the agent via the standard agent creation flow.
    """
    config = body.get("config", body)

    agent_name = config.get("agent_name", "SOP Agent")
    agent_type = config.get("agent_type", "custom_agent")
    domain = config.get("domain", "ops")
    tools = config.get("required_tools", [])
    confidence = config.get("confidence_floor", 0.88)
    hitl_conditions = config.get("hitl_conditions", [])
    prompt = config.get("suggested_prompt", "")
    escalation = config.get("escalation_chain", [])
    company_id = body.get("company_id") or config.get("company_id")

    # Build HITL condition expression
    hitl_expr = " OR ".join(hitl_conditions) if hitl_conditions else f"confidence < {confidence}"

    # ── SOP-011: Filter SOP-parsed tool names to only those in the registry ──
    # SOP parsing may produce tool names that don't exactly match the connector
    # registry (e.g. descriptive names, aliases). Strip unrecognized tools so
    # the downstream create_agent tool validation doesn't reject with 422.
    if tools:
        from api.v1.agents import _validate_authorized_tools

        invalid_tools = _validate_authorized_tools(tools)
        if invalid_tools:
            _log.warning(
                "sop_deploy_tools_filtered",
                removed=invalid_tools,
                original_count=len(tools),
            )
            tools = [t for t in tools if t not in set(invalid_tools)]

    # Create agent via existing API logic
    from api.v1.agents import create_agent
    from core.schemas.api import AgentCreate, HITLPolicyConfig, LLMConfig

    agent_body = AgentCreate(
        name=agent_name,
        agent_type=agent_type,
        domain=domain,
        authorized_tools=tools,
        system_prompt_text=prompt,
        confidence_floor=confidence,
        hitl_policy=HITLPolicyConfig(
            condition=hitl_expr,
            assignee_role=escalation[0] if escalation else "admin",
        ),
        llm=LLMConfig(**({"model": config["llm_model"]} if config.get("llm_model") else {})),
        employee_name=agent_name,
        initial_status="shadow",
        company_id=company_id,
    )

    result = await create_agent(body=agent_body, tenant_id=tenant_id, user_domains=user_domains, caller=caller)

    return {
        "status": "deployed",
        "agent_id": result["agent_id"],
        "agent_name": agent_name,
        "agent_type": agent_type,
        "domain": domain,
        "visibility": result.get("visibility"),
        "owner_user_id": result.get("owner_user_id"),
        "tools_count": len(tools),
        "initial_status": "shadow",
        "grantex_registered": result.get("grantex_registered", False),
    }
