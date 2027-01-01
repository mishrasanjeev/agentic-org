"""Agent CRUD + lifecycle endpoints."""

from __future__ import annotations

import asyncio
import csv
import io
import re as _re
import uuid as _uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from api.deps import (
    get_active_human_admin,
    get_current_tenant,
    get_current_user,
    get_user_domains,
    require_tenant_admin,
)
from api.route_metadata import route_meta
from auth.grant_enforcement import EnforcementMode, resolve_enforcement_mode
from auth.revocation import revoke_agent_authority
from auth.run_grants import (
    CALLER_GRANT_KEY,
    RunGrant,
    caller_grant_from_request,
    direct_tool_call_permitted,
    resolve_run_grant,
)
from auth.token_pool import token_pool
from core.agent_registry import approval as registry_approval
from core.agent_registry import traffic as agent_traffic
from core.ai_providers.defaults import fallback_model, primary_model, primary_provider
from core.commerce.sales_guardrails import GRANTEX_COMMERCE_DEFAULT_TOOLS
from core.database import get_tenant_session
from core.evals import gates as eval_gates
from core.file_ingestion.limits import cleanup_tempfile, stream_to_tempfile
from core.finops import attribution as cost_attribution
from core.finops import thresholds as finops_thresholds
from core.governance import risk_tiers
from core.governance.agent_status import refusal_for as agent_status_refusal
from core.governance.operator_override import check as check_operator_override
from core.langgraph import debugger as run_debugger
from core.langgraph import limits as execution_limits
from core.models.agent import Agent, AgentCostLedger, AgentLifecycleEvent, AgentVersion
from core.models.approval_policy import ApprovalPolicy
from core.models.audit import AuditLog
from core.models.company import Company
from core.models.hitl import HITLQueue
from core.models.lead_pipeline import LeadPipeline
from core.models.prompt_template import PromptEditHistory
from core.models.tenant import Tenant
from core.models.workflow import StepExecution
from core.ownership import (
    AGENT_VISIBILITY_PERSONAL,
    AGENT_VISIBILITY_TENANT,
    Caller,
    agent_ownership_fields,
    agent_visibility_clause,
    caller_from_request,
    can_view_agent,
    can_view_connector,
    check_agent_domain_change,
    check_agent_visibility_change,
    connector_link_allowed,
    is_personal_agent,
    require_agent_mutable,
    require_agent_visible,
    resolve_new_agent_ownership,
    shared_agents_only_clause,
)
from core.prompts import activation as prompt_activation
from core.prompts import output_schema as prompt_output_schema
from core.schemas.api import (
    AgentCloneRequest,
    AgentCreate,
    AgentEvalGateIn,
    AgentFeedbackSubmit,
    AgentLimitsIn,
    AgentOutputSchemaIn,
    AgentTrafficSplitIn,
    AgentUpdate,
    FleetLimits,
    PaginatedResponse,
)
from core.spend import context as spend_context
from observability import tracing

MAX_AGENT_CSV_IMPORT_BYTES = 2 * 1024 * 1024

# Every name here must be a tool a native connector registers
# (``_build_tool_index``); a name nothing registers can never run and only
# misleads the agent's prompt and the tool picker. Do not add a name to make
# a prompt's tool reference pass — change the prompt instead.
_AGENT_TYPE_DEFAULT_TOOLS: dict[str, list[str]] = {
    # Commerce
    "commerce_sales_agent": list(GRANTEX_COMMERCE_DEFAULT_TOOLS),
    # Finance
    "ap_processor": [
        "fetch_bank_statement",
        "check_account_balance",
        "post_voucher",
        "get_ledger_balance",
        "get_trial_balance",
        "list_vendors",
        "create_vendor",
        "create_item",
        "create_bill",
        "list_vendor_bills",
        "list_bills",
        "search_bills",
        "get_bill_by_id",
        "create_order",
    ],
    "ar_collections": [
        "create_invoice",
        "list_invoices",
        "search_invoices",
        "get_invoice_by_id",
        "create_payment_link",
        "send_email",
        "check_account_balance",
    ],
    "recon_agent": [
        "fetch_bank_statement",
        "get_transaction_list",
        "check_account_balance",
        "list_invoices",
    ],
    "tax_compliance": [
        "fetch_gstr2a",
        "push_gstr1_data",
        "file_gstr3b",
        "file_gstr9",
        "generate_eway_bill",
        "generate_einvoice_irn",
        "check_filing_status",
    ],
    "close_agent": [
        # Tools the agent actually calls — see core/agents/finance/close_agent.py.
        # Trial balance + P&L chain (zoho_books / quickbooks / tally) +
        # balance sheet (zoho_books / quickbooks).
        "get_trial_balance",
        "get_profit_loss",
        "get_balance_sheet",
        "list_invoices",
        "fetch_bank_statement",
        "get_balance",
    ],
    "fpa_agent": [
        # Tools the agent actually calls — see core/agents/finance/fpa_agent.py.
        # P&L chain (zoho_books / quickbooks / tally trial balance) plus
        # the original ledger/invoice helpers used in MIS narration.
        "get_profit_loss",
        "get_trial_balance",
        "list_invoices",
        "get_balance",
        "get_project_metrics",
    ],
    "treasury": [
        "check_account_balance",
        "fetch_bank_statement",
        "get_balance",
        "get_balance_sheet",
        "get_cash_position",
    ],
    "expense_manager": [
        "record_expense",
        "create_bill",
        "list_vendors",
        "create_vendor",
        "create_ap_invoice",
        "list_invoices",
        "get_profit_loss",
    ],
    "rev_rec": [
        "query",
        "create_invoice",
        "post_journal_entry",
        "get_trial_balance",
        "list_invoices",
    ],
    "fixed_assets": [
        "post_journal_entry",
        "record_expense",
        "get_trial_balance",
        "get_balance_sheet",
        "create_ap_invoice",
    ],
    # HR
    "talent_acquisition": [
        "post_job",
        "search_candidates",
        "schedule_interview",
        "send_inmail",
    ],
    "onboarding_agent": [
        "create_employee",
        "provision_user",
        "assign_group",
        "confluence:create_page",
    ],
    "payroll_engine": [
        "run_payroll",
        "get_payslip",
        "get_attendance",
        "file_24q_return",
    ],
    "performance_coach": [
        "update_performance",
        "get_employee",
        "get_org_chart",
        "add_comment",
    ],
    "ld_coordinator": [
        "confluence:create_page",
        "get_employee",
        "schedule_interview",
    ],
    "offboarding_agent": [
        "terminate_employee",
        "deactivate_user",
        "remove_group",
        "list_active_sessions",
    ],
    # Marketing
    "content_factory": [
        "confluence:create_page",
    ],
    "campaign_pilot": [
        "search_campaigns",
        "get_campaign_performance",
        "mutate_campaign_budget",
        "get_search_terms",
        "linkedin_ads:get_analytics",
        "get_stats",
    ],
    # Every tool this list used to name was unregistered; it stays empty
    # rather than gaining tools nobody chose for it.
    "seo_strategist": [],
    "crm_intelligence": [
        "list_contacts",
        "search_contacts",
        "list_deals",
        "get_deal",
        "get_campaign_analytics",
        "create_contact",
        "update_contact",
        "delete_contact",
        "assign_contact_owner",
        "associate_contact_to_company",
        "list_owners",
    ],
    "brand_monitor": [
        "get_campaign_performance",
        "search_contacts",
    ],
    "email_marketing": [
        "sendgrid:send_email",
        "mailchimp:create_campaign",
        "send_campaign",
        "get_campaign_report",
        "add_list_member",
        "get_campaign_stats",
    ],
    "social_media": [
        "create_tweet",
        "create_update",
        "list_channel_videos",
        "get_campaign_insights",
    ],
    "abm": [
        "salesforce:query",
        "salesforce:search_contacts",
        "linkedin_ads:get_analytics",
        "get_campaign_performance",
        "create_campaign",
    ],
    "competitive_intel": [
        "get_domain_rating",
        "get_organic_keywords",
        "get_mentions",
        "get_share_of_voice",
        "get_backlinks",
    ],
    # Ops
    "support_triage": [
        "create_ticket",
        "update_ticket",
        "get_csat_score",
        "apply_macro",
        "send_message",
        "post_alert",
    ],
    "vendor_manager": [
        "search_issues",
        "jira:create_issue",
        "add_comment",
        "confluence:create_page",
        "get_project_metrics",
    ],
    "contract_intelligence": [
        "confluence:create_page",
        "search_issues",
        "get_page_tree",
    ],
    "compliance_guard": [
        "gstn:get_compliance_notice",
        "get_access_log",
        "search_issues",
        "create_incident",
        "send_message",
    ],
    "it_operations": [
        "servicenow:create_incident",
        "acknowledge_incident",
        "send_message",
        "post_alert",
    ],
    # Backoffice
    "legal_ops": [
        "confluence:create_page",
        "search_issues",
        "get_page_tree",
    ],
    "risk_sentinel": [
        "get_access_log",
        "create_incident",
        "get_compliance_notice",
        "search_issues",
    ],
    "facilities_agent": [
        "create_ticket",
        "update_ticket",
        "jira:create_issue",
    ],
    # Comms
    "email_agent": [
        "gmail:send_email",
        "read_inbox",
        "search_emails",
    ],
    "notification_agent": [
        "send_email",
    ],
    "chat_agent": [
        "send_email",
        "read_inbox",
    ],
}

_AGENT_TYPE_DEFAULT_CONNECTOR_IDS: dict[str, list[str]] = {
    "campaign_pilot": [
        "registry-google_ads",
        "registry-linkedin_ads",
        "registry-sendgrid",
    ],
}

_DOMAIN_DEFAULT_TOOLS: dict[str, list[str]] = {
    "commerce": list(GRANTEX_COMMERCE_DEFAULT_TOOLS),
    "finance": [
        "fetch_bank_statement",
        "create_payment_intent",
        "get_balance",
        "list_invoices",
        "search_invoices",
        "list_vendors",
        "create_bill",
        "list_vendor_bills",
        "list_bills",
        "search_bills",
    ],
    "hr": [
        "get_employee",
        "create_employee",
        "provision_user",
        "post_job",
    ],
    "marketing": [
        "list_contacts",
    ],
    "ops": [
        "create_ticket",
        "search_issues",
        "create_incident",
    ],
    "backoffice": [
        "create_page",
        "search_issues",
        "get_access_log",
    ],
    "comms": [
        "send_email",
        "read_inbox",
    ],
}

logger = structlog.get_logger()

router = APIRouter()

# Valid lifecycle transitions: from_status -> set of allowed to_statuses
_LIFECYCLE_FSM: dict[str, list[str]] = {
    "shadow": ["active", "paused", "retired"],
    "active": ["paused", "retired"],
    "paused": ["active", "shadow", "retired"],
    "retired": [],
}

# Promotion path: shadow -> active -> (already top-level; no further promotion)
# enterprise-gate: process-local-ok reason=static-agent-status-transition-map
_PROMOTE_MAP: dict[str, str] = {
    "shadow": "active",
}

_MIN_PRODUCTION_SHADOW_ACCURACY = Decimal("0.600")


def _agent_to_dict(agent: Agent) -> dict:
    """Convert an Agent ORM instance to a JSON-serialisable dict."""
    payload = {
        "id": str(agent.id),
        "company_id": str(agent.company_id) if getattr(agent, "company_id", None) else None,
        "name": agent.name,
        "agent_type": agent.agent_type,
        "domain": agent.domain,
        "status": agent.status,
        "version": agent.version,
        "description": agent.description,
        "system_prompt_ref": agent.system_prompt_ref,
        "prompt_variables": agent.prompt_variables,
        "llm_model": agent.llm_model,
        "llm_provider": getattr(agent, "llm_provider", None),
        "llm_fallback": agent.llm_fallback,
        "llm_config": agent.llm_config,
        "confidence_floor": float(agent.confidence_floor),
        "hitl_condition": agent.hitl_condition,
        "max_retries": agent.max_retries,
        "retry_backoff": agent.retry_backoff,
        "authorized_tools": agent.authorized_tools,
        "output_schema": agent.output_schema,
        "parent_agent_id": str(agent.parent_agent_id) if agent.parent_agent_id else None,
        "shadow_comparison_agent_id": str(agent.shadow_comparison_agent_id)
        if agent.shadow_comparison_agent_id
        else None,
        "shadow_min_samples": agent.shadow_min_samples,
        "shadow_accuracy_floor": float(agent.shadow_accuracy_floor),
        "shadow_sample_count": agent.shadow_sample_count,
        "shadow_scored_sample_count": agent.shadow_scored_sample_count,
        "shadow_accuracy_current": float(agent.shadow_accuracy_current)
        if agent.shadow_accuracy_current is not None
        else None,
        "shadow_model_confidence_current": float(agent.shadow_model_confidence_current)
        if agent.shadow_model_confidence_current is not None
        else None,
        "shadow_human_confidence_current": float(agent.shadow_human_confidence_current)
        if agent.shadow_human_confidence_current is not None
        else None,
        "shadow_feedback_count": agent.shadow_feedback_count,
        "cost_controls": agent.cost_controls,
        "scaling": agent.scaling,
        "tags": agent.tags,
        "ttl_hours": agent.ttl_hours,
        "expires_at": agent.expires_at.isoformat() if agent.expires_at else None,
        "created_at": agent.created_at.isoformat() if agent.created_at else None,
        "updated_at": agent.updated_at.isoformat() if agent.updated_at else None,
        # Virtual employee persona fields
        "employee_name": agent.employee_name,
        "avatar_url": agent.avatar_url,
        "designation": agent.designation,
        "specialization": agent.specialization,
        "routing_filter": agent.routing_filter,
        "is_builtin": agent.is_builtin,
        # v4.6.0: maturity label (ga|beta|alpha|deprecated) — used by the
        # UI to badge preview features and excluded from HIPAA scope.
        "maturity": getattr(agent, "maturity", "beta"),
        "cost_center_id": str(agent.cost_center_id) if getattr(agent, "cost_center_id", None) else None,
        "system_prompt_text": agent.system_prompt_text,
        "reporting_to": agent.reporting_to,
        "org_level": agent.org_level,
        "prompt_amendments": getattr(agent, "prompt_amendments", None) or [],
        "config": agent.config,
        # v4.3.0: connector_ids persists which tenant Connector instances this
        # agent is linked to. Surfaced here so run_agent can scope tools, the
        # UI can render them, and consumers can detect "Gmail tool requested
        # but no Gmail connector linked" before the agent crashes at runtime.
        "connector_ids": getattr(agent, "connector_ids", None) or [],
        # Bug sheet 2026-09-14 rows 19/22: 'tenant' or 'personal' + owner.
        **agent_ownership_fields(agent),
    }
    from core.feedback.shadow_learning import learned_review_policy

    payload["review_learning"] = learned_review_policy(agent)
    return payload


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


async def _require_company_for_tenant(
    tenant_id: str | _uuid.UUID,
    company_id: str | _uuid.UUID | None,
) -> _uuid.UUID:
    """Resolve a required company and prove it belongs to the tenant."""
    if company_id is None or not str(company_id).strip():
        raise HTTPException(400, "company_id is required for connector-backed execution")
    company_uuid = _parse_company_id(str(company_id))
    if company_uuid is None:
        raise HTTPException(400, "company_id is required for connector-backed execution")
    tid = tenant_id if isinstance(tenant_id, _uuid.UUID) else _uuid.UUID(str(tenant_id))
    async with get_tenant_session(tid) as session:
        company_result = await session.execute(
            select(Company.id).where(
                Company.id == company_uuid,
                Company.tenant_id == tid,
            )
        )
        if company_result.scalar_one_or_none() is None:
            raise HTTPException(404, "Company not found")
    return company_uuid


def _has_meaningful_run_text(value: str) -> bool:
    text = value.strip()
    return len(text) >= 3 and any(ch.isalpha() for ch in text)


def _iter_input_strings(value: Any) -> list[str]:
    strings: list[str] = []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        for nested in value.values():
            strings.extend(_iter_input_strings(nested))
        return strings
    if isinstance(value, (list, tuple, set)):
        for nested in value:
            strings.extend(_iter_input_strings(nested))
        return strings
    return strings


def _validate_run_inputs(payload: dict) -> dict:
    from core.llm.blocks import extract_attachment_asset_ids

    raw_inputs = payload.get("inputs", {})
    if isinstance(raw_inputs, str):
        inputs = {"task": raw_inputs}
        payload["inputs"] = inputs
    elif isinstance(raw_inputs, dict):
        inputs = raw_inputs
    else:
        raise HTTPException(400, "inputs field must be an object")

    has_attachments = bool(extract_attachment_asset_ids(payload))
    if not inputs and has_attachments:
        inputs = {"task": "Analyze the attached media."}
        payload["inputs"] = inputs

    if not inputs:
        raise HTTPException(400, "inputs field is required and cannot be empty")

    if payload.get("action") == "shadow_sample":
        return inputs

    if not has_attachments and not any(_has_meaningful_run_text(s) for s in _iter_input_strings(inputs)):
        raise HTTPException(400, "Please enter a valid task or prompt.")

    return inputs


def _next_agent_version(version: str | None) -> str:
    raw = (version or "1.0.0").strip()
    parts = raw.split(".")
    if len(parts) >= 3 and all(part.isdigit() for part in parts[-3:]):
        prefix = parts[:-3]
        major, minor, patch = (int(part) for part in parts[-3:])
        next_parts = [*prefix, str(major), str(minor), str(patch + 1)]
        candidate = ".".join(next_parts)
        return candidate[:20]
    if raw and raw[-1].isdigit():
        return f"{raw}.1"[:20]
    return "1.0.1"


def _agent_version_snapshot(
    agent: Agent,
    version: str,
    *,
    is_verified_good: bool = False,
) -> AgentVersion:
    return AgentVersion(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        version=version,
        system_prompt=agent.system_prompt_ref,
        authorized_tools=agent.authorized_tools,
        hitl_policy={"condition": agent.hitl_condition},
        llm_config=agent.llm_config,
        confidence_floor=agent.confidence_floor,
        is_verified_good=is_verified_good,
        deployed_at=datetime.now(UTC),
    )


def _tool_calls_contain_failure(tool_calls: Any) -> bool:
    if not isinstance(tool_calls, list):
        return False
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        status = str(call.get("status") or "").strip().lower()
        if status in {"error", "failed", "failure"}:
            return True
        error = call.get("error")
        if error:
            return True
        result = call.get("result")
        if isinstance(result, dict) and result.get("error"):
            return True
    return False


def _is_shadow_accuracy_measurable(
    *,
    task_status: str,
    task_confidence: float | None,
    tool_calls: Any,
) -> bool:
    """Decide whether a run should move shadow accuracy.

    Shadow accuracy measures model/task correctness. Tool infrastructure,
    connector, and invocation failures are tracked separately through tool
    error metrics and must not be averaged into model accuracy.
    """
    return (
        task_status in ("completed", "hitl_triggered")
        and task_confidence is not None
        and float(task_confidence) >= 0.10
        and not _tool_calls_contain_failure(tool_calls)
    )


def _shadow_metric_update_decision(
    *,
    agent_status: str,
    incoming_action: str | None,
    task_status: str,
    task_confidence: float | None,
    tool_calls: Any,
) -> dict[str, Any]:
    """Decide how a run should update shadow sample metrics."""
    if agent_status not in ("shadow", "active"):
        return {
            "sample_counted": False,
            "accuracy_updated": False,
            "sample_count_delta": 0,
            "reason": "agent_not_shadow_or_active",
        }

    if _is_shadow_accuracy_measurable(
        task_status=task_status,
        task_confidence=task_confidence,
        tool_calls=tool_calls,
    ):
        return {
            "sample_counted": True,
            "accuracy_updated": True,
            "sample_count_delta": 1,
            "reason": "sample_counted_and_accuracy_scored",
        }

    tool_failed = _tool_calls_contain_failure(tool_calls)
    if incoming_action == "shadow_sample" and task_status in ("completed", "hitl_triggered") and not tool_failed:
        return {
            "sample_counted": True,
            "accuracy_updated": False,
            "sample_count_delta": 1,
            "reason": "sample_counted_accuracy_pending",
        }

    if tool_failed:
        reason = "tool_failure_not_counted"
    elif task_status not in ("completed", "hitl_triggered"):
        reason = "task_status_not_countable"
    else:
        reason = "confidence_not_measurable"
    return {
        "sample_counted": False,
        "accuracy_updated": False,
        "sample_count_delta": 0,
        "reason": reason,
    }


def _run_resume_spec(
    agent_config: dict[str, Any],
    review_learning: dict[str, Any],
    authorized_tools: Any,
    connector_names_for_tools: Any,
) -> dict[str, Any]:
    """The graph parameters of a run, so a resume (after approval, or a debug step) re-enters it as it ran.

    Server-only: stripped from every approval API response and never returned
    by the console. The caller's grant marker is added by the caller (PRD F-1).
    """
    return {
        # Same expressions as the langgraph_run call in run_agent_task.
        "confidence_floor": float(review_learning["effective_confidence_floor"]),
        "hitl_condition": (
            "" if review_learning["confidence_condition_suppressed"] else agent_config.get("hitl_condition", "")
        ),
        "authorized_tools": list(authorized_tools or []),
        "connector_names": connector_names_for_tools,
        "llm_model": agent_config.get("llm_model", ""),
        "llm_provider": _pinned_llm_provider(agent_config.get("llm_provider"), agent_config.get("llm_config")),
        **_thinking_profile(agent_config),
        "company_id": str(agent_config["company_id"]) if agent_config.get("company_id") else None,
        "domain": agent_config.get("domain", "ops"),
    }


def _thinking_profile(agent_config: dict[str, Any]) -> dict[str, str]:
    """Only the saved agent config supplies this option, never task inputs."""
    from core.llm.gemini_config import thinking_profile

    return thinking_profile(agent_config.get("llm_config"))


def _debug_resume_spec(agent_config: dict[str, Any], connector_ids: Any) -> dict[str, Any]:
    """What a debug step needs beyond the approval resume spec to re-enter the run under its own policies.

    The output schema, inline schema and execution limits are rebuilt into
    the graph on every step. Connectors are kept as server-side ids and their
    credentials are resolved again at step time; nothing decrypted is stored.
    """
    config = agent_config.get("config") or {}
    return {
        "output_schema": agent_config.get("output_schema"),
        "output_schema_json": config.get(prompt_output_schema.INLINE_KEY),
        "limits": config.get(execution_limits.LIMITS_KEY),
        "connector_ids": [str(cid) for cid in (connector_ids or [])],
    }


def _user_uuid_from_claims(user: dict | None) -> _uuid.UUID | None:
    """Extract a user UUID from JWT claims for audit-log ``edited_by``.

    Codex 2026-04-22 audit gap #9 — the prompt audit trail did not record
    who made the change. Human sessions carry the local ``User.id`` as
    ``agenticorg:user_id``; ``user_id`` is accepted as a legacy spelling.
    ``sub`` is deliberately NOT consulted (bug sheet #24, 2026-09-14): it
    is an e-mail for local logins and an OIDC subject for SSO, and a
    UUID-shaped OIDC subject is not a local user id. Return None when no
    usable claim is present so a malformed claim doesn't blow up the
    update path.

    Tolerant of non-dict inputs (e.g., the Depends() sentinel in direct-
    call tests) — any non-dict is treated as "no user", which is the
    same as a missing claim.
    """
    if not isinstance(user, dict) or not user:
        return None
    for key in ("agenticorg:user_id", "user_id"):
        raw = user.get(key)
        if not raw:
            continue
        try:
            return _uuid.UUID(str(raw))
        except (TypeError, ValueError):
            continue
    return None


def _pinned_llm_provider(llm_provider: object, llm_config: object) -> str | None:
    """Catalog provider pinned on an agent: the column, else ``llm_config.provider``.

    Anything that is not a non-empty string (unset column, legacy config,
    a test double) means "no pin" so the runner resolves as it did before
    the column existed (sheet #31, 2026-09-14).
    """
    if isinstance(llm_provider, str) and llm_provider.strip():
        return llm_provider.strip()
    if isinstance(llm_config, dict):
        cfg_provider = llm_config.get("provider")
        if isinstance(cfg_provider, str) and cfg_provider.strip():
            return cfg_provider.strip()
    return None


def _enforce_domain_access(agent: Agent | None, user_domains: list[str] | None) -> None:
    """Codex 2026-04-22 audit gap — domain RBAC bypassable by ID.

    List endpoints already filter by ``user_domains``, but object GET /
    PUT / PATCH / DELETE routes did not, so a domain-limited user could
    reach arbitrary records if they knew the ID. This helper closes that
    bypass. Raises 404 (not 403) so agent existence is not leaked to a
    caller who isn't allowed to see it.

    Direct-call tests pass the Depends() sentinel as the default value,
    so treat any non-list (including FastAPI's Depends instance) as
    "no domain limit" — same semantic as a missing claim.
    """
    if agent is None:
        return
    if not isinstance(user_domains, list):
        return
    if agent.domain and agent.domain not in user_domains:
        raise HTTPException(404, "Agent not found")


def _http_request(request: Request) -> Request:
    """The request itself, as a dependency: direct Python calls get the ``Depends`` sentinel."""
    return request


def _effective_caller(caller: object, user_domains: object = None) -> Caller:
    """Caller for the ownership rules in ``core/ownership.py``.

    Bug sheet 2026-09-14 rows 19/22. FastAPI always injects a real
    :class:`Caller`. Direct Python calls (tests, internal callers) pass the
    ``Depends`` sentinel instead: they keep the admin-gated semantics these
    routes had before per-user ownership (shared agents only, never a
    personal owner, since there is no user id). An explicit ``user_domains``
    list narrows that to a domain-limited non-admin, which can mutate nothing.
    """
    if isinstance(caller, Caller):
        return caller
    domains = user_domains if isinstance(user_domains, list) else None
    return Caller(user_id=None, role="", domains=domains, is_admin=domains is None, is_machine=False)


def _apply_agent_visibility(agent: Any, new_visibility: str | None) -> None:
    """Persist an already-authorized visibility change (admin only).

    'tenant' clears the owner; 'personal' keeps the existing owner and is
    rejected when the agent has none (there is no owner field to assign).
    """
    if new_visibility is None:
        return
    value = new_visibility.strip().lower()
    if value == AGENT_VISIBILITY_TENANT:
        agent.visibility = AGENT_VISIBILITY_TENANT
        agent.owner_user_id = None
        return
    if getattr(agent, "owner_user_id", None) is None:
        raise HTTPException(422, "A personal agent needs an owner; this agent has none")
    agent.visibility = value


async def _personal_connectors_for_ids(
    session: Any,
    tenant_id: _uuid.UUID,
    connector_ids: list[str] | None,
) -> list[Any]:
    """Owned (personal) Connector rows referenced by ``connector_ids``.

    Ids are connector names (``registry-<name>`` or bare), Connector UUIDs, or
    ConnectorConfig UUIDs — the same shapes ``_resolve_connector_configs``
    accepts. Shared connectors (no owner) never restrict a link, so only
    owned rows are loaded.
    """
    from sqlalchemy import or_

    from core.models.connector import Connector
    from core.models.connector_config import ConnectorConfig

    names: set[str] = set()
    uuids: set[_uuid.UUID] = set()
    for raw_id in connector_ids or []:
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        name = raw_id.strip().removeprefix("registry-")
        names.add(name)
        try:
            uuids.add(_uuid.UUID(name))
        except (TypeError, ValueError):
            pass
    if not names:
        return []
    matches = [Connector.name.in_(sorted(names))]
    if uuids:
        matches.append(Connector.id.in_(sorted(uuids, key=str)))
        matches.append(
            Connector.name.in_(
                select(ConnectorConfig.connector_name).where(
                    ConnectorConfig.tenant_id == tenant_id,
                    ConnectorConfig.id.in_(sorted(uuids, key=str)),
                )
            )
        )
    result = await session.execute(
        select(Connector).where(
            Connector.tenant_id == tenant_id,
            Connector.owner_user_id.is_not(None),
            or_(*matches),
        )
    )
    return list(result.scalars().all())


def _connector_not_available(connector_names: list[str]) -> HTTPException:
    return HTTPException(
        403,
        detail={
            "error": "connector_not_available_to_agent",
            "message": ("A personal connector can only be linked to a personal agent owned by the same user."),
            "connectors": sorted(set(connector_names)),
        },
    )


async def _assert_connector_links_allowed(
    session: Any,
    tenant_id: _uuid.UUID,
    connector_ids: list[str] | None,
    *,
    agent_visibility: str,
    agent_owner_user_id: _uuid.UUID | None,
    caller: Caller,
) -> None:
    """Bug sheet 2026-09-14 rows 17/19/22: refuse linking a personal connector
    to an agent that another user's (or a shared) run could execute, and
    refuse a non-admin linking a connector they cannot see."""
    if not connector_ids:
        return
    denied: list[str] = []
    for connector in await _personal_connectors_for_ids(session, tenant_id, connector_ids):
        if not can_view_connector(connector, caller) or not connector_link_allowed(
            connector, agent_visibility, agent_owner_user_id
        ):
            denied.append(str(connector.name))
    if denied:
        raise _connector_not_available(denied)


def _validate_authorized_tools(tools: list[str]) -> list[str]:
    """Validate that every tool in the list exists in the connector tool_index.

    Returns a list of invalid tool names. Empty list means all tools are valid.
    """
    from core.langgraph.tool_adapter import _build_tool_index

    index = _build_tool_index(include_connector_aliases=True)
    return [t for t in tools if t not in index]


async def _validate_selected_tools(tools: list[str], tenant_id: str, connector_ids: list[str]) -> list[str]:
    from core.remote_mcp import catalog, tool_ref

    invalid = _validate_authorized_tools(tools)
    if not any(tool.startswith("mcp_") for tool in tools):
        return invalid
    remote = await catalog(tenant_id, connector_ids)
    allowed = {tool_ref(name, tool["name"]) for name, descriptors in remote.items() for tool in descriptors}
    return [tool for tool in invalid if tool not in allowed]


def _enforce_hitl_condition_on_save(condition: str | None, *, surface: str) -> None:
    """Refuse a HITL condition outside the grammar when validation rejects.

    Mode comes from ``AGENTICORG_HITL_CONDITION_VALIDATION`` (off by default;
    ``warn`` logs and counts instead of refusing).
    """
    from core.config import settings
    from core.langgraph.hitl_condition import screen_condition_on_save

    failure = screen_condition_on_save(condition, mode=settings.hitl_condition_validation, surface=surface)
    if failure is not None:
        raise HTTPException(
            422,
            detail={
                "error": "invalid_hitl_condition",
                "reason": failure.reason,
                "message": f"HITL condition cannot be evaluated: {failure.detail}",
            },
        )


def _tool_ref_matches(tool_ref: str, expected_tool: str) -> bool:
    raw = str(tool_ref or "").strip()
    expected = str(expected_tool or "").strip()
    if not raw or not expected:
        return False
    if raw == expected:
        return True
    if ":" in raw and not raw.startswith("tool:"):
        return raw.split(":", 1)[1] == expected
    if "__" in raw:
        return raw.split("__", 1)[1] == expected
    return False


def _is_tool_authorized(authorized_tools: list[str], expected_tool: str) -> bool:
    return any(_tool_ref_matches(tool_ref, expected_tool) for tool_ref in authorized_tools or [])


def _effective_shadow_accuracy_floor(agent: Agent) -> Decimal:
    floor = agent.shadow_accuracy_floor or Decimal("0")
    return max(Decimal(str(floor)), _MIN_PRODUCTION_SHADOW_ACCURACY)


def _agent_below_production_floor(agent: Agent) -> bool:
    if agent.shadow_accuracy_current is None:
        return False
    return Decimal(str(agent.shadow_accuracy_current)) < _effective_shadow_accuracy_floor(agent)


def _active_agent_below_production_floor(agent: Agent) -> bool:
    return agent.status == "active" and _agent_below_production_floor(agent)


def _derive_default_tools(
    agent_type: str,
    domain: str | None,
    connector_names: list[str] | None,
) -> list[str]:
    """Return the default authorized-tools list for ``agent_type``.

    When ``connector_names`` is provided, the result is the intersection
    of the static agent-type/domain defaults and the tools actually
    offered by those connectors — so an ``ap_processor`` picked with the
    ``tally`` connector only gets tools Tally supports, and the LLM
    tool-surface never drifts past what the agent's linked connectors
    can execute.

    When ``connector_names`` is provided but yields no intersection
    (a connector the type has no mapped defaults for), we fall back to
    the union of the connectors' tools.  When no ``connector_names`` are
    given, the agent gets NO tools (bug sheet #46, 2026-09-14): the
    static defaults describe what a connector *could* offer, and handing
    them to an agent with nothing linked advertised a tool surface that
    the gateway could never execute.

    This is the single source of truth used by both ``POST /agents``
    auto-population and ``GET /agents/default-tools/{type}``.
    """
    from core.langgraph.tool_adapter import _build_tool_index

    static_defaults = _AGENT_TYPE_DEFAULT_TOOLS.get(
        agent_type,
        _DOMAIN_DEFAULT_TOOLS.get(domain or "", []),
    )

    if not connector_names:
        return []

    connector_index = _build_tool_index(connector_names=connector_names)
    connector_tool_names = set(connector_index.keys())
    # A connector-qualified default (``jira:create_issue``) survives only
    # when that connector is among ``connector_names`` and registers the
    # tool; an unknown connector or tool never matches (fail closed).
    qualified_names = (
        set(_build_tool_index(connector_names=connector_names, include_connector_aliases=True))
        if any(":" in t for t in static_defaults)
        else set()
    )

    intersected = [t for t in static_defaults if (t in qualified_names if ":" in t else t in connector_tool_names)]
    if intersected:
        return intersected

    # No overlap — the user picked a connector whose tools we don't have
    # a static mapping for. Return the connector tools directly so the
    # agent at least sees something runnable.
    return sorted(connector_tool_names)


async def _record_cost_ledger(
    tid: _uuid.UUID,
    agent_id: _uuid.UUID,
    perf: dict,
    *,
    count_zero_usage_task: bool = False,
    count_task: bool = True,
) -> bool:
    """Upsert today's ``AgentCostLedger`` row (unique on tenant+agent+date).

    Shared by ``POST /agents/{id}/run`` and ``POST /chat/query`` (bug sheet
    #28, 2026-09-14: interactive chat turns never reached the ledger, so
    budgets and cost dashboards under-counted every agent used from chat).

    Returns False after logging when the write fails; callers decide how
    to surface that (run flags ``budget_tracking_failed``, chat continues).
    With ``count_zero_usage_task`` a turn that reported no tokens still
    counts as a task; otherwise zero-usage runs write nothing (legacy).
    ``count_task=False`` adds usage to a task already counted (a debug step
    of a run paused at a breakpoint).
    """
    try:
        perf = perf if isinstance(perf, dict) else {}
        cost_usd = float(perf.get("llm_cost_usd") or 0)
        tokens_used = int(perf.get("llm_tokens_used") or 0)
    except (TypeError, ValueError):
        # A malformed usage report still counts the task; it just carries no
        # tokens/cost rather than failing the caller.
        cost_usd, tokens_used = 0.0, 0
    if cost_usd <= 0 and tokens_used <= 0 and not count_zero_usage_task:
        return True
    try:
        today = datetime.now(UTC).date()
        async with get_tenant_session(tid) as session:
            existing = await session.execute(
                select(AgentCostLedger).where(
                    AgentCostLedger.agent_id == agent_id,
                    AgentCostLedger.tenant_id == tid,
                    AgentCostLedger.period_date == today,
                )
            )
            ledger = existing.scalar_one_or_none()
            if ledger:
                ledger.token_count = (ledger.token_count or 0) + tokens_used
                ledger.cost_usd = float(ledger.cost_usd or 0) + cost_usd
                ledger.task_count = (ledger.task_count or 0) + (1 if count_task else 0)
            else:
                session.add(
                    AgentCostLedger(
                        agent_id=agent_id,
                        tenant_id=tid,
                        cost_usd=cost_usd,
                        token_count=tokens_used,
                        task_count=1 if count_task else 0,
                        period_date=today,
                    )
                )
            # FinOps: the same cost, attributed (core/finops/attribution.py).
            bound = cost_attribution.current() if cost_attribution.enabled() else None
            if bound is not None:
                await cost_attribution.ledger_add(session, tid, bound, tokens=tokens_used, cost_usd=cost_usd)
    except (OSError, RuntimeError, SQLAlchemyError, TypeError, ValueError) as exc:
        logger.error(
            "cost_ledger_write_failed",
            agent_id=str(agent_id),
            error=str(exc),
        )
        return False
    return True


# ──────────────────────────────────────────────────────────────────
# Connector config resolver (Ramesh/Uday 2026-04-27 — Shadow Accuracy fix)
# Ramesh/Uday 2026-04-28 — sibling-route sweep added below for chat,
# MCP, and A2A which previously called langgraph_run with no
# connector_config and reproduced the same shadow-accuracy 40%.
# ──────────────────────────────────────────────────────────────────


async def _monthly_budget_refusal(tid: _uuid.UUID, agent_id: _uuid.UUID, cost_controls: Any) -> dict | None:
    """The ``budget_exceeded`` result when the agent's monthly cost cap is spent, else ``None``.

    The debugging console's steps check the cap a run checks (the run route
    keeps its own copy of this check, with the same lock and window).
    """
    monthly_cap = cost_controls.get("monthly_cost_cap_usd", 0) if isinstance(cost_controls, dict) else 0
    if not monthly_cap or monthly_cap <= 0:
        return None
    # P3.1: Use a Postgres advisory lock keyed on agent_id to serialize
    # concurrent budget checks. Without this, two requests could both see
    # spend < cap and both proceed, causing overspend.
    async with get_tenant_session(tid) as session:
        from sqlalchemy import func as sqlfunc
        from sqlalchemy import text as sqltext

        # Acquire advisory lock for this agent (auto-released at txn end)
        # pg_advisory_xact_lock(int8) — use hash of UUID as the key
        lock_key = abs(hash(str(agent_id))) % (2**31)
        await session.execute(sqltext("SELECT pg_advisory_xact_lock(:k)"), {"k": lock_key})

        month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
        spent_result = await session.execute(
            select(sqlfunc.coalesce(sqlfunc.sum(AgentCostLedger.cost_usd), 0)).where(
                AgentCostLedger.agent_id == agent_id,
                AgentCostLedger.period_date >= month_start,
            )
        )
        monthly_spent = float(spent_result.scalar() or 0)
        if monthly_spent >= monthly_cap:
            return {
                "task_id": f"msg_{_uuid.uuid4().hex[:12]}",
                "agent_id": str(agent_id),
                "status": "budget_exceeded",
                "error": {
                    "code": "E1008",
                    "message": f"Monthly budget exceeded: ${monthly_spent:.2f} / ${monthly_cap:.2f}",
                },
                "output": {},
                "confidence": 0,
                "reasoning_trace": [f"Budget check: ${monthly_spent:.2f} >= cap ${monthly_cap:.2f}"],
            }
    return None


async def _resolve_agent_connector_ids_for_type(
    tenant_id: str,
    agent_type: str,
    company_id: str | _uuid.UUID | None = None,
) -> list[str]:
    """Find connector_ids for the first active/shadow agent matching agent_type.

    Used by routes that don't have an agent_id (chat-by-domain, MCP,
    A2A). When multiple agents of the same type exist, this picks the
    one most likely to have working credentials — active before shadow,
    shadow before any other status.

    Returns ``[]`` when no matching agent is found, which causes the
    downstream resolver to short-circuit and pass an empty config (the
    legacy behaviour) rather than crash.
    """
    if not agent_type:
        return []

    import uuid as _uuid

    try:
        tid = _uuid.UUID(tenant_id) if isinstance(tenant_id, str) else tenant_id
    except (TypeError, ValueError):
        return []

    try:
        company_uuid = (
            company_id if isinstance(company_id, _uuid.UUID) else _uuid.UUID(str(company_id)) if company_id else None
        )
    except (TypeError, ValueError):
        return []

    row = await _select_agent_for_type(tid, agent_type, company_uuid)
    return list(getattr(row, "connector_ids", None) or []) if row is not None else []


async def _select_agent_for_type(
    tid: _uuid.UUID,
    agent_type: str,
    company_uuid: _uuid.UUID | None,
) -> Any:
    """The shared agent of ``agent_type`` that routes without an agent id run as.

    Active before shadow before anything else; never a personal agent.
    Returns ``None`` when there is none; raises ``RuntimeError`` when the
    lookup fails or the company does not belong to the tenant.
    """
    from sqlalchemy import case, select

    from core.database import get_tenant_session
    from core.models.agent import Agent
    from core.models.company import Company

    tenant_id = str(tid)
    try:
        async with get_tenant_session(tid) as session:
            if company_uuid is not None:
                company_result = await session.execute(
                    select(Company.id).where(
                        Company.id == company_uuid,
                        Company.tenant_id == tid,
                    )
                )
                if company_result.scalar_one_or_none() is None:
                    raise RuntimeError("Company scope does not belong to tenant")
            status_priority = case(
                (Agent.status == "active", 0),
                (Agent.status == "shadow", 1),
                else_=2,
            )
            row = (
                await session.execute(
                    select(Agent)
                    .where(
                        Agent.tenant_id == tid,
                        Agent.agent_type == agent_type,
                        (Agent.company_id == company_uuid if company_uuid is not None else Agent.company_id.is_(None)),
                        # Bug sheet 2026-09-14 rows 19/22: automatic selection
                        # never lands on anyone's personal agent.
                        shared_agents_only_clause(Agent),
                    )
                    .order_by(status_priority)
                    .limit(1)
                )
            ).scalar_one_or_none()
            return row
    except (RuntimeError, SQLAlchemyError) as exc:
        logger.warning(
            "resolve_agent_connector_ids_failed",
            tenant_id=str(tenant_id),
            agent_type=agent_type,
            error=str(exc),
        )
        raise RuntimeError("Failed to resolve agent connector bindings") from exc


async def _resolve_run_grant_for_type(
    *,
    tenant_id: str,
    agent_type: str,
    company_id: str | _uuid.UUID | None,
    caller_token: str | None,
    caller_agent_id: str | None,
    runtime: str,
) -> RunGrant:
    """PRD F-1 run grant for routes that run an agent *type* (A2A, MCP).

    The run executes as the shared agent of that type the routes take
    connector bindings from, so its grant is that agent's. A caller token
    issued to that same agent is used as the grant; a caller token for any
    other agent is kept alongside it and both must allow every tool call. With
    no such agent, or a failed lookup, the run agent has no grant: every tool
    call is recorded (warn) or refused (deny).
    """
    mode = await resolve_enforcement_mode(tenant_id)
    if mode is EnforcementMode.OFF:
        return await resolve_run_grant(
            tenant_id=tenant_id, agent_id="", supplied_token=caller_token, mode=mode, runtime=runtime
        )
    try:
        tid = _uuid.UUID(str(tenant_id))
        company_uuid = (
            company_id if isinstance(company_id, _uuid.UUID) else _uuid.UUID(str(company_id)) if company_id else None
        )
        row = await _select_agent_for_type(tid, agent_type, company_uuid)
    except (RuntimeError, TypeError, ValueError) as exc:
        logger.warning("grant_resolution_type_lookup_failed", agent_type=agent_type, error_type=type(exc).__name__)
        return RunGrant(
            mode=mode,
            source="none",
            missing_sub_reason="lookup_failed",
            caller_token=(caller_token or "").strip(),
            caller_agent_id=str(caller_agent_id or ""),
        )
    config = getattr(row, "config", None) or {} if row is not None else {}
    grantex = config.get("grantex") if isinstance(config, dict) else None
    return await resolve_run_grant(
        tenant_id=tenant_id,
        agent_id=str(row.id) if row is not None else "",
        grantex_config=(grantex if isinstance(grantex, dict) else {}) if row is not None else None,
        mode=mode,
        runtime=runtime,
        caller_token=caller_token,
        caller_agent_id=caller_agent_id,
    )


async def _tenant_global_connector_config(
    tid: _uuid.UUID,
    *,
    connector_name: str | None = None,
    config_id: _uuid.UUID | None = None,
) -> Any | None:
    """The tenant-global ``ConnectorConfig`` (``company_id IS NULL``) by name or id, or None.

    BUG-01 (bug sheet 2026-09-21) precedence for a company-bound agent is the exact
    ``(tenant, company, connector)`` binding, then this tenant-global binding, and never
    another company's. ``connector_configs`` RLS (``v6z6``) shows a session only the rows of
    its exact company context, so a company-scoped session can never see a tenant-global
    row. This lookup therefore opens a tenant-scoped session (no company context), whose
    policy shows exactly the tenant-global rows of this tenant and no company's rows.
    """
    from core.models.connector_config import ConnectorConfig

    if (connector_name is None) == (config_id is None):
        raise ValueError("pass exactly one of connector_name or config_id")
    query = select(ConnectorConfig).where(
        ConnectorConfig.tenant_id == tid,
        ConnectorConfig.company_id.is_(None),
    )
    if connector_name is not None:
        query = query.where(ConnectorConfig.connector_name == connector_name)
    else:
        query = query.where(ConnectorConfig.id == config_id)
    async with get_tenant_session(tid) as tenant_session:
        return (await tenant_session.execute(query)).scalar_one_or_none()


async def _resolve_connector_configs(
    tenant_id: str,
    connector_ids: list[str],
    agent_level_config: dict[str, Any] | None = None,
    company_id: str | _uuid.UUID | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Resolve an agent's ``connector_ids`` into (merged_config, resolved_names).

    Same lookup contract as :func:`_load_connector_configs_for_agent`,
    but additionally returns the list of connector_names that actually
    resolved to a live ``ConnectorConfig`` for this tenant. The runtime
    uses that list as the **fail-closed allow-list** for the tool
    index (BUG-08, RU-May01 verification): if an agent declares
    ``connector_ids=["registry-zoho_books"]`` but no matching
    ConnectorConfig exists for the tenant, ``resolved_names`` is empty
    and the tool index is built empty too — no fall-through to
    globally-registered connectors that happen to expose
    ``list_invoices``.
    """
    from core.remote_mcp import CATALOG_KEY, catalog

    agent_level_config = dict(agent_level_config or {})
    agent_level_config.pop(CATALOG_KEY, None)
    if not connector_ids:
        return agent_level_config, []

    import json as _json
    import uuid as _uuid

    from sqlalchemy import select

    from core.database import get_tenant_session
    from core.models.company import Company
    from core.models.connector_config import ConnectorConfig

    try:
        tid = _uuid.UUID(tenant_id) if isinstance(tenant_id, str) else tenant_id
    except (TypeError, ValueError):
        logger.warning(
            "load_connector_configs_invalid_tenant",
            tenant_id=str(tenant_id),
        )
        return dict(agent_level_config or {}), []

    try:
        company_uuid = (
            company_id if isinstance(company_id, _uuid.UUID) else _uuid.UUID(str(company_id)) if company_id else None
        )
    except (TypeError, ValueError):
        logger.warning("load_connector_configs_invalid_company", company_id=str(company_id))
        return {}, []

    if company_uuid is not None:
        async with get_tenant_session(tid) as tenant_session:
            company_result = await tenant_session.execute(
                select(Company.id).where(
                    Company.id == company_uuid,
                    Company.tenant_id == tid,
                )
            )
            if company_result.scalar_one_or_none() is None:
                raise RuntimeError("Company scope does not belong to tenant")

    from core.langgraph.tool_adapter import CONNECTOR_CONFIGS_BY_NAME_KEY

    safe_agent_cfg: dict[str, Any] = {
        k: v
        for k, v in (agent_level_config or {}).items()
        if k not in {CATALOG_KEY, CONNECTOR_CONFIGS_BY_NAME_KEY}
    }
    per_connector: dict[str, dict[str, Any]] = {}
    resolved_names: list[str] = []
    native_connector_ids: set[str] = set()
    failed_connectors: list[str] = []
    async with get_tenant_session(tid, company_uuid) as session:
        for raw_id in connector_ids:
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            connector_name = raw_id.strip().removeprefix("registry-")
            try:
                cc_result = await session.execute(
                    select(ConnectorConfig).where(
                        ConnectorConfig.tenant_id == tid,
                        (
                            ConnectorConfig.company_id == company_uuid
                            if company_uuid is not None
                            else ConnectorConfig.company_id.is_(None)
                        ),
                        ConnectorConfig.connector_name == connector_name,
                    )
                )
                cc = cc_result.scalar_one_or_none()

                # Prefer a company binding, then use the tenant-global
                # binding. Never fall through to another company. The
                # tenant-global row is read in a tenant-scoped session: this
                # company-scoped session cannot see it under v6z6 RLS.
                if cc is None and company_uuid is not None:
                    cc = await _tenant_global_connector_config(tid, connector_name=connector_name)

                # RU-May01-BUG-03: ``connector_ids`` historically stored
                # connector NAME strings (``"zoho_books"``). Some agents
                # (created via direct PATCH or older flows) instead store
                # the ConnectorConfig **UUID primary key** as the value
                # (``"a7e25e67-…"``). The name-based lookup above returns
                # None and the connector was silently skipped — every
                # tool then ran with empty config and failed.
                #
                # Fallback: if the value parses as a UUID, retry the
                # lookup keyed on ConnectorConfig.id. Lookup failures
                # for non-UUID strings are expected (the value really
                # was a name and the row genuinely doesn't exist).
                if cc is None:
                    try:
                        row_uuid = _uuid.UUID(connector_name)
                    except (ValueError, AttributeError):
                        logger.info(
                            "connector_config_not_found",
                            tenant_id=str(tid),
                            connector=connector_name,
                        )
                        continue
                    cc_result = await session.execute(
                        select(ConnectorConfig).where(
                            ConnectorConfig.tenant_id == tid,
                            (
                                ConnectorConfig.company_id == company_uuid
                                if company_uuid is not None
                                else ConnectorConfig.company_id.is_(None)
                            ),
                            ConnectorConfig.id == row_uuid,
                        )
                    )
                    cc = cc_result.scalar_one_or_none()
                    if cc is None and company_uuid is not None:
                        cc = await _tenant_global_connector_config(tid, config_id=row_uuid)
                    if cc is None:
                        logger.info(
                            "connector_config_not_found_by_uuid",
                            tenant_id=str(tid),
                            connector_uuid=str(row_uuid),
                        )
                        continue
                    logger.info(
                        "connector_config_found_by_uuid",
                        tenant_id=str(tid),
                        connector_uuid=str(row_uuid),
                        connector_name=cc.connector_name,
                    )
                # Remote credentials remain per connector and are reloaded at dispatch.
                if cc.connector_name.startswith("mcp_"):
                    resolved_names.append(cc.connector_name)
                    continue
                native_connector_ids.add(raw_id)
                conn_cfg: dict[str, Any] = {}
                # Non-secret config (URLs, options).
                if cc.config:
                    conn_cfg.update(cc.config)
                # Encrypted credentials — same shape as gateway.py:241+.
                if cc.credentials_encrypted:
                    creds = cc.credentials_encrypted
                    if isinstance(creds, str):
                        creds = _json.loads(creds)
                    if isinstance(creds, dict) and "_encrypted" in creds:
                        from core.crypto import connector_config_aad, decrypt_for_tenant_async

                        row_tenant = getattr(cc, "tenant_id", None) or tid
                        row_company = getattr(cc, "company_id", None)
                        row_connector = getattr(cc, "connector_name", None) or connector_name
                        aad = connector_config_aad(row_tenant, row_company, str(row_connector))
                        raw = await decrypt_for_tenant_async(
                            creds["_encrypted"],
                            tenant_id=row_tenant,
                            aad=aad,
                        )
                        creds = _json.loads(raw)
                    if isinstance(creds, dict):
                        conn_cfg.update(creds)
                conn_cfg.pop(CATALOG_KEY, None)
                conn_cfg.pop(CONNECTOR_CONFIGS_BY_NAME_KEY, None)
                if safe_agent_cfg:
                    conn_cfg.update(safe_agent_cfg)
                canonical = cc.connector_name or connector_name
                per_connector[canonical] = conn_cfg
                # Record the connector name that actually resolved so the
                # caller can use it as the BUG-08 fail-closed allow-list.
                if cc.connector_name and cc.connector_name not in resolved_names:
                    resolved_names.append(cc.connector_name)
            except (RuntimeError, SQLAlchemyError, TypeError, ValueError) as exc:
                logger.warning(
                    "connector_config_load_failed",
                    tenant_id=str(tid),
                    connector=connector_name,
                    error=str(exc),
                )
                failed_connectors.append(connector_name)

    if failed_connectors:
        raise RuntimeError("Failed to load connector configuration for " + ", ".join(sorted(set(failed_connectors))))

    # Single-connector agents keep a flat config dict for backward compatibility;
    # multi-connector agents isolate each connector's credentials under its own
    # key so overlapping keys (api_key, access_token, client_secret, base_url)
    # never overwrite or leak across connectors.
    if len(per_connector) == 0:
        merged: dict[str, Any] = dict(safe_agent_cfg)
    elif len(per_connector) == 1:
        merged = dict(next(iter(per_connector.values())))
    else:
        merged = {**safe_agent_cfg, CONNECTOR_CONFIGS_BY_NAME_KEY: per_connector}

    # Never accept an agent-supplied catalog or credentials as remote authority.
    merged.pop(CATALOG_KEY, None)
    remote = await catalog(str(tid), [value for value in connector_ids if value not in native_connector_ids])
    if remote:
        merged[CATALOG_KEY] = remote
        resolved_names.extend(name for name in remote if name not in resolved_names)
    return merged, resolved_names


async def _load_connector_configs_for_agent(
    tenant_id: str,
    connector_ids: list[str],
    agent_level_config: dict[str, Any] | None = None,
    company_id: str | _uuid.UUID | None = None,
) -> dict[str, Any]:
    """Backward-compatible wrapper around :func:`_resolve_connector_configs`.

    Returns just the merged config dict, preserving the contract used by
    a2a.py / chat.py / mcp.py call sites. New runtime callers should use
    ``_resolve_connector_configs`` directly so they can plumb the
    resolved connector names through to the tool index for BUG-08
    fail-closed dispatch.
    """
    merged, _names = await _resolve_connector_configs(
        tenant_id=tenant_id,
        connector_ids=connector_ids,
        agent_level_config=agent_level_config,
        company_id=company_id,
    )
    return merged


def _required_connector_ids_for_agent(agent: Any) -> list[str]:
    """Connectors that must be healthy before this agent can go active.

    Uday CA-Firms 17-May reopen root cause: the activation gate received
    the agent's *full* ``connector_ids`` — every connector any authorized
    tool references. CA pack agents reference income_tax_india / tally /
    gstn / sendgrid in addition to zoho_books, so promotion failed with
    ``missing_connector_config`` on a Zoho-Books-only tenant, which is the
    exact configuration the CA pack is documented to support.

    Resolution order (fail-closed at every step):

    1. Pack agents — re-derive the declared required subset live from the
       static pack definition. This heals already-provisioned agents at
       gate time, with no data backfill or resync required.
    2. Persisted ``config["required_connector_ids"]`` written by a
       post-fix pack sync.
    3. Fall back to the full ``connector_ids``. Every hand-built agent and
       every pack that declares nothing keeps the original behaviour:
       activation gates on the complete linked connector set.

    Narrowing the *activation* gate does not widen the runtime trust
    boundary — runtime calls to unconfigured connectors stay fail-closed
    at tool-dispatch time (see tests/regression/test_bug_08_tool_gateway_
    fail_closed.py).
    """
    cfg = agent.config if isinstance(getattr(agent, "config", None), dict) else {}
    full = [str(cid) for cid in (getattr(agent, "connector_ids", None) or []) if cid]
    full_set = set(full)

    pack_install = cfg.get("pack_install")
    pack_name = pack_install.get("pack_name") if isinstance(pack_install, dict) else None
    if pack_name:
        try:
            from core.agents.packs.installer import (
                required_connectors_for_pack_agent,
            )

            declared = required_connectors_for_pack_agent(
                str(pack_name),
                str(getattr(agent, "agent_type", "") or ""),
            )
        # enterprise-gate: broad-except-ok reason=pack-resolve-failure-falls-closed-to-full-connector-set
        except Exception:
            logger.warning(
                "required_connector_resolve_failed",
                agent_id=str(getattr(agent, "id", "")),
                pack_name=str(pack_name),
            )
            declared = None
        if declared:
            scoped = [cid for cid in declared if cid in full_set] if full_set else list(declared)
            if scoped:
                return scoped

    persisted = cfg.get("required_connector_ids")
    if isinstance(persisted, list):
        scoped = [str(cid) for cid in persisted if cid]
        if scoped:
            return scoped

    return full


# ── GET /agents/default-tools/{agent_type} ───────────────────────────────────
async def _assert_connectors_ready_for_activation(
    session: Any,
    tenant_id: _uuid.UUID,
    connector_ids: list[str] | None,
    company_id: _uuid.UUID | None = None,
) -> None:
    """Block active status unless every linked connector is truly ready."""
    if not connector_ids:
        return

    import json as _json

    from core.crypto import connector_config_aad, decrypt_for_tenant_async
    from core.models.connector import Connector
    from core.models.connector_config import ConnectorConfig

    not_ready: list[dict[str, str]] = []
    for raw_id in connector_ids:
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        raw = raw_id.strip()
        connector_name = raw.removeprefix("registry-")

        cc = (
            await session.execute(
                select(ConnectorConfig).where(
                    ConnectorConfig.tenant_id == tenant_id,
                    (
                        ConnectorConfig.company_id == company_id
                        if company_id is not None
                        else ConnectorConfig.company_id.is_(None)
                    ),
                    ConnectorConfig.connector_name == connector_name,
                )
            )
        ).scalar_one_or_none()
        if cc is None and company_id is not None:
            # BUG-01 step 2, read outside this company-scoped session (v6z6 RLS hides it here).
            cc = await _tenant_global_connector_config(tenant_id, connector_name=connector_name)
        if cc is None:
            try:
                cc_uuid = _uuid.UUID(connector_name)
            except (TypeError, ValueError):
                cc_uuid = None
            if cc_uuid is not None:
                cc = (
                    await session.execute(
                        select(ConnectorConfig).where(
                            ConnectorConfig.tenant_id == tenant_id,
                            (
                                ConnectorConfig.company_id == company_id
                                if company_id is not None
                                else ConnectorConfig.company_id.is_(None)
                            ),
                            ConnectorConfig.id == cc_uuid,
                        )
                    )
                ).scalar_one_or_none()
                if cc is None and company_id is not None:
                    cc = await _tenant_global_connector_config(tenant_id, config_id=cc_uuid)

        if cc is None:
            not_ready.append({"connector": connector_name, "reason": "missing_connector_config"})
            continue

        connector_name = str(cc.connector_name)
        connector = (
            await session.execute(
                select(Connector).where(
                    Connector.tenant_id == tenant_id,
                    Connector.name == connector_name,
                )
            )
        ).scalar_one_or_none()
        if connector is None or str(connector.status or "").lower() != "active":
            not_ready.append({"connector": connector_name, "reason": "connector_not_active"})
            continue
        if str(cc.status or "").lower() != "configured":
            not_ready.append({"connector": connector_name, "reason": "connector_config_not_configured"})
            continue
        if str(cc.health_status or "").lower() != "healthy":
            not_ready.append({"connector": connector_name, "reason": "connector_health_not_healthy"})
            continue

        creds = cc.credentials_encrypted or {}
        if isinstance(creds, str):
            creds = _json.loads(creds)
        encrypted = creds.get("_encrypted") if isinstance(creds, dict) else None
        if not encrypted:
            not_ready.append({"connector": connector_name, "reason": "missing_encrypted_credentials"})
            continue
        row_tenant = getattr(cc, "tenant_id", None) or tenant_id
        row_company = getattr(cc, "company_id", None)
        aad = connector_config_aad(row_tenant, row_company, connector_name)
        try:
            decrypted = _json.loads(
                await decrypt_for_tenant_async(
                    encrypted,
                    tenant_id=row_tenant,
                    aad=aad,
                )
            )
        except (RuntimeError, TypeError, ValueError):
            not_ready.append({"connector": connector_name, "reason": "credentials_not_decryptable"})
            continue
        if (
            connector_name == "zoho_books"
            and str(cc.auth_type or "").lower() == "oauth2"
            and not decrypted.get("refresh_token")
        ):
            not_ready.append({"connector": connector_name, "reason": "missing_refresh_token"})

    if not_ready:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "connector_not_ready_for_activation",
                "message": "Agents can become active only when all linked connectors are healthy and refreshable.",
                "connectors": not_ready,
            },
        )


async def _assert_connectors_ready_for_dispatch(
    session: Any,
    tenant_id: _uuid.UUID,
    connector_ids: list[str] | None,
    company_id: _uuid.UUID | None = None,
    *,
    agent_visibility: str = AGENT_VISIBILITY_TENANT,
    agent_owner_user_id: _uuid.UUID | None = None,
    linked_connector_ids: list[str] | None = None,
) -> None:
    """Block agent execution before tools run when required connectors are not ready.

    Bug sheet 2026-09-14 rows 17/19/22 (defence in depth): a personal
    connector may only be used by a personal agent owned by the connector's
    owner, whatever rows were linked before ownership existed. Callers that
    do not pass the agent's visibility get shared-agent semantics, so any
    personal connector is refused (fail closed). ``linked_connector_ids``
    adds connectors whose credentials the run resolves but whose readiness
    is not gated (the full list when ``connector_ids`` is a required subset).
    """
    ownership_ids = list(connector_ids or []) + list(linked_connector_ids or [])
    if ownership_ids:
        denied = [
            str(connector.name)
            for connector in await _personal_connectors_for_ids(session, tenant_id, ownership_ids)
            if not connector_link_allowed(connector, agent_visibility, agent_owner_user_id)
        ]
        if denied:
            raise _connector_not_available(denied)
    try:
        await _assert_connectors_ready_for_activation(
            session,
            tenant_id,
            connector_ids,
            company_id,
        )
    except HTTPException as exc:
        detail: dict[str, Any] = exc.detail if isinstance(exc.detail, dict) else {}
        connectors = detail.get("connectors")
        raise HTTPException(
            status_code=409,
            detail={
                "error": "connector_not_ready_for_dispatch",
                "message": (
                    "This agent cannot run because a required connector is not "
                    "authenticated, healthy, and refreshable. Go to Dashboard -> "
                    "Connectors, reconnect the connector, run its health check, "
                    "then retry the agent."
                ),
                "connectors": connectors or [],
            },
        ) from exc


@router.get("/agents/default-tools/{agent_type}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.tools.sensitive.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.default_tools.read",
)
async def get_default_tools(
    agent_type: str,
    domain: str | None = None,
    connector_ids: str | None = None,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Return the default authorized-tools list for ``agent_type``.

    Root-cause fix (2026-04-22 Codex review, UR-Bug-2 gap): the
    ``/agents/create`` UI called this route but the backend never
    implemented it, so every agent fell through to a client-side
    ``availableTools.slice(0, 5)`` guess. This endpoint now returns a
    real connector-aware default list:

    - If ``connector_ids`` is supplied (comma-separated connector names,
      tolerant of the ``registry-<name>`` UI prefix), defaults are
      intersected with the tools those connectors actually expose.
    - Otherwise the list is empty (bug sheet #46, 2026-09-14): with no
      connector linked there is nothing the gateway could execute, so the
      static type/domain maps are never handed out on their own.

    ``tenant_id`` is required so the route sits behind the same auth gate
    as the rest of ``/agents`` and the tenant-scoping is explicit.
    """
    _ = tenant_id  # Auth side-effect — value unused for derivation.
    conn_list: list[str] | None = None
    if connector_ids:
        conn_list = [c.strip() for c in connector_ids.split(",") if c.strip()]

    tools = _derive_default_tools(agent_type, domain, conn_list)
    return {"agent_type": agent_type, "tools": tools}


# ── POST /agents ─────────────────────────────────────────────────────────────
@router.post(
    "/agents",
    status_code=201,
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.write",
    rate_limit="agent-write",
    idempotency="not-idempotent-agent-create",
    audit_event="agents.create",
)
async def create_agent(
    body: AgentCreate,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    tid = _uuid.UUID(tenant_id)
    _enforce_hitl_condition_on_save(body.hitl_policy.condition, surface="agents_create")
    # Bug sheet 2026-09-14 rows 19/22/32/50: agents:write (route family) plus
    # the ownership rules. Admins create shared agents; permitted roles create
    # personal agents they own, inside their domains (developers: any domain).
    effective_caller = _effective_caller(caller, user_domains)
    requested_visibility = body.visibility if isinstance(getattr(body, "visibility", None), str) else None
    visibility, owner_user_id = resolve_new_agent_ownership(effective_caller, requested_visibility, body.domain)
    company_uuid = _parse_company_id(body.company_id)

    initial_status = body.initial_status or "shadow"
    # Maker-checker: the author of a prompt does not activate it in the same step.
    try:
        await prompt_activation.check_new_agent_status(_uuid.UUID(tenant_id), initial_status)
    except prompt_activation.ActivationError as exc:
        raise _activation_refused(exc) from None

    try:
        registry_approval.check_new_agent_status(initial_status)
    except registry_approval.ApprovalError as exc:
        raise _approval_refused(exc) from None

    # Auto-populate authorized tools based on agent type / domain when none provided.
    # When the caller supplied ``connector_ids`` but no explicit
    # ``authorized_tools``, derive defaults connector-aware (root-cause
    # fix for UR-Bug-1 downstream: a Gmail agent should default to Gmail
    # tools, not the static type map's union).
    tools = body.authorized_tools
    if not tools and body.use_default_tools:
        tools = _derive_default_tools(
            body.agent_type,
            body.domain,
            body.connector_ids or None,
        )
    connector_ids = (
        list(body.connector_ids)
        if body.connector_ids
        else list(_AGENT_TYPE_DEFAULT_CONNECTOR_IDS.get(body.agent_type, []))
        if body.use_default_tools
        else []
    )

    # Validate user-provided tools against the registry (skip for auto-populated)
    if body.authorized_tools and tools:
        try:
            invalid_tools = await _validate_selected_tools(tools, tenant_id, connector_ids)
            if invalid_tools:
                raise HTTPException(
                    422,
                    detail={
                        "error": "invalid_authorized_tools",
                        "invalid_tools": invalid_tools,
                        "message": (
                            f"The following tools do not exist in the connector registry: "
                            f"{', '.join(invalid_tools)}. "
                            f"Check tool names or register the required connectors first."
                        ),
                    },
                )
        except HTTPException:
            raise
        except (RuntimeError, TypeError, ValueError) as exc:
            logger.error(
                "tool_validation_failed",
                agent_type=body.agent_type,
                error=str(exc),
            )
            raise HTTPException(
                503,
                detail={
                    "error": "tool_registry_unavailable",
                    "message": (
                        "Could not verify the requested authorized tools. "
                        "Retry rather than creating an agent with unverified execution permissions."
                    ),
                },
            ) from exc

    async with get_tenant_session(tid) as session:
        if company_uuid is not None:
            company_exists = await session.execute(
                select(Company.id).where(Company.id == company_uuid, Company.tenant_id == tid)
            )
            if company_exists.scalar_one_or_none() is None:
                raise HTTPException(404, "Company not found")
        await _assert_connector_links_allowed(
            session,
            tid,
            connector_ids,
            agent_visibility=visibility,
            agent_owner_user_id=owner_user_id,
            caller=effective_caller,
        )
        if initial_status == "active":
            async with get_tenant_session(tid, company_uuid) as connector_session:
                await _assert_connectors_ready_for_activation(
                    connector_session,
                    tid,
                    connector_ids,
                    company_uuid,
                )
        # ── SET-008: Enforce shadow agent limit ────────────────────────
        #
        # Codex 2026-04-22 audit gap #7 — fail-closed on safety errors.
        # The previous body swallowed every exception ("Skip limit check
        # if query fails") so a DB hiccup would silently let the caller
        # exceed the shadow-agent budget. CLAUDE.md's non-negotiable
        # safety rules don't permit degrade-to-weaker-state on the
        # control plane. Missing tenant settings is a normal condition
        # (→ use defaults), but a real query failure must fail the
        # request rather than bypass the budget.
        if initial_status == "shadow":
            try:
                tenant_result = await session.execute(select(Tenant).where(Tenant.id == tid))
                tenant_row = tenant_result.scalar_one_or_none()
                stored = (tenant_row.settings or {}).get("fleet_limits") if tenant_row else None
                limits = FleetLimits(**stored) if stored else FleetLimits()
                shadow_count = (
                    await session.execute(
                        select(func.count(Agent.id)).where(Agent.tenant_id == tid, Agent.status == "shadow")
                    )
                ).scalar() or 0
                if shadow_count >= limits.max_shadow_agents:
                    raise HTTPException(
                        409,
                        detail=(f"Shadow limit reached ({shadow_count}/{limits.max_shadow_agents})"),
                    )
            except HTTPException:
                raise
            except (RuntimeError, SQLAlchemyError, TypeError, ValueError) as exc:
                logger.error(
                    "shadow_limit_check_failed",
                    tenant_id=str(tid),
                    error=str(exc),
                )
                raise HTTPException(
                    503,
                    detail=(
                        "Could not verify the tenant's shadow-agent budget. "
                        "Refusing to create agent rather than bypass the "
                        "limit silently. Retry when the control plane is "
                        "healthy."
                    ),
                ) from exc

        agent = Agent(
            tenant_id=tid,
            company_id=company_uuid,
            name=body.name,
            agent_type=body.agent_type,
            domain=body.domain,
            description=None,
            system_prompt_ref=body.system_prompt or "",
            system_prompt_text=body.system_prompt_text,
            prompt_variables=body.prompt_variables,
            llm_model=body.llm.model,
            llm_provider=body.llm.provider,
            llm_fallback=body.llm.fallback_model,
            llm_config=(
                {**body.llm.model_dump(), "routing": body.llm_routing} if body.llm_routing else body.llm.model_dump()
            ),
            confidence_floor=Decimal(str(body.confidence_floor)),
            hitl_condition=body.hitl_policy.condition,
            max_retries=body.max_retries,
            authorized_tools=tools,
            output_schema=body.output_schema,
            status=body.initial_status or "shadow",
            version="1.0.0",
            shadow_comparison_agent_id=(
                _uuid.UUID(body.shadow_comparison_agent) if body.shadow_comparison_agent else None
            ),
            shadow_min_samples=body.shadow_min_samples,
            shadow_accuracy_floor=Decimal(str(body.shadow_accuracy_floor)),
            cost_controls=body.cost_controls.model_dump(),
            scaling=body.scaling.model_dump(),
            ttl_hours=body.ttl_hours,
            # Virtual employee persona fields
            employee_name=body.employee_name or body.name,
            avatar_url=body.avatar_url,
            designation=body.designation,
            specialization=body.specialization,
            routing_filter=body.routing_filter,
            reporting_to=body.reporting_to,
            org_level=body.org_level or 0,
            parent_agent_id=(_uuid.UUID(body.parent_agent_id) if body.parent_agent_id else None),
            connector_ids=connector_ids,
            owner_user_id=owner_user_id,
            visibility=visibility,
        )
        session.add(agent)
        try:
            await session.flush()  # populate agent.id
        except IntegrityError as exc:
            # (tenant_id, agent_type, employee_name, version) is unique; a
            # repeat create surfaced as an opaque E1001 500.
            raise HTTPException(
                409,
                f"An agent named '{agent.employee_name}' of type '{agent.agent_type}' already exists",
            ) from exc

        # The prompt's first author, for the history and for maker-checker at activation.
        prompt_activation.record_initial_prompt(session, tid, agent, effective_caller.user_id)
        prompt_activation.record_created_active(session, tid, agent, effective_caller.user_id)

        # Create initial AgentVersion snapshot
        version_row = AgentVersion(
            tenant_id=tid,
            agent_id=agent.id,
            version=agent.version,
            system_prompt=body.system_prompt,
            authorized_tools=tools,
            hitl_policy=body.hitl_policy.model_dump(),
            llm_config=body.llm.model_dump(),
            confidence_floor=agent.confidence_floor,
            deployed_at=datetime.now(UTC),
        )
        session.add(version_row)

        # Audit log for agent creation
        audit_entry = AuditLog(
            tenant_id=tid,
            company_id=company_uuid,
            event_type="agent.create",
            actor_type="user",
            actor_id=str(effective_caller.user_id) if effective_caller.user_id else str(tid),
            agent_id=agent.id,
            resource_type="agent",
            resource_id=str(agent.id),
            action=f"Created agent '{agent.name}' ({agent.agent_type})",
            outcome="success",
        )
        session.add(audit_entry)

    # Auto-register on Grantex (non-blocking — failure doesn't block creation)
    grantex_info = None
    try:
        from auth.grantex_registration import register_agent

        grantex_info = await asyncio.to_thread(
            register_agent,
            name=agent.employee_name or agent.name,
            agent_type=agent.agent_type,
            domain=agent.domain,
            authorized_tools=tools,
            connector_names=[
                cid.strip().removeprefix("registry-")
                for cid in (body.connector_ids or [])
                if isinstance(cid, str) and cid.strip()
            ]
            or None,
        )
        if grantex_info:
            # Store Grantex metadata in agent config JSONB
            async with get_tenant_session(tid) as session:
                from sqlalchemy import update

                await session.execute(
                    update(Agent).where(Agent.id == agent.id).values(config={**agent.config, "grantex": grantex_info})
                )
    except (RuntimeError, SQLAlchemyError, TypeError, ValueError) as exc:
        logger.warning(
            "grantex_auto_registration_skipped",
            agent_id=str(agent.id),
            error=str(exc),
        )

    return {
        "id": str(agent.id),
        "agent_id": str(agent.id),
        "company_id": str(agent.company_id) if agent.company_id else None,
        "name": agent.name,
        "agent_type": agent.agent_type,
        "domain": agent.domain,
        "status": agent.status,
        "version": agent.version,
        **agent_ownership_fields(agent),
        "token_issued": True,
        "grantex_registered": grantex_info is not None,
        "grantex_did": grantex_info.get("grantex_did", "") if grantex_info else "",
    }


# ── GET /agents ──────────────────────────────────────────────────────────────
@router.get("/agents", response_model=PaginatedResponse)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.sensitive.list",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.list",
)
async def list_agents(
    domain: str | None = None,
    status: str | None = None,
    company_id: str | None = None,
    page: int = 1,
    per_page: int = 20,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    if page < 1:
        raise HTTPException(422, "page must be >= 1")
    per_page = min(max(per_page, 1), 100)

    tid = _uuid.UUID(tenant_id)
    company_uuid = _parse_company_id(company_id)
    # Bug sheet 2026-09-14 rows 19/22: shared agents in the caller's domains
    # plus the caller's own personal agents (admins: everything).
    visibility_filter = agent_visibility_clause(Agent, _effective_caller(caller, user_domains))
    async with get_tenant_session(tid) as session:
        query = select(Agent).where(Agent.tenant_id == tid)
        count_query = select(func.count()).select_from(Agent).where(Agent.tenant_id == tid)

        # RBAC domain + ownership filtering
        query = query.where(visibility_filter)
        count_query = count_query.where(visibility_filter)

        if domain:
            query = query.where(Agent.domain == domain)
            count_query = count_query.where(Agent.domain == domain)
        if status:
            query = query.where(Agent.status == status)
            count_query = count_query.where(Agent.status == status)
        else:
            query = query.where(Agent.status.notin_(["deleted", "error", "broken"]))
            count_query = count_query.where(Agent.status.notin_(["deleted", "error", "broken"]))
        if company_uuid is not None:
            query = query.where(Agent.company_id == company_uuid)
            count_query = count_query.where(Agent.company_id == company_uuid)

        total_result = await session.execute(count_query)
        total = total_result.scalar() or 0

        if total == 0 and company_uuid is not None and domain in (None, "finance"):
            from core.agents.packs.installer import (
                is_pack_installed_for_session,
                sync_company_pack_assets_for_session,
            )

            ca_pack_installed = await is_pack_installed_for_session(
                session,
                tid,
                "ca-firm",
            )
            if ca_pack_installed:
                company = (
                    await session.execute(
                        select(Company).where(
                            Company.id == company_uuid,
                            Company.tenant_id == tid,
                        )
                    )
                ).scalar_one_or_none()
                if company is not None:
                    await sync_company_pack_assets_for_session(
                        session,
                        tid,
                        "ca-firm",
                        company.id,
                        company.name,
                    )
                    await session.flush()
                    query = select(Agent).where(Agent.tenant_id == tid)
                    count_query = select(func.count()).select_from(Agent).where(Agent.tenant_id == tid)
                    query = query.where(visibility_filter)
                    count_query = count_query.where(visibility_filter)
                    if domain:
                        query = query.where(Agent.domain == domain)
                        count_query = count_query.where(Agent.domain == domain)
                    if status:
                        query = query.where(Agent.status == status)
                        count_query = count_query.where(Agent.status == status)
                    else:
                        query = query.where(Agent.status.notin_(["deleted", "error", "broken"]))
                        count_query = count_query.where(Agent.status.notin_(["deleted", "error", "broken"]))
                    query = query.where(Agent.company_id == company_uuid)
                    count_query = count_query.where(Agent.company_id == company_uuid)
                    total = (await session.execute(count_query)).scalar() or 0

        query = query.order_by(Agent.created_at.desc())
        query = query.offset((page - 1) * per_page).limit(per_page)
        result = await session.execute(query)
        agents = result.scalars().all()

    pages = max(1, (total + per_page - 1) // per_page)
    return PaginatedResponse(
        items=[_agent_to_dict(a) for a in agents],
        total=total,
        page=page,
        per_page=per_page,
        pages=pages,
    )


# ═══════════════════════════════════════════════════════════════════════════
# ORG TREE + CSV IMPORT — must be declared BEFORE /agents/{agent_id}
# ═══════════════════════════════════════════════════════════════════════════


@router.get("/agents/org-tree")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.sensitive.org_tree",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.org_tree.read",
)
async def get_org_tree(
    domain: str | None = None,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Return agents as a hierarchical org tree."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        # BUG-28: Filter out deleted/broken agents from the org chart.
        # Bug sheet 2026-09-14 rows 19/22: the org chart had no domain or
        # ownership filter at all; apply the same rule as GET /agents.
        query = select(Agent).where(
            Agent.tenant_id == tid,
            Agent.status.notin_(["deleted", "error", "broken"]),
            agent_visibility_clause(Agent, _effective_caller(caller, user_domains)),
        )
        if domain:
            query = query.where(Agent.domain == domain)
        query = query.order_by(Agent.org_level.asc(), Agent.created_at.asc())
        result = await session.execute(query)
        agents = result.scalars().all()

    agents_by_id: dict[str, dict] = {}
    for a in agents:
        grantex_config = (a.config or {}).get("grantex", {})
        agents_by_id[str(a.id)] = {
            "id": str(a.id),
            "name": a.name,
            "employee_name": a.employee_name,
            "designation": a.designation,
            "domain": a.domain,
            "agent_type": a.agent_type,
            "status": a.status,
            "avatar_url": a.avatar_url,
            "org_level": a.org_level,
            "parent_agent_id": str(a.parent_agent_id) if a.parent_agent_id else None,
            "specialization": a.specialization,
            "reporting_to": a.reporting_to,
            "grantex_did": grantex_config.get("grantex_did", ""),
            "grantex_agent_id": grantex_config.get("grantex_agent_id", ""),
            "node_type": "agent",  # "agent" or "human" — configurable per org
            "children": [],
        }

    roots: list[dict] = []
    for _aid, node in agents_by_id.items():
        pid = node.get("parent_agent_id")
        if pid and pid in agents_by_id:
            agents_by_id[pid]["children"].append(node)
        else:
            roots.append(node)

    return {"tree": roots, "flat_count": len(agents_by_id)}


# ── POST /agents/{id}/delegate — Grantex delegation ────────────────────────
@router.post("/agents/{agent_id}/delegate")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.delegate",
    rate_limit="agent-write",
    idempotency="idempotent-delegation-grant-update",
    audit_event="agents.delegate",
)
async def delegate_to_agent(
    agent_id: UUID,
    body: dict | None = None,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Set up Grantex delegation from parent to child agent.

    Creates a scoped grant where the parent delegates a subset of its
    scopes to the child agent in the org hierarchy.
    """
    if body is None:
        body = {}
    tid = _uuid.UUID(tenant_id)
    effective_caller = _effective_caller(caller, user_domains)

    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        child = result.scalar_one_or_none()
        if not child:
            raise HTTPException(404, "Agent not found")
        require_agent_visible(child, effective_caller)
        if not child.parent_agent_id:
            raise HTTPException(400, "Agent has no parent — cannot set up delegation")

        # Get parent's Grantex info
        parent_result = await session.execute(
            select(Agent).where(Agent.id == child.parent_agent_id, Agent.tenant_id == tid)
        )
        parent = parent_result.scalar_one_or_none()
        # Rows 19/22: the parent's grant is delegated, so it must be visible too.
        if not parent or not can_view_agent(parent, effective_caller):
            raise HTTPException(404, "Parent agent not found")

    parent_grantex = (parent.config or {}).get("grantex", {})
    child_grantex = (child.config or {}).get("grantex", {})

    if not parent_grantex.get("grantex_agent_id") or not child_grantex.get("grantex_agent_id"):
        return {
            "status": "skipped",
            "reason": "Parent or child not registered on Grantex",
        }

    try:
        from auth.grantex_registration import setup_delegation

        child_scopes = child_grantex.get("grantex_scopes", [])
        result = await asyncio.to_thread(
            setup_delegation,
            parent_grant_token=body.get("parent_grant_token", ""),
            child_grantex_agent_id=child_grantex["grantex_agent_id"],
            child_scopes=child_scopes,
            expires_in=body.get("expires_in", "8h"),
        )
    except (KeyError, RuntimeError, TypeError, ValueError):
        logger.exception("delegation_failed")
        raise HTTPException(
            502, detail={"error": "delegation_failed", "message": "Grantex delegation failed"}
        ) from None
    if result is None:
        # The helper returns None when Grantex is not configured or refused the
        # delegation; that is a failure, never a delegation.
        raise HTTPException(
            502, detail={"error": "delegation_failed", "message": "Grantex did not issue the delegated grant"}
        )
    stored = await token_pool.store_delegated_grant(str(child.id), result)
    return {
        "status": "delegated",
        "parent_agent": str(parent.id),
        "child_agent": str(child.id),
        "parent_did": parent_grantex.get("grantex_did", ""),
        "child_did": child_grantex.get("grantex_did", ""),
        "scopes_delegated": len(child_scopes),
        "grant_id": str(result.get("grantId") or result.get("grant_id") or result.get("id") or "") or None,
        "expires_at": result.get("expiresAt") or result.get("expires_at"),
        "stored": stored,
    }


@router.post(
    "/agents/import-csv",
    dependencies=[require_tenant_admin],
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.import",
    rate_limit="file-upload",
    idempotency="not-idempotent-bulk-agent-import",
    audit_event="agents.import_csv",
)
async def import_agents_csv(
    file: UploadFile,
    company_id: str | None = None,
    tenant_id: str = Depends(get_current_tenant),
):
    """Import agents from CSV with two-pass parent linking."""
    tid = _uuid.UUID(tenant_id)
    company_uuid = _parse_company_id(company_id)
    filename = (file.filename or "").lower()
    if filename and not filename.endswith(".csv"):
        raise HTTPException(422, detail="Only .csv files are supported for agent import")
    upload_path, _ = await stream_to_tempfile(file, max_bytes=MAX_AGENT_CSV_IMPORT_BYTES, suffix=".csv")
    try:
        content = upload_path.read_bytes()
    finally:
        cleanup_tempfile(upload_path)
    if not content.strip():
        raise HTTPException(422, detail="CSV missing required columns. Expected: name, agent_type, domain")
    try:
        text_content = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(422, detail="CSV must be UTF-8 encoded") from exc
    reader = csv.DictReader(io.StringIO(text_content))

    # TC-009: Validate CSV has proper headers
    if not reader.fieldnames or not {"name", "agent_type", "domain"}.intersection(
        {f.strip().lower() for f in reader.fieldnames}
    ):
        raise HTTPException(
            422,
            detail="CSV missing required columns. Expected: name, agent_type, domain",
        )

    valid_domains = {"finance", "hr", "marketing", "ops", "backoffice", "comms"}
    name_pattern = _re.compile(r"^[a-zA-Z][a-zA-Z0-9 _\-\.]{1,99}$")

    imported: list[dict] = []
    skipped: list[dict] = []
    rows_with_parent: list[dict] = []

    async with get_tenant_session(tid) as session:
        if company_uuid is not None:
            company_exists = await session.execute(
                select(Company.id).where(Company.id == company_uuid, Company.tenant_id == tid)
            )
            if company_exists.scalar_one_or_none() is None:
                raise HTTPException(404, "Company not found")

        for row in reader:
            name = (row.get("name") or row.get("Name") or "").strip()
            agent_type = (row.get("agent_type") or "").strip()
            domain = (row.get("domain") or "").strip().lower()

            if not name or not agent_type or not domain:
                skipped.append({"reason": "missing required field", "row": dict(row)})
                continue

            # TC-011: Validate data formats
            if not name_pattern.match(name):
                skipped.append(
                    {
                        "reason": "invalid name — must start with a letter, alphanumeric only",
                        "row": dict(row),
                    }
                )
                continue
            if not name_pattern.match(agent_type):
                skipped.append({"reason": "invalid agent_type format", "row": dict(row)})
                continue
            if domain not in valid_domains:
                allowed = ", ".join(sorted(valid_domains))
                skipped.append(
                    {
                        "reason": f"invalid domain '{domain}' — must be: {allowed}",
                        "row": dict(row),
                    }
                )
                continue

            designation = (row.get("designation") or "").strip()
            specialization = (row.get("specialization") or "").strip()
            reporting_to_name = (row.get("reporting_to_name") or "").strip()
            org_level_str = (row.get("org_level") or "").strip()
            llm_model = (row.get("llm_model") or "").strip()
            confidence_str = (row.get("confidence_floor") or "").strip()

            org_level = int(org_level_str) if org_level_str.isdigit() else 0
            confidence_floor = Decimal("0.88")
            if confidence_str:
                try:
                    confidence_floor = Decimal(confidence_str)
                except (ValueError, ArithmeticError):
                    confidence_floor = Decimal("0.88")

            agent = Agent(
                tenant_id=tid,
                company_id=company_uuid,
                name=name,
                employee_name=name,
                agent_type=agent_type,
                domain=domain,
                designation=designation or None,
                specialization=specialization or None,
                system_prompt_ref="",
                system_prompt_text="",
                hitl_condition="confidence < 0.88",
                status="shadow",
                version="1.0.0",
                confidence_floor=confidence_floor,
                org_level=org_level,
                llm_model=llm_model or None,
                parent_agent_id=None,
            )
            session.add(agent)
            await session.flush()
            imported.append(
                {
                    "id": str(agent.id),
                    "name": name,
                    "agent_type": agent_type,
                    "domain": domain,
                    "company_id": str(company_uuid) if company_uuid else None,
                }
            )
            if reporting_to_name:
                rows_with_parent.append(
                    {
                        "agent_id": str(agent.id),
                        "agent_name": name,
                        "agent_domain": domain,
                        "reporting_to_name": reporting_to_name,
                    }
                )

    parent_links_set = 0
    if rows_with_parent:
        async with get_tenant_session(tid) as session:
            query = select(Agent).where(Agent.tenant_id == tid)
            if company_uuid is not None:
                query = query.where(Agent.company_id == company_uuid)
            all_result = await session.execute(query)
            all_agents = all_result.scalars().all()
            name_map: dict[tuple[str, str], _uuid.UUID] = {}
            for a in all_agents:
                name_map[(a.employee_name or a.name, a.domain)] = a.id

            for link in rows_with_parent:
                rtn = link["reporting_to_name"]
                if rtn == link["agent_name"]:
                    skipped.append({"reason": "self-reference", "agent": rtn})
                    continue
                pid = name_map.get((rtn, link["agent_domain"]))
                if not pid:
                    skipped.append(
                        {
                            "reason": f"parent '{rtn}' not found in {link['agent_domain']}",
                            "agent": link["agent_name"],
                        }
                    )
                    continue
                ar = await session.execute(select(Agent).where(Agent.id == _uuid.UUID(link["agent_id"])))
                agent_row = ar.scalar_one_or_none()
                if agent_row:
                    agent_row.parent_agent_id = pid
                    agent_row.reporting_to = rtn
                    parent_links_set += 1

    return {
        "imported": len(imported),
        "skipped": len(skipped),
        "parent_links_set": parent_links_set,
        "agents": imported,
        "skip_details": skipped[:10],
    }


# ── POST /agents/generate (Conversational Agent Creator) ─────────────────────


@router.post("/agents/generate")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.generate",
    rate_limit="ai-generation",
    idempotency="not-idempotent-ai-generation-may-deploy",
    audit_event="agents.generate",
)
async def generate_agent(
    body: dict,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Generate agent config from a natural-language description.

    Body: ``{"description": str, "deploy": bool}``

    Returns a preview of the generated agent configuration. If ``deploy``
    is True, also creates the agent in shadow mode using the top suggestion.
    """
    from core.agent_generator import generate_agent_config
    from core.llm.router import LLMProviderConfigurationError

    description = body.get("description", "")
    deploy = body.get("deploy", False)
    company_uuid = _parse_company_id(body.get("company_id")) if deploy else None

    if not description or len(description) < 10:
        raise HTTPException(
            422,
            detail="Description must be at least 10 characters.",
        )

    try:
        result = await generate_agent_config(description, tenant_id=tenant_id)
    except LLMProviderConfigurationError as exc:
        # No tenant/platform LLM credentials: a configuration state the
        # operator can fix, not an internal error. Previously this escaped
        # as an opaque E1001 500 (bug sheet 2026-09-14 #50 local replay).
        raise HTTPException(
            503,
            detail={
                "error": "llm_provider_not_configured",
                "message": "No LLM provider is configured for this workspace. Configure one in AI settings and retry.",
            },
        ) from exc
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    except HTTPException:
        raise
    # enterprise-gate: broad-except-ok reason=upstream-llm-failure-returns-explicit-502-without-provider-detail
    except Exception as exc:
        # The provider rejected or failed the call (invalid key, quota,
        # outage): an upstream dependency failure, not an internal error.
        # Log the provider error; never echo it (it can carry key hints).
        logger.warning("agent_generate_llm_call_failed", error_type=type(exc).__name__)
        raise HTTPException(
            502,
            detail={
                "error": "llm_generation_failed",
                "message": "The AI provider could not generate an agent right now. Check AI settings and retry.",
            },
        ) from exc

    suggestions = result.get("suggestions", [])
    if not suggestions:
        raise HTTPException(
            422,
            detail="Could not generate agent configuration from that description.",
        )

    created_agent = None

    # If deploy requested, create the top suggestion as a shadow agent
    if deploy and suggestions:
        top = suggestions[0]
        tid = _uuid.UUID(tenant_id)
        # Bug sheet #32/#50 (2026-09-14): the domain is LLM-chosen and the
        # route is reachable with agents:write, so a CFO could deploy an HR
        # agent. Fail closed on the caller's domain list.
        # Bug sheet 2026-09-14 rows 19/22/52: same ownership rules as POST
        # /agents — non-admins get a personal agent in an allowed domain
        # (developers: any domain), admins a shared one.
        target_domain = top.get("domain", "")
        effective_caller = _effective_caller(caller, user_domains)
        if not effective_caller.is_admin and not target_domain:
            raise HTTPException(403, "The generated agent has no domain; only a tenant admin can deploy it.")
        visibility, owner_user_id = resolve_new_agent_ownership(effective_caller, None, target_domain)
        _enforce_hitl_condition_on_save(top.get("hitl_condition", "confidence < 0.88"), surface="agents_generate")

        # Build tools list. A generated agent is created with no connector
        # linked, so the #46 rule applies exactly as in
        # ``_derive_default_tools(..., connector_names=None)``: no tools.
        # ``suggested_tools`` is filled from the static type map by the
        # generator, so granting it would re-introduce the unexecutable
        # tool surface (bug sheet #46, 2026-09-14). The suggestion stays in
        # the preview response for the user to grant once a connector is
        # linked.
        tools = _derive_default_tools(top.get("agent_type", ""), target_domain, None)

        async with get_tenant_session(tid) as session:
            if company_uuid is not None:
                company_exists = await session.execute(
                    select(Company.id).where(Company.id == company_uuid, Company.tenant_id == tid)
                )
                if company_exists.scalar_one_or_none() is None:
                    raise HTTPException(404, "Company not found")

            agent = Agent(
                tenant_id=tid,
                company_id=company_uuid,
                name=top.get("employee_name", "Generated Agent"),
                employee_name=top.get("employee_name", "Generated Agent"),
                agent_type=top.get("agent_type", ""),
                domain=top.get("domain", ""),
                designation=top.get("designation"),
                specialization=top.get("specialization"),
                system_prompt_ref="",
                system_prompt_text=top.get("system_prompt", ""),
                prompt_variables={},
                llm_model=primary_model(),
                llm_provider=primary_provider(),
                llm_fallback=fallback_model(),
                llm_config={
                    "model": primary_model(),
                    "provider": primary_provider(),
                    "fallback_model": fallback_model(),
                },
                confidence_floor=Decimal(str(top.get("confidence_floor", 0.88))),
                hitl_condition=top.get("hitl_condition", "confidence < 0.88"),
                max_retries=3,
                authorized_tools=tools,
                status="shadow",
                version="1.0.0",
                cost_controls={},
                scaling={},
                owner_user_id=owner_user_id,
                visibility=visibility,
            )
            session.add(agent)
            await session.flush()

            # Audit log
            audit_entry = AuditLog(
                tenant_id=tid,
                company_id=agent.company_id,
                event_type="agent.generate_deploy",
                actor_type="user",
                actor_id=str(effective_caller.user_id) if effective_caller.user_id else str(tid),
                agent_id=agent.id,
                resource_type="agent",
                resource_id=str(agent.id),
                action=(f"Generated and deployed agent '{agent.name}' ({agent.agent_type}) from NL description"),
                outcome="success",
            )
            session.add(audit_entry)

            created_agent = {
                "agent_id": str(agent.id),
                "company_id": str(agent.company_id) if agent.company_id else None,
                "name": agent.name,
                "status": "shadow",
                "agent_type": agent.agent_type,
                "domain": agent.domain,
                **agent_ownership_fields(agent),
            }

    return {
        "suggestions": suggestions,
        "deployed": created_agent,
        "llm_model": result.get("llm_model"),
        "tokens_used": result.get("tokens_used"),
    }


# ── GET /agents/{id} ────────────────────────────────────────────────────────
@router.get("/agents/{agent_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.sensitive.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.read",
)
async def get_agent(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(404, "Agent not found")
    require_agent_visible(agent, _effective_caller(caller, user_domains))
    return _agent_to_dict(agent)


# ── PUT /agents/{id} ────────────────────────────────────────────────────────
# Bug sheet 2026-09-14 rows 19/22: agents:write (route family) + owner-or-admin
# (require_agent_mutable) instead of admin-only.
@router.put(
    "/agents/{agent_id}",
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.write",
    rate_limit="agent-write",
    idempotency="idempotent-full-replace",
    audit_event="agents.replace",
)
async def replace_agent(
    agent_id: UUID,
    body: AgentCreate,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    user: dict = Depends(get_current_user),
    caller: Caller | None = Depends(caller_from_request),
):
    """PUT /agents/{id} — full replace.

    Codex 2026-04-22 audit gap: the previous body of this route updated
    only a subset of fields and silently dropped company_id,
    connector_ids, employee_name, avatar_url, designation, specialization,
    routing_filter, reporting_to, org_level and system_prompt_text.
    Callers that relied on PUT semantics (replace everything) got silent
    partial mutation. In addition, PATCH emitted a PromptEditHistory
    entry + version snapshot on system-prompt changes, but PUT did not,
    which let the audit trail be bypassed through the replace path.

    Both are fixed here. PUT now writes every AgentCreate field the
    ORM supports, and when the system prompt changes it emits a real
    PromptEditHistory record with edited_by populated.
    """
    tid = _uuid.UUID(tenant_id)
    if "hitl_policy" in body.model_fields_set:
        _enforce_hitl_condition_on_save(body.hitl_policy.condition, surface="agents_replace")
    async with get_tenant_session(tid) as session:
        # Locked for the transaction: a prompt edit and an activation of one agent never interleave.
        result = await session.execute(
            select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid).with_for_update()
        )
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        effective_caller = _effective_caller(caller, user_domains)
        require_agent_mutable(agent, effective_caller)
        # Domain RBAC also guards the target domain: a user limited to
        # ``finance`` cannot PUT an agent into ``hr`` via the replace path.
        check_agent_domain_change(agent, body.domain, effective_caller)
        # Rows 19/22: the AgentCreate body carries ``visibility``; only an
        # admin may change it (a non-admin cannot publish via PUT).
        requested_visibility = body.visibility if isinstance(getattr(body, "visibility", None), str) else None
        check_agent_visibility_change(agent, requested_visibility, effective_caller)
        # A full replacement is held to the same oversight rule as PATCH: a regulated agent keeps its HITL condition.
        if "hitl_policy" in body.model_fields_set and risk_tiers.enabled():
            from core.agent_registry import lifecycle as registry_lifecycle

            try:
                risk_tiers.check_update(
                    await registry_lifecycle.get_entry(session, tid, agent.id),
                    {"hitl_policy": {"condition": body.hitl_policy.condition}},
                )
            except risk_tiers.TierError as exc:
                raise _tier_refused(exc) from None
        _apply_agent_visibility(agent, requested_visibility)
        replacement_connector_ids = getattr(body, "connector_ids", None)
        remote_tools = [tool for tool in body.authorized_tools if tool.startswith("mcp_")]
        if remote_tools:
            invalid = await _validate_selected_tools(remote_tools, tenant_id, list(replacement_connector_ids or []))
            if invalid:
                raise HTTPException(422, "Remote MCP tools must belong to a linked, active connector")
        await _assert_connector_links_allowed(
            session,
            tid,
            list(replacement_connector_ids)
            if isinstance(replacement_connector_ids, (list, tuple))
            else list(getattr(agent, "connector_ids", None) or []),
            agent_visibility=str(getattr(agent, "visibility", None) or AGENT_VISIBILITY_TENANT),
            agent_owner_user_id=getattr(agent, "owner_user_id", None),
            caller=effective_caller,
        )

        # Active-agent prompt lock — matches PATCH semantics so users
        # can't swap out a live agent's prompt via PUT either.
        new_prompt_text = body.system_prompt_text
        old_prompt_text = agent.system_prompt_text
        prompt_fingerprint = prompt_activation.fingerprint(agent)
        prompt_changing = new_prompt_text is not None and new_prompt_text != old_prompt_text
        if prompt_changing and agent.status == "active":
            raise HTTPException(
                409,
                "Prompt is locked on active agents. Clone this agent to make changes.",
            )
        # While output schemas are enforced, the registered schema an active
        # agent is held to is locked the same way as its own schema.
        if (
            agent.status == "active"
            and prompt_output_schema.enabled()
            and (body.output_schema or None) != (agent.output_schema or None)
        ):
            raise HTTPException(
                409, "The output schema is locked on active agents. Clone this agent to make changes."
            )

        # Core fields
        agent.name = body.name
        agent.agent_type = body.agent_type
        agent.domain = body.domain
        agent.system_prompt_ref = body.system_prompt
        if new_prompt_text is not None:
            agent.system_prompt_text = new_prompt_text
        agent.prompt_variables = body.prompt_variables
        agent.llm_model = body.llm.model
        agent.llm_provider = body.llm.provider
        agent.llm_fallback = body.llm.fallback_model
        agent.llm_config = body.llm.model_dump()
        agent.confidence_floor = Decimal(str(body.confidence_floor))
        # ``hitl_policy`` has a default_factory, so a PUT that omits it
        # silently reset the condition to "confidence < 0.88" (bug sheet
        # #50, 2026-09-14). Only overwrite when the caller sent it.
        if "hitl_policy" in body.model_fields_set:
            agent.hitl_condition = body.hitl_policy.condition
        agent.max_retries = body.max_retries
        agent.authorized_tools = body.authorized_tools
        agent.output_schema = body.output_schema
        agent.shadow_min_samples = body.shadow_min_samples
        agent.shadow_accuracy_floor = Decimal(str(body.shadow_accuracy_floor))
        agent.cost_controls = body.cost_controls.model_dump()
        agent.scaling = body.scaling.model_dump()
        agent.ttl_hours = body.ttl_hours
        agent.shadow_comparison_agent_id = (
            _uuid.UUID(body.shadow_comparison_agent) if body.shadow_comparison_agent else None
        )

        # Codex 2026-04-22 audit gap — fields previously dropped by PUT.
        # A full replace must honour every AgentCreate field the ORM
        # carries, otherwise users who PUT with a new company_id /
        # connector_ids get silent partial mutation.
        # Guard each field so a schema with ``model_config extra=ignore``
        # doesn't explode on unrelated callers passing partial bodies.
        raw_company_id = getattr(body, "company_id", None)
        if isinstance(raw_company_id, str) and raw_company_id:
            replacement_company_id = _parse_company_id(raw_company_id)
            company_result = await session.execute(
                select(Company.id).where(
                    Company.id == replacement_company_id,
                    Company.tenant_id == tid,
                )
            )
            if company_result.scalar_one_or_none() is None:
                raise HTTPException(404, "Company not found")
            agent.company_id = replacement_company_id
        elif raw_company_id is None:
            # Explicit clear — caller sent null.
            agent.company_id = None
        raw_connector_ids = getattr(body, "connector_ids", None)
        if isinstance(raw_connector_ids, (list, tuple)):
            agent.connector_ids = list(raw_connector_ids)
        agent.employee_name = getattr(body, "employee_name", agent.employee_name)
        agent.avatar_url = getattr(body, "avatar_url", agent.avatar_url)
        agent.designation = getattr(body, "designation", agent.designation)
        agent.specialization = getattr(body, "specialization", agent.specialization)
        raw_routing = getattr(body, "routing_filter", None)
        if isinstance(raw_routing, dict):
            agent.routing_filter = raw_routing
        agent.reporting_to = getattr(body, "reporting_to", agent.reporting_to)
        raw_org_level = getattr(body, "org_level", None)
        if isinstance(raw_org_level, int):
            agent.org_level = raw_org_level
        raw_parent = getattr(body, "parent_agent_id", None)
        if isinstance(raw_parent, str) and raw_parent:
            try:
                agent.parent_agent_id = _uuid.UUID(raw_parent)
            except (TypeError, ValueError):
                pass
        elif raw_parent is None:
            agent.parent_agent_id = None

        # Codex 2026-04-22 audit gap #9 — audit trail was bypassed
        # through PUT. Emit the same PromptEditHistory record PATCH
        # does so "who changed what" is captured regardless of method,
        # and include edited_by so the audit isn't anonymous.
        if prompt_changing:
            audit = PromptEditHistory(
                tenant_id=tid,
                agent_id=agent.id,
                prompt_before=old_prompt_text,
                prompt_after=new_prompt_text or "",
                change_reason="PUT /agents replace",
                edited_by=_user_uuid_from_claims(user),
            )
            session.add(audit)
        # The variables and the reference shape the prompt too: a change to them is recorded with its author.
        prompt_activation.record_prompt_change(
            session,
            tid,
            agent,
            before=prompt_fingerprint,
            before_text=old_prompt_text,
            editor=_user_uuid_from_claims(user),
        )

    return {"id": str(agent_id), "replaced": True}


# ── PATCH /agents/{id} ──────────────────────────────────────────────────────
# Bug sheet 2026-09-14 rows 19/22/52: agents:write (route family) +
# owner-or-admin (require_agent_mutable) instead of admin-only.
@router.patch(
    "/agents/{agent_id}",
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.write",
    rate_limit="agent-write",
    idempotency="idempotent-partial-update",
    audit_event="agents.update",
)
async def update_agent(
    agent_id: UUID,
    body: AgentUpdate,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    user: dict = Depends(get_current_user),
    caller: Caller | None = Depends(caller_from_request),
    http_request: Request | None = Depends(_http_request),
):
    tid = _uuid.UUID(tenant_id)
    update_data = body.model_dump(exclude_unset=True)
    async with get_tenant_session(tid) as session:
        query = select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid)
        if {"route_scopes", "authorized_tools", *_PROMPT_FIELDS} & update_data.keys():
            # Serialise scope changes on one agent: a concurrent tools PATCH
            # must not push a stale route-scope list back to Grantex.
            query = query.with_for_update()
        result = await session.execute(query)
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        effective_caller = _effective_caller(caller, user_domains)
        require_agent_mutable(agent, effective_caller)

        if "case_purposes" in update_data:
            from core.cases.grant_authorizer import CASE_AGENT_ROLES, validate_case_purposes

            if (
                not effective_caller.is_admin
                or not effective_caller.is_human
                or agent.agent_type not in CASE_AGENT_ROLES
                or agent.visibility != AGENT_VISIBILITY_TENANT
                or agent.owner_user_id is not None
                or agent.company_id is not None
            ):
                raise HTTPException(403, "Only a human tenant admin may configure a shared governed-case agent")
            try:
                purposes = validate_case_purposes(update_data.pop("case_purposes"))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            config = dict(agent.config or {})
            grantex_config = dict(config.get("grantex") or {})
            before = grantex_config.get("case_purposes")
            grantex_config["case_purposes"] = purposes
            agent.config = {**config, "grantex": grantex_config}
            session.add(
                AuditLog(
                    tenant_id=tid,
                    event_type="agent.case_purposes.updated",
                    actor_type="user",
                    actor_id=str(effective_caller.user_id),
                    agent_id=agent.id,
                    resource_type="agent",
                    resource_id=str(agent.id),
                    action="Updated governed-case purposes",
                    outcome="success",
                    details={"before": before, "after": purposes},
                )
            )
        # Route scopes let a grant issued to this agent call the
        # named route families. Granting them widens what the agent's token can
        # do across the tenant, so only a human tenant admin may set them.
        pending_route_scopes: list[str] | None = None
        if "route_scopes" in update_data:
            from api.route_enforcement import validate_route_scopes
            from auth.grantex_registration import stored_route_scopes

            if not effective_caller.is_admin or not effective_caller.is_human or not isinstance(http_request, Request):
                raise HTTPException(403, "Only a human tenant admin may grant an agent route scopes")
            # Session claims can outlive a role change: confirm an active,
            # same-tenant administrator from the user row at execution time.
            route_admin = await get_active_human_admin(http_request)
            if agent.visibility != AGENT_VISIBILITY_TENANT or agent.owner_user_id is not None:
                raise HTTPException(403, "Route scopes can be granted only to a shared agent, not a personal one")
            if not ((agent.config or {}).get("grantex") or {}).get("grantex_agent_id"):
                raise HTTPException(
                    409,
                    "The agent is not registered on Grantex, so no grant can carry route scopes; nothing was changed",
                )
            try:
                pending_route_scopes = validate_route_scopes(update_data.pop("route_scopes"))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            before_route_scopes = stored_route_scopes((agent.config or {}).get("grantex"))
            if pending_route_scopes != sorted(before_route_scopes):
                session.add(
                    AuditLog(
                        tenant_id=tid,
                        event_type="agent.route_scopes.updated",
                        actor_type="user",
                        actor_id=str(route_admin.user_id),
                        agent_id=agent.id,
                        resource_type="agent",
                        resource_id=str(agent.id),
                        action="Updated the route scopes an agent's grants may carry",
                        outcome="success",
                        details={"before": before_route_scopes, "after": pending_route_scopes},
                    )
                )
        if isinstance(update_data.get("hitl_policy"), dict):
            _enforce_hitl_condition_on_save(update_data["hitl_policy"].get("condition"), surface="agents_update")
        if risk_tiers.enabled():
            from core.agent_registry import lifecycle as registry_lifecycle

            try:
                risk_tiers.check_update(await registry_lifecycle.get_entry(session, tid, agent.id), update_data)
            except risk_tiers.TierError as exc:
                raise _tier_refused(exc) from None
        if "domain" in update_data:
            check_agent_domain_change(agent, update_data["domain"], effective_caller)
        # Rows 19/22: only an admin may change visibility; 'tenant' clears the
        # owner, 'personal' needs an existing owner.
        new_visibility = update_data.get("visibility")
        if new_visibility is not None:
            check_agent_visibility_change(agent, new_visibility, effective_caller)
            _apply_agent_visibility(agent, new_visibility)
        if new_visibility is not None or update_data.get("connector_ids") is not None:
            await _assert_connector_links_allowed(
                session,
                tid,
                list(update_data.get("connector_ids") or [])
                if update_data.get("connector_ids") is not None
                else list(getattr(agent, "connector_ids", None) or []),
                agent_visibility=str(getattr(agent, "visibility", None) or AGENT_VISIBILITY_TENANT),
                agent_owner_user_id=getattr(agent, "owner_user_id", None),
                caller=effective_caller,
            )

        # Prompt lock: reject prompt edits on active agents. Amendments are
        # appended to the effective prompt, so they are locked too (bug
        # sheet #45 residual, 2026-09-14).
        prompt_changing = (
            "system_prompt_text" in update_data or "system_prompt" in update_data or "prompt_amendments" in update_data
        )
        if prompt_changing and agent.status == "active":
            raise HTTPException(
                409,
                "Prompt is locked on active agents. Clone this agent to make changes.",
            )

        # Track prompt changes for audit
        old_prompt = agent.system_prompt_text
        prompt_fingerprint = prompt_activation.fingerprint(agent)
        change_reason = update_data.pop("change_reason", None)
        pending_grantex_scopes: list[str] | None = None

        if "name" in update_data:
            agent.name = update_data["name"]
        # Validated above but never assigned before 2026-09-14 (bug sheet
        # #52): a legitimate domain change silently no-op'd.
        if update_data.get("domain") is not None:  # NOT NULL column: null is a no-op
            agent.domain = update_data["domain"]
        if "system_prompt" in update_data:
            agent.system_prompt_ref = update_data["system_prompt"]
        if "system_prompt_text" in update_data:
            agent.system_prompt_text = update_data["system_prompt_text"]
        if "prompt_variables" in update_data:
            agent.prompt_variables = update_data["prompt_variables"]
        if "authorized_tools" in update_data or (
            "connector_ids" in update_data
            and any(tool.startswith("mcp_") for tool in (agent.authorized_tools or []))
        ):
            invalid = await _validate_selected_tools(
                update_data.get("authorized_tools", agent.authorized_tools or []), tenant_id,
                update_data.get("connector_ids", agent.connector_ids or []) or [],
            )
            if invalid:
                raise HTTPException(
                    422,
                    detail=f"Invalid authorized_tools: {', '.join(invalid)}. "
                    "Use GET /connectors/registry or GET /tools to discover valid tool names.",
                )
        if "authorized_tools" in update_data:
            agent.authorized_tools = update_data["authorized_tools"]
            # BUG-07 (Uday CA Firms 2026-05-02): grantex_scopes are
            # derived from authorized_tools at create time and stored in
            # config.grantex.grantex_scopes, but PATCH to authorized_tools
            # left the scopes stale — so an agent that was reassigned
            # from QuickBooks/Stripe tools to Zoho tools kept advertising
            # `tool:quickbooks:*` / `tool:stripe:*`, which would block
            # every Zoho call once the agent received a real grant
            # token. Recompute scopes in the same transaction so the
            # two fields cannot drift apart again.
            #
            # PRD F-1: for an agent registered on Grantex the new scopes are
            # pushed to its registration (below, after every other change is
            # validated) and stored only once Grantex accepted them.
            grantex_agent_id = str(((agent.config or {}).get("grantex") or {}).get("grantex_agent_id") or "")
            try:
                from auth.grantex_registration import ScopeLimitExceededError, _tools_to_scopes, bounded_scopes

                # Pass connector names (post-PATCH if the same call also
                # changed connector_ids, otherwise the existing list) so
                # ambiguous tool names like ``list_invoices`` resolve to
                # the connector the agent is actually wired to instead
                # of the alphabetically-first match in the global tool
                # index. See _tools_to_scopes docstring.
                effective_connector_ids = (
                    update_data.get("connector_ids") if "connector_ids" in update_data else (agent.connector_ids or [])
                ) or []
                _, resolved_names = await _resolve_connector_configs(
                    tenant_id=tenant_id,
                    connector_ids=list(effective_connector_ids),
                    agent_level_config=None,
                    company_id=agent.company_id,
                )
                refreshed_scopes = _tools_to_scopes(
                    update_data["authorized_tools"],
                    agent.domain,
                    connector_names=resolved_names or None,
                )
                if grantex_agent_id:
                    pending_grantex_scopes = bounded_scopes(refreshed_scopes)
                else:
                    cfg = dict(agent.config or {})
                    grx = dict(cfg.get("grantex") or {})
                    grx["grantex_scopes"] = refreshed_scopes
                    cfg["grantex"] = grx
                    agent.config = cfg
            except ScopeLimitExceededError as exc:
                raise HTTPException(
                    422,
                    detail={
                        "error": "grantex_scope_refresh_failed",
                        "reason_code": "scope_limit_exceeded",
                        "message": str(exc),
                    },
                ) from exc
            except (RuntimeError, SQLAlchemyError, TypeError, ValueError) as exc:
                if grantex_agent_id:
                    # The registration would keep scopes for the old tools.
                    logger.warning(
                        "grantex_scopes_refresh_failed",
                        agent_id=str(agent_id),
                        tenant_id=tenant_id,
                        reason_code="scope_computation_failed",
                    )
                    raise HTTPException(
                        503,
                        detail={
                            "error": "grantex_scope_refresh_failed",
                            "reason_code": "scope_computation_failed",
                            "message": "Could not compute the agent's Grantex scopes; nothing was changed.",
                        },
                    ) from exc
                logger.warning(
                    "grantex_scopes_refresh_skipped",
                    agent_id=str(agent_id),
                    tenant_id=tenant_id,
                )
        if "hitl_policy" in update_data and update_data["hitl_policy"] is not None:
            agent.hitl_condition = update_data["hitl_policy"]["condition"]
        if "confidence_floor" in update_data:
            agent.confidence_floor = Decimal(str(update_data["confidence_floor"]))
        if "llm" in update_data and update_data["llm"] is not None:
            agent.llm_model = update_data["llm"]["model"]
            # Sheet #31: an llm patch re-pins (or clears) the provider so a
            # stale provider can never disagree with the new model.
            agent.llm_provider = update_data["llm"].get("provider")
            agent.llm_fallback = update_data["llm"].get("fallback_model")
            routing = {"routing": agent.llm_config["routing"]} if (agent.llm_config or {}).get("routing") else {}
            agent.llm_config = {**routing, **update_data["llm"]}
        # Persona fields
        if "employee_name" in update_data:
            agent.employee_name = update_data["employee_name"]
        if "avatar_url" in update_data:
            agent.avatar_url = update_data["avatar_url"]
        if "designation" in update_data:
            agent.designation = update_data["designation"]
        if "specialization" in update_data:
            agent.specialization = update_data["specialization"]
        if "routing_filter" in update_data:
            agent.routing_filter = update_data["routing_filter"]
        if "reporting_to" in update_data:
            agent.reporting_to = update_data["reporting_to"]
        if "org_level" in update_data:
            agent.org_level = update_data["org_level"]
        if "parent_agent_id" in update_data:
            pid = update_data["parent_agent_id"]
            agent.parent_agent_id = _uuid.UUID(pid) if pid else None
        if "connector_ids" in update_data and update_data["connector_ids"] is not None:
            agent.connector_ids = list(update_data["connector_ids"])
        if "max_retries" in update_data and update_data["max_retries"] is not None:
            agent.max_retries = int(update_data["max_retries"])
        if "prompt_amendments" in update_data and update_data["prompt_amendments"] is not None:
            agent.prompt_amendments = [str(a) for a in update_data["prompt_amendments"]]

        # Audit trail for prompt edits
        new_prompt = agent.system_prompt_text
        if prompt_changing and old_prompt != new_prompt:
            # Codex 2026-04-22 audit gap #9 — populate edited_by so
            # "who changed the prompt" is captured alongside the
            # before/after text. Falls back to None if claims don't
            # carry a UUID-shaped user id (malformed token rather than
            # a bypass — auth still rejects missing claims above).
            audit = PromptEditHistory(
                tenant_id=tid,
                agent_id=agent.id,
                prompt_before=old_prompt,
                prompt_after=new_prompt or "",
                change_reason=change_reason,
                edited_by=_user_uuid_from_claims(user),
            )
            session.add(audit)
        # The variables, the amendments and the reference shape the prompt too.
        prompt_activation.record_prompt_change(
            session,
            tid,
            agent,
            before=prompt_fingerprint,
            before_text=old_prompt,
            editor=_user_uuid_from_claims(user),
        )

        grantex_config = dict((agent.config or {}).get("grantex") or {})
        if pending_grantex_scopes is not None or (
            pending_route_scopes is not None and grantex_config.get("grantex_agent_id")
        ):
            tool_scopes = (
                pending_grantex_scopes
                if pending_grantex_scopes is not None
                else [s for s in grantex_config.get("grantex_scopes") or [] if isinstance(s, str)]
            )
            # An explicit route_scopes PATCH always writes the registration, so a
            # registration that drifted from storage (for example a revoke undone
            # by a concurrent backfill) can be repaired by re-sending the list.
            await _push_grantex_scopes(
                agent,
                tool_scopes,
                tenant_id=tenant_id,
                route_scopes=pending_route_scopes,
                force=pending_route_scopes is not None,
            )

    return {"id": str(agent_id), "updated": True}


async def _push_grantex_scopes(
    agent: Any,
    scopes: list[str],
    *,
    tenant_id: str,
    route_scopes: list[str] | None = None,
    force: bool = False,
) -> None:
    """Update a registered agent's scopes on Grantex, then store them on the agent.

    The registration carries the tool scopes plus the operator-granted route
    scopes (``route_scopes``, or the stored ones when ``None``); storage keeps
    them apart (``grantex_scopes`` and ``route_scopes``) so run grants minted
    from ``grantex_scopes`` never carry a route scope. ``force`` writes the
    registration even when storage already matches.

    Grantex (``update_agent_scopes``) is called off the event loop and first; the scopes are stored only
    after it accepted them. Any failure raises (``reason_code``
    ``grantex_unconfigured`` or ``grantex_update_failed``), so the request's
    transaction rolls back and the agent keeps the tools and scopes it had.
    Unchanged scopes are stored without calling Grantex.
    """
    from auth.grantex_registration import (
        ScopeLimitExceededError,
        _get_grantex_client,
        registration_scopes,
        stored_route_scopes,
        update_agent_scopes,
    )

    cfg = dict(agent.config or {})
    grx = dict(cfg.get("grantex") or {})
    grantex_agent_id = str(grx.get("grantex_agent_id") or "")
    stored = [s for s in grx.get("grantex_scopes") or [] if isinstance(s, str)]
    stored_routes = stored_route_scopes(grx)
    routes = stored_routes if route_scopes is None else list(route_scopes)
    try:
        registered = registration_scopes(scopes, routes)
    except ScopeLimitExceededError as exc:
        raise HTTPException(
            422,
            detail={
                "error": "grantex_scope_refresh_failed",
                "reason_code": "scope_limit_exceeded",
                "message": str(exc),
            },
        ) from exc
    if force or sorted(set(stored) | set(stored_routes)) != sorted(registered):
        client = _get_grantex_client()
        if client is None:
            logger.warning(
                "grantex_scopes_refresh_failed",
                agent_id=str(agent.id),
                tenant_id=tenant_id,
                reason_code="grantex_unconfigured",
            )
            raise HTTPException(
                503,
                detail={
                    "error": "grantex_scope_refresh_failed",
                    "reason_code": "grantex_unconfigured",
                    "message": "The agent is registered on Grantex but no Grantex client is configured; "
                    "nothing was changed.",
                },
            )
        try:
            await asyncio.to_thread(update_agent_scopes, client, grantex_agent_id, registered)
        # enterprise-gate: broad-except-ok reason=grantex-update-failure-rolls-back-the-patch-with-a-reason
        except Exception as exc:
            logger.warning(
                "grantex_scopes_refresh_failed",
                agent_id=str(agent.id),
                tenant_id=tenant_id,
                reason_code="grantex_update_failed",
                error_type=type(exc).__name__,
            )
            raise HTTPException(
                502,
                detail={
                    "error": "grantex_scope_refresh_failed",
                    "reason_code": "grantex_update_failed",
                    "message": "Grantex did not accept the agent's new scopes; nothing was changed.",
                },
            ) from exc
        logger.info("grantex_scopes_refreshed", agent_id=str(agent.id), scopes_count=len(registered))
    grx["grantex_scopes"] = list(scopes)
    if routes or "route_scopes" in grx:
        grx["route_scopes"] = routes
    cfg["grantex"] = grx
    agent.config = cfg


async def _require_agent_runnable(agent: Agent, tenant_id: str) -> None:
    status_refusal = agent_status_refusal(agent.status)
    if status_refusal is not None:
        raise HTTPException(409, status_refusal)
    if _active_agent_below_production_floor(agent):
        raise HTTPException(
            409,
            (
                "Active agent is below the production shadow-accuracy "
                f"floor ({agent.shadow_accuracy_current} < "
                f"{_effective_shadow_accuracy_floor(agent)}). "
                "Rollback to shadow and retest before running live work."
            ),
        )
    override = await check_operator_override(tenant_id, agent_id=str(agent.id))
    if override.blocked:
        raise HTTPException(
            423,
            detail={
                "error": "operator_override",
                "message": override.reason,
                "override": override.override.to_dict() if override.override else None,
            },
        )


# ── POST /agents/{id}/run ────────────────────────────────────────────────────
@router.post("/agents/{agent_id}/run")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.execute",
    rate_limit="agent-execution",
    idempotency="not-idempotent-agent-execution",
    audit_event="agents.run",
)
async def run_agent(
    agent_id: UUID,
    request: Request,
    payload: dict | None = None,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Instantiate agent from registry and execute against user input."""
    from core.runs.durable_runs import execute_hybrid_run, hybrid_runs_active

    if payload is None:
        payload = {}
    _validate_run_inputs(payload)
    if hybrid_runs_active(request):
        return await execute_hybrid_run(
            request,
            tenant_id=tenant_id,
            run_kind="agent",
            target_id=str(agent_id),
            queue_name="agents-interactive",
            request_payload={"agent_id": str(agent_id)},
            runner=lambda: run_agent(agent_id, request, payload, tenant_id, user_domains, caller),
            created_by=getattr(caller, "user_id", None),
        )
    tid = _uuid.UUID(tenant_id)
    effective_caller = _effective_caller(caller, user_domains)

    # 1. Load agent config from DB
    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        agent_row = result.scalar_one_or_none()
        if not agent_row:
            raise HTTPException(404, "Agent not found")
        # Bug sheet 2026-09-14 rows 19/22: domain RBAC + personal ownership.
        require_agent_visible(agent_row, effective_caller)
        await _require_agent_runnable(agent_row, tenant_id)
        # Traffic split: a share of the runs asked of this agent are served by another active agent.
        requested_agent_id = agent_id
        served_by_split: str | None = None
        split = agent_traffic.declared(agent_row) if agent_traffic.enabled() and agent_row.status == "active" else None
        if split is not None:
            split_cid = str(payload.get("thread_id") or payload.get("correlation_id") or "") or None
            target_row = None
            selected = agent_traffic.chooses_target(split, split_cid)
            if selected:
                target_row = (
                    await session.execute(
                        select(Agent).where(Agent.id == _uuid.UUID(split["to_agent_id"]), Agent.tenant_id == tid)
                    )
                ).scalar_one_or_none()
                if target_row is not None and not can_view_agent(target_row, effective_caller):
                    target_row = None
            chosen, served_by_split = agent_traffic.choose(
                agent_row, split_cid, lambda _id: target_row, selected=selected
            )
            if chosen is not agent_row:
                await _require_agent_runnable(chosen, tenant_id)
                agent_row = chosen
                agent_id = chosen.id
        channel_scope = getattr(request.state, "channel_answer_scope", None)
        if channel_scope is not None:
            # Internal channel context may reach only the same answer-only target.
            # Recheck after routing and DB reload; caller JSON cannot set request state.
            actual_scope = {
                "agent_id": str(agent_row.id),
                "company_id": str(agent_row.company_id) if agent_row.company_id else None,
            }
            if (
                channel_scope != actual_scope
                or agent_row.authorized_tools != []
                or (agent_row.config or {}).get("traffic_split") is not None
            ):
                raise HTTPException(409, detail={"error": "channel_context_scope_changed"})
        agent_config = _agent_to_dict(agent_row)
        review_learning = agent_config["review_learning"]
        dispatch_connector_ids = _required_connector_ids_for_agent(agent_row)
        run_agent_visibility = str(getattr(agent_row, "visibility", None) or AGENT_VISIBILITY_TENANT)
        run_agent_owner_user_id = getattr(agent_row, "owner_user_id", None)
        # FinOps: the run's attribution (use case, application, business unit, department, cost centre).
        # While thresholds are enforced the labels are server-owned (the agent's configuration, type and
        # domain): a caller's use_case or business_unit would let it relabel the run, and its ledger row,
        # out of a scoped throttle or suspension.
        attribution_token = None
        if cost_attribution.enabled():
            caller_labels = not finops_thresholds.enabled()
            attribution_token = cost_attribution.bind(
                await cost_attribution.resolve_for_agent(
                    session,
                    agent_row,
                    use_case=payload.get("use_case") if caller_labels else None,
                    application="agents",
                    business_unit=payload.get("business_unit") if caller_labels else None,
                )
            )

    # 2. Prepare execution config
    authorized_tools = agent_config.get("authorized_tools", []) or []
    correlation_id = f"run_{_uuid.uuid4().hex[:12]}"

    # Pre-flight: filter out unresolvable tools so the graph runs with what
    # the registry can actually dispatch (Session 4 BUGs 013/014/015). Many
    # auto-populated defaults in _AGENT_TYPE_DEFAULT_TOOLS are not registered
    # as connector tools today, so a hard 400 on any missing name would
    # regress newly-created default agents. Only fail if *every* authorized
    # tool is unresolvable and the agent had some to begin with — an empty
    # toolset after filtering means the agent genuinely can't do its job.
    if authorized_tools:
        try:
            missing_tools = await _validate_selected_tools(authorized_tools, tenant_id, dispatch_connector_ids)
        except (RuntimeError, TypeError, ValueError) as exc:
            logger.error(
                "agent_run_tool_validation_failed",
                agent_id=str(agent_id),
                error=str(exc),
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "tool_registry_unavailable",
                    "message": (
                        "Could not verify the agent's authorized tools. "
                        "Retry instead of running with an unvalidated tool set."
                    ),
                },
            ) from exc
        if missing_tools:
            resolvable = [t for t in authorized_tools if t not in set(missing_tools)]
            logger.warning(
                "agent_run_tools_filtered",
                agent_id=str(agent_id),
                missing=missing_tools,
                kept=resolvable,
            )
            if not resolvable:
                linked_connectors = agent_config.get("connector_ids") or []
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "tools_unavailable",
                        "message": (
                            "Agent has no resolvable tools — every entry in "
                            "authorized_tools is missing from the connector "
                            "registry. Link a connector or update the tool list."
                        ),
                        "missing_tools": missing_tools,
                        "linked_connector_ids": linked_connectors,
                    },
                )
            authorized_tools = resolvable
            agent_config["authorized_tools"] = resolvable

    # Resolve system prompt — custom text or load from prompt file
    system_prompt = agent_config.get("system_prompt_text") or ""
    if not system_prompt:
        # Try loading from the prompt template file directly (works for all agents).
        #
        # Codex 2026-04-22 audit gap #7 — the previous block swallowed
        # every prompt-load exception and fell through to a generic
        # "You are a <type> agent..." placeholder. That silently
        # downgraded the agent's behaviour whenever a configured prompt
        # was present but unreadable (permissions, disk error, wrong
        # encoding), which is exactly the wrong failure mode for an
        # enterprise automation product. Read failures now raise
        # 500 so the caller learns something is wrong; only the
        # genuinely-absent file path (no prompt_ref AND no built-in
        # module) continues to use the documented default.
        prompt_ref = agent_config.get("system_prompt_ref", "")
        if prompt_ref:
            from pathlib import Path

            prompt_path = Path(__file__).resolve().parent.parent.parent / prompt_ref
            if prompt_path.exists():
                try:
                    raw = prompt_path.read_text(encoding="utf-8")
                    for k, v in (agent_config.get("prompt_variables") or {}).items():
                        raw = raw.replace("{{" + k + "}}", v)
                    system_prompt = raw
                except (OSError, RuntimeError, TypeError, UnicodeError, ValueError) as exc:
                    logger.error(
                        "agent_prompt_file_unreadable",
                        agent_id=str(agent_id),
                        prompt_ref=prompt_ref,
                        error=str(exc),
                    )
                    raise HTTPException(
                        500,
                        detail={
                            "error": "prompt_file_unreadable",
                            "message": (
                                f"Could not read the configured prompt file "
                                f"{prompt_ref!r} for agent {agent_id}. "
                                "Refusing to run with a generic fallback. "
                                "Fix the file or clear system_prompt_ref "
                                "and set system_prompt_text instead."
                            ),
                        },
                    ) from exc
    if not system_prompt:
        # Load from prompt file via LangGraph agent module (built-in agents only).
        # ImportError / AttributeError here is a normal signal that the
        # agent type doesn't ship a hard-coded prompt module, in which
        # case we use the generic placeholder. A *different* error
        # while executing load_fn must not be silenced though — it
        # indicates a real bug in the agent module.
        try:
            import importlib

            mod = importlib.import_module(f"core.langgraph.agents.{agent_config['agent_type']}")
            load_fn = getattr(mod, "load_prompt", None) or getattr(mod, "load_ap_processor_prompt", None)
            if load_fn:
                system_prompt = load_fn(agent_config.get("prompt_variables", {}))
        except (ImportError, AttributeError):
            system_prompt = (
                f"You are a {agent_config['agent_type']} agent for the "
                f"{agent_config.get('domain', 'ops')} domain. Process the task "
                "and return JSON with status, confidence, and processing_trace."
            )
        except (KeyError, RuntimeError, TypeError, ValueError) as exc:
            logger.error(
                "agent_prompt_module_load_failed",
                agent_id=str(agent_id),
                agent_type=agent_config.get("agent_type"),
                error=str(exc),
            )
            raise HTTPException(
                500,
                detail={
                    "error": "prompt_module_broken",
                    "message": (
                        "Agent module exists but failed to load its prompt. "
                        "Refusing to run with a generic fallback — fix the "
                        "module or configure system_prompt_text directly."
                    ),
                },
            ) from exc

    # Get Grantex grant token if available (from request state or agent config)
    grant_token = ""
    grantex_config = agent_config.get("config", {}).get("grantex", {})
    if grantex_config:
        grant_token = grantex_config.get("grant_token", "")

    # PRD F-1: resolve the run's grant and ``grants.enforce_closed`` mode once
    # for both the deterministic shadow route and the LangGraph run. In ``off``
    # the legacy token above is passed through unchanged. A request that
    # authenticated with a Grantex token is bound to it: every tool call must
    # be allowed by that token as well as by the agent's grant.
    run_caller = caller_grant_from_request(request)
    run_grant = await resolve_run_grant(
        tenant_id=tenant_id,
        agent_id=str(agent_id),
        supplied_token=grant_token,
        grantex_config=grantex_config if isinstance(grantex_config, dict) else {},
        runtime="langgraph",
        **run_caller.resolve_kwargs(),
    )

    # 5a. Budget check (if cost controls configured)
    cost_controls = agent_config.get("cost_controls", {})
    monthly_cap = cost_controls.get("monthly_cost_cap_usd", 0) if cost_controls else 0
    if monthly_cap and monthly_cap > 0:
        # P3.1: Use a Postgres advisory lock keyed on agent_id to serialize
        # concurrent budget checks. Without this, two requests could both see
        # spend < cap and both proceed, causing overspend.
        async with get_tenant_session(tid) as session:
            from sqlalchemy import func as sqlfunc
            from sqlalchemy import text as sqltext

            # Acquire advisory lock for this agent (auto-released at txn end)
            # pg_advisory_xact_lock(int8) — use hash of UUID as the key
            lock_key = abs(hash(str(agent_id))) % (2**31)
            await session.execute(sqltext("SELECT pg_advisory_xact_lock(:k)"), {"k": lock_key})

            month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
            spent_result = await session.execute(
                select(sqlfunc.coalesce(sqlfunc.sum(AgentCostLedger.cost_usd), 0)).where(
                    AgentCostLedger.agent_id == agent_id,
                    AgentCostLedger.period_date >= month_start,
                )
            )
            monthly_spent = float(spent_result.scalar() or 0)
            if monthly_spent >= monthly_cap:
                return {
                    "task_id": f"msg_{_uuid.uuid4().hex[:12]}",
                    "agent_id": str(agent_id),
                    "status": "budget_exceeded",
                    "error": {
                        "code": "E1008",
                        "message": f"Monthly budget exceeded: ${monthly_spent:.2f} / ${monthly_cap:.2f}",
                    },
                    "output": {},
                    "confidence": 0,
                    "reasoning_trace": [f"Budget check: ${monthly_spent:.2f} >= cap ${monthly_cap:.2f}"],
                }

    # 5a'. FinOps thresholds: a breached organisation, application, use-case or business-unit
    # threshold alerts, throttles (a short delay) or suspends (refuses) the run.
    finops_action = None
    if finops_thresholds.enabled():
        async with get_tenant_session(tid) as session:
            decision = await finops_thresholds.check_run(session, tid, cost_attribution.current())
        if decision.action == "suspend":
            if attribution_token is not None:
                cost_attribution.reset(attribution_token)
            return finops_thresholds.refusal(decision, agent_id=str(agent_id))
        if decision.action == "throttle":
            await asyncio.sleep(decision.delay_seconds)
        finops_action = decision.as_dict() if decision.action else None
    # 5b. Execute via LangGraph runner
    from core.langgraph.checkpointer import CheckpointerUnavailableError
    from core.langgraph.runner import run_agent as langgraph_run
    from core.langgraph.thread_ids import new_thread_id

    # Server-generated and tenant-prefixed; the only copy a later resume can
    # use is the one stored on the approval row below (F-2).
    run_thread_id = new_thread_id(tid)

    # Ramesh/Uday CA Firms 2026-04-27: Shadow accuracy was stuck at
    # ~40% because the agent's connector_ids never got resolved into
    # actual decrypted credentials before tools ran. Tools called
    # `connector_cls(config or {})` with the agent-level config dict
    # (almost always None / vestigial) so every Zoho/GSTN/Tally tool
    # call hit the connector with empty auth, returned an error, and
    # the confidence-floor penalty fired. Resolving the connector_ids
    # to encrypted ConnectorConfig rows + decrypting BEFORE the
    # langgraph run fixes the root cause for any agent that has
    # connector_ids set. The merged dict is passed flat into
    # connector_config; tools currently consume `config.get(<key>)`
    # for their auth (single-connector case is the common one — multi-
    # connector with overlapping keys is a follow-up to scope into
    # per-connector dicts).
    raw_connector_ids = agent_config.get("connector_ids") or []
    if not raw_connector_ids:
        raw_connector_ids = list(_AGENT_TYPE_DEFAULT_CONNECTOR_IDS.get(agent_config.get("agent_type"), []))
    if not dispatch_connector_ids:
        dispatch_connector_ids = raw_connector_ids
    if dispatch_connector_ids:
        company_uuid = _parse_company_id(agent_config.get("company_id"))
        async with get_tenant_session(tid, company_uuid) as session:
            await _assert_connectors_ready_for_dispatch(
                session,
                tid,
                list(dispatch_connector_ids),
                company_uuid,
                agent_visibility=run_agent_visibility,
                agent_owner_user_id=run_agent_owner_user_id,
                linked_connector_ids=list(raw_connector_ids),
            )
    resolved_connector_config, resolved_connector_names = await _resolve_connector_configs(
        tenant_id=tenant_id,
        connector_ids=raw_connector_ids,
        agent_level_config=agent_config.get("config"),
        company_id=agent_config.get("company_id"),
    )
    # BUG-08 (RU-May01 verification, 2026-05-02): when an agent has
    # connector_ids declared but none resolve to a live ConnectorConfig
    # (wrong UUID stored, OAuth never completed, tenant_id mismatch),
    # the tool index must be built empty rather than fall through to
    # every globally-registered connector that exposes the same tool
    # name. The empty list is the explicit fail-closed signal to
    # ``build_tools_for_agent`` (vs. ``None`` which means "no
    # constraint — include all"). Agents that declare zero
    # connector_ids still get the unconstrained behaviour, since for
    # them the runtime has no signal that *should* have constrained
    # tools.
    if raw_connector_ids:
        connector_names_for_tools: list[str] | None = resolved_connector_names
        if not resolved_connector_names:
            logger.warning(
                "agent_run_connector_ids_unresolved_fail_closed",
                agent_id=str(agent_id),
                tenant_id=tenant_id,
                declared_connector_ids=raw_connector_ids,
            )
    else:
        connector_names_for_tools = None

    # Issue #447 / BUG-11 closure: shadow_sample dispatches need a
    # structured task that names a real, safe tool the agent is
    # authorized to call. Without that, the runner's generic exploratory
    # prompt drove gpt-4o to consistently pick zero tools → confidence
    # capped to ~0.24 floor → shadow accuracy never crossed promotion
    # gates. Each CA pack agent now persists a ``shadow_fixture`` in
    # config (populated by core/agents/packs/installer.py from
    # core/agents/packs/ca/__init__.py); on shadow_sample we either:
    #
    #   1) Call the deterministic helper (TDS only — pure math, no LLM),
    #      bypass langgraph entirely, return a fully-formed result.
    #   2) Inject the fixture's structured prompt into task_input so
    #      _build_user_message uses it instead of the generic hint.
    #
    # Non-shadow_sample dispatches and agents without a fixture see no
    # behavior change.
    incoming_action = payload.get("action", "process")
    incoming_inputs = dict(payload.get("inputs", {}) or {})
    fixture: dict[str, Any] = {}
    _shadow_route_taken = False
    if incoming_action == "shadow_sample":
        # Codex P1 on PR #449: never trust caller-supplied
        # shadow_prompt / shadow_expected_tool for shadow_sample. The
        # runner now executes shadow_prompt verbatim, so honoring an
        # API-caller override would let any client run arbitrary
        # prompts (potentially asking for write tools) under the
        # "shadow" safety guarantee. Strip them before we even read
        # the agent's fixture so the only path to shadow_prompt is
        # the trusted server-side fixture path below.
        incoming_inputs.pop("shadow_prompt", None)
        incoming_inputs.pop("shadow_expected_tool", None)
        incoming_inputs.pop("shadow_fixture_origin", None)

        cfg_block = agent_config.get("config") or {}
        if isinstance(cfg_block, dict):
            maybe_fixture = cfg_block.get("shadow_fixture")
            if isinstance(maybe_fixture, dict):
                fixture = maybe_fixture

        # Codex P2 on PR #449: gate every fixture path on the
        # fixture's expected_tool actually being in the agent's
        # current authorized_tools. Otherwise a removed/disabled
        # tool would still get scored synthetically (deterministic
        # route) or asked-for-by-name (LLM injection path), masking
        # real configuration drift. This also keeps shadow_accuracy
        # honest: if the operator removed a tool, the next shadow
        # sample falls through to the generic LLM-only floor instead
        # of producing inflated synthetic success.
        fixture_expected = fixture.get("expected_tool")
        fixture_tool_authorized = bool(
            isinstance(fixture_expected, str)
            and fixture_expected
            and _is_tool_authorized(authorized_tools or [], fixture_expected)
        )
        if fixture and not fixture_tool_authorized:
            logger.warning(
                "agent_run_shadow_fixture_tool_not_authorized",
                agent_id=str(agent_id),
                expected_tool=str(fixture_expected) if fixture_expected else "",
                authorized_tools_sample=(authorized_tools or [])[:10],
            )
            # Fall through to the generic exploratory hint — never
            # invent synthetic success for a removed tool.
            fixture = {}

        # An agent held to an output schema takes no bypass: the
        # deterministic route builds its own result, which nothing validates.
        if prompt_output_schema.enabled() and prompt_output_schema.declared(
            agent_config.get("output_schema"),
            (agent_config.get("config") or {}).get(prompt_output_schema.INLINE_KEY),
        ):
            fixture = {**fixture, "deterministic_route": ""}

        # Path 1: deterministic-route bypass for TDS. Pure math, no LLM,
        # guaranteed tool_call + high confidence. The chat handler uses
        # the same helper for #440 / BUG-17 closure; here we reuse it
        # for the shadow path. Gated on fixture_tool_authorized above.
        if fixture.get("deterministic_route") == "tds" and fixture.get("prompt"):
            # The deterministic route invokes zoho_books.calculate_tds
            # directly, so it takes the same grant check as a graph tool call
            # (PRD F-1). When refused, fall through to the graph, which checks
            # again.
            if not await direct_tool_call_permitted(
                run_grant,
                connector="zoho_books",
                tool="calculate_tds",
                tenant_id=tenant_id,
                agent_id=str(agent_id),
                agent_type=str(agent_config.get("agent_type") or ""),
                runtime="deterministic_tds",
            ):
                fixture = {**fixture, "deterministic_route": ""}
        if fixture.get("deterministic_route") == "tds" and fixture.get("prompt"):
            try:
                from api.v1._tds_routing import try_tds_deterministic_route

                det = await try_tds_deterministic_route(
                    agent_type=agent_config.get("agent_type"),
                    query=str(fixture["prompt"]),
                )
            except (ImportError, KeyError, RuntimeError, TypeError, ValueError) as exc:
                logger.warning(
                    "agent_run_shadow_tds_route_helper_raised",
                    agent_id=str(agent_id),
                    error=str(exc),
                    exc_info=True,
                )
                det = None
            if det is not None:
                # Synthesize an lg_result-shaped dict so the rest of
                # the pipeline (cost, audit, scoring) sees a uniform
                # contract.
                lg_result = {
                    "status": "completed",
                    "output": {
                        "answer": det.get("answer", ""),
                        "tool_calls": det.get("tool_calls", []),
                    },
                    "confidence": float(det.get("confidence", 0.0)),
                    "reasoning_trace": [
                        "shadow_sample → deterministic TDS route (issue #447)",
                        "calculate_tds invoked with extracted args from fixture",
                    ],
                    "tool_calls_log": det.get("tool_calls", []),
                    "tool_calls": det.get("tool_calls", []),
                    "hitl_trigger": "",
                    "error": "",
                    "explanation": {
                        "summary": "Shadow sample answered via deterministic TDS route.",
                        "tools_used": ["calculate_tds"],
                    },
                    "performance": {
                        "total_latency_ms": 0,
                        "llm_tokens_used": 0,
                        "llm_cost_usd": 0,
                    },
                }
                _shadow_route_taken = True

        # Path 2: structured prompt injection (for fixtures without
        # deterministic_route, or when the route helper bailed). The
        # runner's _build_user_message reads inputs.shadow_prompt and
        # uses it instead of the generic "exercise ONE tool" hint.
        # Note: fixture_tool_authorized gate already cleared `fixture`
        # to {} when expected_tool isn't in authorized_tools.
        if not _shadow_route_taken and fixture.get("prompt"):
            # Unconditional set — we already stripped any caller-
            # supplied shadow_prompt above.
            incoming_inputs["shadow_prompt"] = str(fixture["prompt"])
            incoming_inputs["shadow_fixture_origin"] = True
            if fixture.get("expected_tool"):
                incoming_inputs["shadow_expected_tool"] = str(fixture["expected_tool"])

    # Spend metering (off by default): the run's server-owned attribution for its model calls.
    # The user comes from effective_caller: a direct Python caller passes the Depends default.
    spend_token = spend_context.bind_scope(
        application="agents",
        agent_id=str(agent_id),
        agent_version=getattr(agent_row, "version", None),
        run_id=correlation_id,
        initiating_user_id=str(effective_caller.user_id) if effective_caller.user_id else None,
    )
    try:
        if locals().get("_shadow_route_taken"):
            # lg_result already populated by the deterministic route
            # above. Skip the langgraph dispatch.
            pass
        else:
            lg_result = await langgraph_run(
                agent_id=str(agent_id),
                agent_type=agent_config["agent_type"],
                domain=agent_config.get("domain", "ops"),
                tenant_id=tenant_id,
                system_prompt=system_prompt,
                authorized_tools=authorized_tools,
                task_input={
                    "action": incoming_action,
                    "inputs": incoming_inputs,
                    "context": payload.get("context", {}),
                    **({"attachments": payload["attachments"]} if isinstance(payload.get("attachments"), list) else {}),
                    **(
                        {"content_blocks": payload["content_blocks"]}
                        if isinstance(payload.get("content_blocks"), list)
                        else {}
                    ),
                },
                llm_model=agent_config.get("llm_model", ""),
                llm_provider=_pinned_llm_provider(agent_config.get("llm_provider"), agent_config.get("llm_config")),
                **_thinking_profile(agent_config),
                confidence_floor=float(review_learning["effective_confidence_floor"]),
                hitl_condition=(
                    "" if review_learning["confidence_condition_suppressed"] else agent_config.get("hitl_condition", "")
                ),
                grant_token=grant_token,
                run_grant=run_grant,
                connector_config=resolved_connector_config,
                connector_names=connector_names_for_tools,
                company_id=(str(agent_config["company_id"]) if agent_config.get("company_id") else None),
                thread_id=run_thread_id,
                # Structured output: the schema the agent declares (its own, or a registered name).
                output_schema=agent_config.get("output_schema"),
                output_schema_json=(agent_config.get("config") or {}).get(prompt_output_schema.INLINE_KEY),
                # Execution limits and the loop rule the agent declares (core/langgraph/limits.py).
                limits=(agent_config.get("config") or {}).get(execution_limits.LIMITS_KEY),
                # Breakpoints (core/langgraph/debugger.py): nodes the run pauses before, while the console is on.
                breakpoints=run_debugger.breakpoints_for_run(agent_config.get("config") or {}),
            )
    except CheckpointerUnavailableError as exc:
        # Postgres checkpoint store configured but unusable: refuse the run
        # (a HITL pause could not be resumed) instead of running unpersisted.
        raise HTTPException(
            status_code=503,
            detail={
                "error": "agent_checkpoint_store_unavailable",
                "reason": exc.reason,
                "message": "The agent run store is unavailable. Retry later.",
            },
        ) from None
    except (AttributeError, KeyError, RuntimeError, TypeError, ValueError) as exc:
        # Surface enough information for the caller to act on without
        # leaking secrets from the exception message. The full traceback
        # stays server-side, correlated by trace_id.
        import traceback as _tb

        trace_id = _uuid.uuid4().hex[:12]
        err_type = type(exc).__name__
        # Extract the innermost user-code frame from the traceback so we
        # can report "which attribute on what object" without leaking
        # secrets. For AttributeError this turns the opaque "internal
        # agent runtime error" into an actionable hint like
        # "'NoneType' object has no attribute 'tool_calls'".
        tb_frame = ""
        try:
            tb = _tb.extract_tb(exc.__traceback__)
            if tb:
                last = tb[-1]
                tb_frame = f"{last.filename.rsplit('/', 1)[-1]}:{last.lineno}"
        except (AttributeError, RuntimeError, TypeError, ValueError):  # noqa: S110
            pass
        exc_msg = str(exc)[:200].replace("\n", " ")
        logger.exception(
            "agent_run_error",
            agent_id=str(agent_id),
            trace_id=trace_id,
            error_type=err_type,
            frame=tb_frame,
            exc_msg=exc_msg,
        )
        # Classify to a short, safe hint.
        hint = {
            "TimeoutError": "upstream LLM or tool timed out",
            "PermissionError": "agent lacks permission for a required tool",
            "ValueError": "invalid task input",
            "KeyError": "missing required configuration",
            "AttributeError": f"missing attribute in agent runtime at {tb_frame}",
        }.get(err_type, f"internal agent runtime error at {tb_frame}")
        raise HTTPException(
            status_code=500,
            detail=f"Agent execution failed: {hint} ({err_type}). trace_id={trace_id}",
        ) from None

    task_status = lg_result.get("status", "completed")
    task_confidence = lg_result.get("confidence", 0.0)
    task_output = lg_result.get("output", {})
    task_trace = lg_result.get("reasoning_trace", [])
    hitl_trigger = lg_result.get("hitl_trigger", "")
    task_error = lg_result.get("error", "")
    perf = lg_result.get("performance", {})
    msg_id = f"msg_{_uuid.uuid4().hex[:12]}"

    # 6. Store result in audit log
    async with get_tenant_session(tid) as session:
        audit_entry = AuditLog(
            tenant_id=tid,
            company_id=_parse_company_id(agent_config.get("company_id")),
            event_type="agent.run",
            actor_type="agent",
            actor_id=str(agent_id),
            agent_id=agent_id,
            resource_type="task_result",
            resource_id=msg_id,
            action="execute",
            outcome=task_status,
            details={
                "correlation_id": correlation_id,
                "confidence": task_confidence,
                "reasoning_trace": task_trace[:10],
                "runtime": "langgraph",
                "has_hitl": bool(hitl_trigger),
                **({"grant_denial": lg_result["grant_denial"]} if lg_result.get("grant_denial") else {}),
                **({"limit": lg_result["limit"]} if lg_result.get("limit") else {}),
            },
        )
        session.add(audit_entry)

    # 6a. A run paused at a breakpoint: record the debug session the console steps (api/v1/agent_debug.py).
    if task_status == run_debugger.STATUS_PAUSED and lg_result.get("thread_id") == run_thread_id:
        try:
            await run_debugger.open_session(
                tid,
                agent_id,
                thread_id=run_thread_id,
                paused_before=list(lg_result.get("paused_before") or []),
                breakpoints=run_debugger.declared({"config": agent_config.get("config") or {}}),
                spec={
                    **_run_resume_spec(agent_config, review_learning, authorized_tools, connector_names_for_tools),
                    # Output schema, limits and connector ids (credentials are resolved again per step).
                    **_debug_resume_spec(agent_config, raw_connector_ids),
                    # A run bound to a caller token stays bound when stepped (PRD F-1).
                    **({CALLER_GRANT_KEY: run_caller.marker()} if run_caller.marker() is not None else {}),
                },
                created_by=effective_caller.user_id,
            )
        except (RuntimeError, TypeError, ValueError, OSError) as exc:
            logger.warning("agent_debug_session_record_failed", agent_id=str(agent_id), error_type=type(exc).__name__)
    # 6b. Create HITL queue entry if HITL was triggered
    if hitl_trigger:
        # The runner echoes the thread only when the graph is paused on it.
        paused_thread_id = run_thread_id if lg_result.get("thread_id") == run_thread_id else None
        if paused_thread_id is None:
            logger.warning("agent_run_hitl_without_checkpoint_thread", agent_id=str(agent_id))
        # The exact graph parameters of this run, so a resume after approval
        # re-evaluates the approval gate as it paused (core/approvals/agent_run_resume.py).
        # Server-only: stripped from every approval API response.
        resume_spec: dict[str, Any] = {}
        if paused_thread_id is not None:
            from core.approvals.agent_run_resume import RESUME_SPEC_KEY

            resume_spec[RESUME_SPEC_KEY] = _run_resume_spec(
                agent_config, review_learning, authorized_tools, connector_names_for_tools
            )
            # A run bound to a caller token stays bound after approval: the
            # resume has no token, so its tool calls are refused (PRD F-1).
            caller_marker = run_caller.marker()
            if caller_marker is not None:
                resume_spec[RESUME_SPEC_KEY][CALLER_GRANT_KEY] = caller_marker
        async with get_tenant_session(tid) as session:
            hitl_entry = HITLQueue(
                tenant_id=tid,
                agent_id=agent_id,
                workflow_run_id=None,
                # Bug sheet 2026-09-14 row 30: who triggered the run.
                requested_by_user_id=effective_caller.user_id,
                title=f"HITL: {agent_config['agent_type']} — {hitl_trigger}",
                trigger_type=(
                    "confidence_below_floor" if str(hitl_trigger).startswith("confidence ") else "policy_condition"
                ),
                priority="high" if task_confidence < 0.7 else "normal",
                assignee_role=agent_config.get("domain", "admin"),
                # Bug sheet #44 (2026-09-14): the output lives once, in
                # ``context["output"]`` — no duplicate under decision_options.
                decision_options={"options": ["approve", "reject", "override"]},
                context={
                    "correlation_id": correlation_id,
                    "run_id": msg_id,
                    "agent_type": agent_config["agent_type"],
                    "agent_status": agent_config.get("status"),
                    "confidence": task_confidence,
                    "reasoning_trace": task_trace,
                    "trigger": hitl_trigger,
                    "output": task_output,
                    # Present when the answer failed its output schema: path and message per problem.
                    **(
                        {"output_schema_errors": lg_result["output_schema_errors"]}
                        if lg_result.get("output_schema_errors")
                        else {}
                    ),
                    **resume_spec,
                },
                expires_at=datetime.now(UTC) + timedelta(hours=4),
                checkpoint_thread_id=paused_thread_id,
            )
            session.add(hitl_entry)
        from core.push.sender import notify_approval_created

        await notify_approval_created(
            tenant_id,
            item_id=str(hitl_entry.id),
            agent_name=str(agent_config.get("name") or agent_config.get("agent_type") or ""),
            action=str(hitl_trigger),
            # Personal agents notify only their owner (core/push/sender.py).
            agent_visibility=agent_config.get("visibility"),
            agent_owner_user_id=agent_config.get("owner_user_id"),
        )

    # 6c. Track running accuracy for shadow AND active agents (atomic SQL)
    #
    # BUG-012 (Ramesh 2026-04-20): shadow accuracy was reported as
    # ~40% for brand-new agents because the task_confidence defaults
    # to 0.0 when the LangGraph result doesn't carry an explicit
    # confidence field (errored runs, output-parse failures, missing
    # LLM scoring). Those 0.0 samples were being included in the
    # running average, pulling legitimate 0.7-0.85-confidence runs
    # toward ~0.4 as soon as a few parse errors hit.
    #
    # Fix: treat confidence values below 0.1 as "no-signal" samples and
    # skip them entirely. Also bump the sample count only when we're
    # actually scoring. The min-samples gate still prevents promotion
    # until enough real samples have accumulated.
    task_tool_calls = lg_result.get("tool_calls") or lg_result.get("tool_calls_log") or []
    shadow_metrics = _shadow_metric_update_decision(
        agent_status=str(agent_config.get("status") or ""),
        incoming_action=incoming_action,
        task_status=task_status,
        task_confidence=task_confidence,
        tool_calls=task_tool_calls,
    )
    if shadow_metrics["sample_counted"]:
        async with get_tenant_session(tid) as session:
            from sqlalchemy import text as sql_text

            if shadow_metrics["accuracy_updated"]:
                # Atomic increment to avoid race conditions between concurrent runs.
                await session.execute(
                    sql_text(
                        "UPDATE agents SET "
                        "shadow_sample_count = COALESCE(shadow_sample_count, 0) + 1, "
                        "shadow_scored_sample_count = COALESCE(shadow_scored_sample_count, 0) + 1, "
                        "shadow_model_confidence_current = ROUND(CAST("
                        "  (COALESCE(shadow_model_confidence_current, shadow_accuracy_current, 0) "
                        "   * COALESCE(shadow_scored_sample_count, 0) + :confidence) "
                        "  / (COALESCE(shadow_scored_sample_count, 0) + 1) AS NUMERIC), 3), "
                        "shadow_accuracy_current = ROUND(CAST("
                        "  ((COALESCE(shadow_model_confidence_current, shadow_accuracy_current, 0) "
                        "    * COALESCE(shadow_scored_sample_count, 0)) + :confidence + "
                        "   (COALESCE(shadow_human_confidence_current, 0) "
                        "    * COALESCE(shadow_feedback_count, 0) * 3)) / "
                        "  (COALESCE(shadow_scored_sample_count, 0) + 1 + "
                        "   COALESCE(shadow_feedback_count, 0) * 3) AS NUMERIC), 3) "
                        "WHERE id = :agent_id AND tenant_id = :tenant_id"
                    ),
                    {"confidence": task_confidence, "agent_id": str(agent_id), "tenant_id": tenant_id},
                )
            else:
                await session.execute(
                    sql_text(
                        "UPDATE agents SET "
                        "shadow_sample_count = COALESCE(shadow_sample_count, 0) + 1 "
                        "WHERE id = :agent_id AND tenant_id = :tenant_id"
                    ),
                    {"agent_id": str(agent_id), "tenant_id": tenant_id},
                )
            await session.commit()

    # 6d. Record cost in ledger (upsert — unique on tenant+agent+date)
    recorded_cost = await _record_cost_ledger(tid, agent_id, perf)
    if attribution_token is not None:
        cost_attribution.reset(attribution_token)
    spend_context.reset_scope(spend_token)
    if not recorded_cost:
        # AGENT-BUDGET-014: Cost ledger failures must not be silently ignored.
        # Flag the result so downstream consumers (HITL, dashboards) know
        # that budget tracking is unreliable for this run.
        task_trace.append("WARNING: cost ledger write failed — see cost_ledger_write_failed log")
        hitl_trigger = hitl_trigger or "budget_tracking_failed"

    # 7. Return result — canonical AgentRunResult shape.
    # See docs/api/agent-run-contract.md. `task_id` stays as a deprecated
    # alias for `run_id` during the v4.8 → v5.0 transition window.
    response = {
        "run_id": msg_id,
        "task_id": msg_id,  # deprecated alias, removed in v5.0
        "agent_id": str(agent_id),
        # The agent asked for and, when a traffic split sent the run elsewhere, why.
        "requested_agent_id": str(requested_agent_id),
        "served_by": served_by_split,
        "finops_action": finops_action,
        "agent_type": None,  # this endpoint invokes by id; type path is /a2a/tasks
        "correlation_id": correlation_id,
        "trace_id": tracing.current_trace_id() or None,
        "status": task_status,
        "output": task_output,
        "confidence": task_confidence,
        "reasoning_trace": task_trace,
        "tool_calls": lg_result.get("tool_calls", []),
        "runtime": "langgraph",
        "explanation": lg_result.get("explanation") or None,
        "performance": {
            "total_latency_ms": perf.get("total_latency_ms", 0),
            "llm_tokens_used": perf.get("llm_tokens_used", 0),
            "llm_cost_usd": perf.get("llm_cost_usd", 0),
        },
        "hitl_trigger": hitl_trigger or None,
        "error": task_error or None,
        "review_learning": review_learning,
    }
    if lg_result.get("grant_denial"):
        # PRD F-1 deny: the reason code for the refused tool call.
        response["grant_denial"] = lg_result["grant_denial"]
    if lg_result.get("limit"):
        # An execution limit or the loop rule stopped the run: the reason and the detail.
        response["limit"] = lg_result["limit"]
    if task_status == run_debugger.STATUS_PAUSED:
        # Paused at a breakpoint: the console steps the thread (api/v1/agent_debug.py).
        response["thread_id"] = lg_result.get("thread_id")
        response["paused_before"] = list(lg_result.get("paused_before") or [])
    if incoming_action == "shadow_sample":
        response["shadow_metrics"] = shadow_metrics
    return response


# ── POST /agents/{id}/run:stream ─────────────────────────────────────────────
@router.post("/agents/{agent_id}/run:stream")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.execute",
    rate_limit="agent-execution",
    idempotency="not-idempotent-agent-execution",
    audit_event="agents.run.stream",
)
async def stream_agent_run(
    agent_id: UUID,
    request: Request,
    payload: dict | None = None,
    replay_run_id: str | None = None,
    after_seq: int = 0,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Execute an agent run and stream live AG-UI SSE events (tokens, tools, HITL, citations, artifacts)."""
    from fastapi.responses import StreamingResponse

    from core.config import settings
    from core.langgraph.streaming import (
        RunStreamSink,
        bind_stream_sink,
        format_sse_frame,
        load_replay_events,
    )

    if not settings.streaming_runs_enabled:
        raise HTTPException(status_code=404, detail="Streaming agent runs are disabled")

    tid = _uuid.UUID(tenant_id)
    effective_caller = _effective_caller(caller, user_domains)

    # Pre-flight authorization, visibility, and runnable checks before HTTP 200 SSE headers are sent.
    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        agent_row = result.scalar_one_or_none()
        if not agent_row:
            raise HTTPException(status_code=404, detail="Agent not found")
        require_agent_visible(agent_row, effective_caller)
        await _require_agent_runnable(agent_row, tenant_id)

    last_event_hdr = request.headers.get("last-event-id", "").strip()
    cursor_seq = after_seq
    if last_event_hdr.isdigit():
        cursor_seq = max(cursor_seq, int(last_event_hdr))

    sse_headers = {
        "Cache-Control": "no-cache, no-transform",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }

    if replay_run_id and replay_run_id.strip():
        clean_replay_id = replay_run_id.strip()[:128]
        replayed = await load_replay_events(tenant_id, clean_replay_id, after_seq=cursor_seq)

        async def _replay_gen():
            for ev in replayed:
                yield format_sse_frame(ev)

        return StreamingResponse(_replay_gen(), media_type="text/event-stream", headers=sse_headers)

    if payload is None:
        payload = {}
    _validate_run_inputs(payload)

    stream_run_id = f"srun_{_uuid.uuid4().hex[:16]}"
    sink = RunStreamSink(
        tenant_id=tenant_id,
        stream_run_id=stream_run_id,
        agent_id=str(agent_id),
    )

    async def _drive_run() -> None:
        try:
            with bind_stream_sink(sink):
                await sink.emit(
                    "run.started",
                    {
                        "stream_run_id": stream_run_id,
                        "agent_id": str(agent_id),
                        "action": payload.get("action", "process"),
                    },
                )
                run_result = await run_agent(
                    agent_id=agent_id,
                    request=request,
                    payload=payload,
                    tenant_id=tenant_id,
                    user_domains=user_domains,
                    caller=caller,
                )
                await sink.flush_deltas()
                if run_result.get("status") == "hitl_triggered" or run_result.get("hitl_trigger"):
                    await sink.emit(
                        "hitl.interrupt",
                        {
                            "run_id": run_result.get("run_id"),
                            "hitl_trigger": run_result.get("hitl_trigger"),
                            "confidence": run_result.get("confidence"),
                        },
                    )
                perf = run_result.get("performance") or {}
                await sink.emit(
                    "usage.recorded",
                    {
                        "total_latency_ms": perf.get("total_latency_ms", 0),
                        "llm_tokens_used": perf.get("llm_tokens_used", 0),
                        "llm_cost_usd": perf.get("llm_cost_usd", 0),
                    },
                )
                await sink.emit("run.completed", run_result)
        except asyncio.CancelledError:
            raise
        except HTTPException as exc:
            await sink.emit(
                "run.error",
                {
                    "status_code": exc.status_code,
                    "detail": exc.detail,
                },
            )
        except (RuntimeError, ValueError, TypeError, KeyError, OSError) as exc:
            await sink.emit(
                "run.error",
                {
                    "status_code": 500,
                    "detail": f"Streaming execution failed ({type(exc).__name__})",
                },
            )
        finally:
            await sink.close()

    async def _sse_generator():
        driver = asyncio.create_task(_drive_run())
        try:
            async for frame in sink.iter_sse_frames(heartbeat_seconds=15.0):
                if await request.is_disconnected():
                    driver.cancel()
                    break
                yield frame
            await driver
        except asyncio.CancelledError:
            driver.cancel()
            raise
        finally:
            if not driver.done():
                driver.cancel()

    return StreamingResponse(_sse_generator(), media_type="text/event-stream", headers=sse_headers)


# ── POST /agents/{id}/pause ──────────────────────────────────────────────────
# Bug sheet 2026-09-14 rows 19/22: owner-or-admin (require_agent_mutable).
@router.post(
    "/agents/{agent_id}/pause",
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.lifecycle",
    rate_limit="agent-control",
    idempotency="idempotent-lifecycle-state",
    audit_event="agents.pause",
)
async def pause_agent(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    caller: Caller | None = Depends(caller_from_request),
):
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_mutable(agent, _effective_caller(caller))
        if agent.status == "paused":
            raise HTTPException(409, "Agent is already paused")
        if agent.status == "retired":
            raise HTTPException(409, "Cannot pause a retired agent")

        old_status = agent.status
        agent.status = "paused"

        event = AgentLifecycleEvent(
            tenant_id=tid,
            agent_id=agent.id,
            from_status=old_status,
            to_status="paused",
            triggered_by="api",
            reason="Agent paused via API",
        )
        session.add(event)

    # The authority the agent held goes with the pause: its cached run grants
    # are revoked and evicted, and the response says what happened.
    revocation = await revoke_agent_authority(tenant_id, str(agent_id))
    return {
        "id": str(agent_id),
        "status": "paused",
        "previous_status": old_status,
        "token_revoked": revocation.token_revoked,
        "grants_revoked": revocation.revoked,
        "grants_failed": revocation.failed,
    }


# ── POST /agents/{id}/resume ─────────────────────────────────────────────────
# Bug sheet 2026-09-14 rows 19/22: owner-or-admin (require_agent_mutable).
@router.post(
    "/agents/{agent_id}/resume",
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.lifecycle",
    rate_limit="agent-control",
    idempotency="idempotent-lifecycle-state",
    audit_event="agents.resume",
)
async def resume_agent(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    caller: Caller | None = Depends(caller_from_request),
):
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        # Locked for the transaction: a prompt edit and an activation of one agent never interleave.
        result = await session.execute(
            select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid).with_for_update()
        )
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_mutable(agent, _effective_caller(caller))
        if agent.status != "paused":
            raise HTTPException(409, f"Cannot resume agent in '{agent.status}' status; must be paused")

        # TC_AGENT-007: Look up the status the agent was in before it was paused
        # so we resume to the correct state (shadow agents must not bypass checks)
        prev_event_result = await session.execute(
            select(AgentLifecycleEvent)
            .where(
                AgentLifecycleEvent.tenant_id == tid,
                AgentLifecycleEvent.agent_id == agent_id,
                AgentLifecycleEvent.to_status == "paused",
            )
            .order_by(AgentLifecycleEvent.created_at.desc())
            .limit(1)
        )
        pause_event = prev_event_result.scalar_one_or_none()
        resume_to = pause_event.from_status if pause_event else "active"

        # If the agent was in shadow mode before pausing, resume back to shadow
        # — it must go through the promote endpoint to reach active
        if resume_to == "shadow":
            # Re-validate that shadow accuracy hasn't degraded below floor
            if (
                agent.shadow_min_samples > 0
                and agent.shadow_sample_count > 0
                and agent.shadow_accuracy_current is not None
                and agent.shadow_accuracy_current < agent.shadow_accuracy_floor
            ):
                raise HTTPException(
                    409,
                    f"Shadow accuracy {agent.shadow_accuracy_current} is below "
                    f"floor {agent.shadow_accuracy_floor}; "
                    f"use /agents/{agent_id}/retest to re-evaluate",
                )
        elif resume_to == "active" and _agent_below_production_floor(agent):
            raise HTTPException(
                409,
                (
                    "Cannot resume to active: shadow accuracy "
                    f"{agent.shadow_accuracy_current} is below production "
                    f"floor {_effective_shadow_accuracy_floor(agent)}"
                ),
            )

        resumed_by = None
        if resume_to == "active":
            # Maker-checker: a prompt changed while the agent was paused needs a second person.
            try:
                resumed_by = await prompt_activation.check_activation(
                    session, tid, agent, getattr(_effective_caller(caller), "user_id", None)
                )
            except prompt_activation.ActivationError as exc:
                raise _activation_refused(exc) from None
            try:
                await eval_gates.check_promotion(session, tid, agent)
            except eval_gates.GateError as exc:
                raise _gate_refused(exc) from None
            try:
                await registry_approval.check_promotion(session, tid, agent)
            except registry_approval.ApprovalError as exc:
                raise _approval_refused(exc) from None
            # Risk tier: the controls the tier forces, whatever the switches above say.
            try:
                await risk_tiers.check_promotion(session, tid, agent)
            except risk_tiers.TierError as exc:
                raise _tier_refused(exc) from None
            async with get_tenant_session(tid, agent.company_id) as connector_session:
                await _assert_connectors_ready_for_activation(
                    connector_session,
                    tid,
                    _required_connector_ids_for_agent(agent),
                    agent.company_id,
                )
        agent.status = resume_to
        if resume_to == "active":
            await registry_approval.follow_promotion(session, tid, agent, actor=resumed_by)

        event = AgentLifecycleEvent(
            tenant_id=tid,
            agent_id=agent.id,
            from_status="paused",
            to_status=resume_to,
            triggered_by="api",
            triggered_by_user=resumed_by,
            reason=f"Agent resumed via API to '{resume_to}'",
        )
        session.add(event)

    return {"id": str(agent_id), "status": resume_to}


# ── PUT /agents/{id}/output-schema ───────────────────────────────────────────
@router.put("/agents/{agent_id}/output-schema")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.write",
    rate_limit="agent-write",
    idempotency="idempotent-full-replace",
    audit_event="agents.output_schema.set",
)
async def set_agent_output_schema(
    agent_id: UUID,
    body: AgentOutputSchemaIn,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Give an agent its own output schema, or remove it.

    The schema is a self-contained JSON Schema for an object. It changes what
    the agent may return, so, like the prompt, it cannot be changed while the
    agent is active. It is enforced on runs while
    ``AGENTICORG_OUTPUT_SCHEMA_ENFORCED`` is on.
    """
    tid = _uuid.UUID(tenant_id)
    schema = None
    if body.schema_ is not None:
        try:
            schema = prompt_output_schema.check_inline_schema(body.schema_)
        except prompt_output_schema.OutputSchemaError as exc:
            raise HTTPException(422, str(exc)) from None
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid).with_for_update()
        )
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_mutable(agent, _effective_caller(caller, user_domains))
        if agent.status == "active":
            raise HTTPException(
                409, "The output schema is locked on active agents. Clone this agent to make changes."
            )
        config = dict(agent.config or {})
        if schema is None:
            config.pop(prompt_output_schema.INLINE_KEY, None)
        else:
            config[prompt_output_schema.INLINE_KEY] = schema
        agent.config = config
    return {
        "id": str(agent_id),
        "output_schema": schema,
        "enforced": prompt_output_schema.enabled(),
    }


def _tier_refused(exc: risk_tiers.TierError) -> HTTPException:
    return HTTPException(
        exc.status,
        detail={
            "error": risk_tiers.TRIGGER,
            "code": exc.code,
            "message": exc.message,
            "tier": exc.tier,
            "requirement": exc.requirement,
        },
    )


def _approval_refused(exc: registry_approval.ApprovalError) -> HTTPException:
    return HTTPException(
        409,
        detail={"error": registry_approval.TRIGGER, "code": exc.code, "message": exc.message, "state": exc.state},
    )


# ── PUT /agents/{id}/traffic-split ────────────────────────────────────────────
@router.put("/agents/{agent_id}/traffic-split")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.write",
    rate_limit="agent-write",
    idempotency="idempotent-full-replace",
    audit_event="agents.traffic_split.set",
)
async def set_agent_traffic_split(
    agent_id: UUID,
    body: AgentTrafficSplitIn,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Send a share of this agent's runs to another active agent of the tenant, or remove the split.

    Removing it (``{"split": null}``) is the rollback: one action, and every
    run returns to this agent. Applied while
    ``AGENTICORG_AGENT_TRAFFIC_SPLIT_ENABLED`` is on.
    """
    tid = _uuid.UUID(tenant_id)
    split = None
    if body.split is not None:
        try:
            split = agent_traffic.parse_split(body.split, own_id=agent_id)
        except agent_traffic.TrafficError as exc:
            raise HTTPException(422, str(exc)) from None
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid).with_for_update()
        )
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_mutable(agent, _effective_caller(caller, user_domains))
        if split is not None:
            if agent.status != "active":
                raise HTTPException(409, "The source agent must be active")
            target = (
                await session.execute(
                    select(Agent).where(Agent.id == _uuid.UUID(split["to_agent_id"]), Agent.tenant_id == tid)
                )
            ).scalar_one_or_none()
            if target is None:
                raise HTTPException(404, "Target agent not found")
            require_agent_visible(target, _effective_caller(caller, user_domains))
            if target.status != "active":
                raise HTTPException(409, "The target agent must be active")
        config = dict(agent.config or {})
        if split is None:
            config.pop(agent_traffic.SPLIT_KEY, None)
        else:
            config[agent_traffic.SPLIT_KEY] = split
        agent.config = config
    return {"id": str(agent_id), "split": split, "enforced": agent_traffic.enabled()}


# ── GET /agents/{id}/traffic-split ────────────────────────────────────────────
@router.get("/agents/{agent_id}/traffic-split")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.traffic_split.read",
)
async def get_agent_traffic_split(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """The agent's traffic split, if any, and whether splits are applied."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        agent = (
            await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        ).scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_visible(agent, _effective_caller(caller, user_domains))
        return {"id": str(agent_id), "split": agent_traffic.declared(agent), "enforced": agent_traffic.enabled()}


def _gate_refused(exc: eval_gates.GateError) -> HTTPException:
    detail = {"error": eval_gates.TRIGGER, "code": exc.code, "message": exc.message, **exc.detail}
    return HTTPException(409, detail=detail)


def _limits_refused(exc: execution_limits.LimitError) -> HTTPException:
    return HTTPException(422, detail={"error": "runtime_limits", "message": str(exc)})


# ── PUT /agents/{id}/limits ───────────────────────────────────────────────────
@router.put("/agents/{agent_id}/limits")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.write",
    rate_limit="agent-write",
    idempotency="idempotent-full-replace",
    audit_event="agents.limits.set",
)
async def set_agent_limits(
    agent_id: UUID,
    body: AgentLimitsIn,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Give an agent its execution limits (steps, duration, tool calls, loop rule), or remove them.

    They are enforced while ``AGENTICORG_RUNTIME_LIMITS_ENABLED`` is on, bounded by the platform's maxima.
    """
    tid = _uuid.UUID(tenant_id)
    parsed = None
    if body.limits is not None:
        try:
            parsed = execution_limits.parse_limits(body.limits)
        except execution_limits.LimitError as exc:
            raise _limits_refused(exc) from None
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid).with_for_update()
        )
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_mutable(agent, _effective_caller(caller, user_domains))
        config = dict(agent.config or {})
        if parsed is None:
            config.pop(execution_limits.LIMITS_KEY, None)
        else:
            config[execution_limits.LIMITS_KEY] = parsed
        agent.config = config
    return {
        "id": str(agent_id),
        "limits": parsed,
        "effective": execution_limits.effective(parsed).to_dict(),
        "platform": execution_limits.platform().to_dict(),
        "enforced": execution_limits.enabled(),
    }


# ── GET /agents/{id}/limits ───────────────────────────────────────────────────
@router.get("/agents/{agent_id}/limits")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.limits.read",
)
async def get_agent_limits(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """An agent's declared limits, the limits a run is held to, the platform's maxima and whether they are enforced."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_visible(agent, _effective_caller(caller, user_domains))
        declared = execution_limits.declared(agent)
    return {
        "id": str(agent_id),
        "limits": declared,
        "effective": execution_limits.effective(declared).to_dict(),
        "platform": execution_limits.platform().to_dict(),
        "enforced": execution_limits.enabled(),
    }


# ── PUT /agents/{id}/eval-gate ────────────────────────────────────────────────
@router.put("/agents/{agent_id}/eval-gate")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.write",
    rate_limit="agent-write",
    idempotency="idempotent-full-replace",
    audit_event="agents.eval_gate.set",
)
async def set_agent_eval_gate(
    agent_id: UUID,
    body: AgentEvalGateIn,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Give an agent its evaluation gate, or remove it.

    The gate names an evaluation dataset, optionally a version, the minimum
    pass rate the agent's prompt must reach there and the regression it may
    show against the prompt it replaces. It is applied at promotion and
    resume to active while ``AGENTICORG_EVAL_PROMOTION_GATE_ENABLED`` is on.
    """
    tid = _uuid.UUID(tenant_id)
    gate = None
    if body.gate is not None:
        try:
            gate = eval_gates.parse_gate(body.gate)
        except eval_gates.datasets.DatasetError as exc:
            raise HTTPException(exc.status, exc.message) from None
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid).with_for_update()
        )
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_mutable(agent, _effective_caller(caller, user_domains))
        if risk_tiers.enabled():
            from core.agent_registry import lifecycle as registry_lifecycle

            try:
                risk_tiers.check_gate_removal(await registry_lifecycle.get_entry(session, tid, agent.id), gate)
            except risk_tiers.TierError as exc:
                raise _tier_refused(exc) from None
        if gate is not None:
            try:
                await eval_gates.datasets.get_version(session, tid, _uuid.UUID(gate["dataset_id"]), gate["version"])
            except eval_gates.datasets.DatasetError as exc:
                raise HTTPException(exc.status, exc.message) from None
        config = dict(agent.config or {})
        if gate is None:
            config.pop(eval_gates.GATE_KEY, None)
        else:
            config[eval_gates.GATE_KEY] = gate
        agent.config = config
        verdict = await eval_gates.evaluate(session, tid, agent)
    return {"id": str(agent_id), "gate": gate, "verdict": verdict.to_dict()}


# ── GET /agents/{id}/eval-gate ────────────────────────────────────────────────
@router.get("/agents/{agent_id}/eval-gate")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.eval_gate.read",
)
async def get_agent_eval_gate(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """The agent's evaluation gate and whether its current prompt passes it."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        agent = (
            await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        ).scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_visible(agent, _effective_caller(caller, user_domains))
        verdict = await eval_gates.evaluate(session, tid, agent)
    return {"id": str(agent_id), "gate": eval_gates.declared(agent), "verdict": verdict.to_dict()}


# The fields of an agent that shape what the model is told.
_PROMPT_FIELDS = ("system_prompt", "system_prompt_text", "prompt_variables", "prompt_amendments")


def _activation_refused(exc: prompt_activation.ActivationError) -> HTTPException:
    return HTTPException(exc.status, exc.message)


# ── POST /agents/{id}/promote ────────────────────────────────────────────────
# Bug sheet 2026-09-14 rows 19/22: owner-or-admin (require_agent_mutable).
@router.post(
    "/agents/{agent_id}/promote",
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.lifecycle",
    rate_limit="agent-control",
    idempotency="idempotent-lifecycle-state",
    audit_event="agents.promote",
)
async def promote_agent(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    caller: Caller | None = Depends(caller_from_request),
):
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        # Locked for the transaction: a prompt edit and an activation of one agent never interleave.
        result = await session.execute(
            select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid).with_for_update()
        )
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_mutable(agent, _effective_caller(caller))

        if agent.status == "active":
            version = agent.version or "1.0.0"
            return {
                "id": str(agent_id),
                "promoted": False,
                "already_active": True,
                "from": "active",
                "to": "active",
                "from_version": version,
                "to_version": version,
            }

        new_status = _PROMOTE_MAP.get(agent.status)
        if new_status is None:
            raise HTTPException(
                409,
                f"Cannot promote agent from '{agent.status}'; valid promotion statuses: {list(_PROMOTE_MAP.keys())}",
            )

        # For shadow->active, validate minimum shadow samples met
        # Skip validation entirely when shadow_min_samples=0 (opt-out)
        if agent.status == "shadow" and agent.shadow_min_samples > 0:
            from core.feedback.shadow_learning import scored_shadow_sample_count

            scored_samples = scored_shadow_sample_count(agent)
            if scored_samples < agent.shadow_min_samples:
                raise HTTPException(
                    409,
                    f"Shadow agent has {scored_samples}/{agent.shadow_min_samples} scored samples "
                    f"({agent.shadow_sample_count} total); cannot promote until minimum is met",
                )
            if agent.shadow_accuracy_current is None:
                raise HTTPException(
                    409,
                    "Shadow accuracy not yet computed; run shadow samples first",
                )
            required_accuracy = _effective_shadow_accuracy_floor(agent)
            if agent.shadow_accuracy_current < required_accuracy:
                raise HTTPException(
                    409,
                    f"Shadow accuracy {agent.shadow_accuracy_current} is below floor {required_accuracy}",
                )
            # The blended accuracy above is dominated by model self-reported
            # confidence when no human has reviewed the agent. Require real
            # human evidence before an agent may act unsupervised.
            from core.feedback.shadow_learning import promotion_evidence_gate

            evidence = promotion_evidence_gate(agent)
            if not evidence["ok"]:
                raise HTTPException(409, evidence["reason"])

        async with get_tenant_session(tid, agent.company_id) as connector_session:
            await _assert_connectors_ready_for_activation(
                connector_session,
                tid,
                _required_connector_ids_for_agent(agent),
                agent.company_id,
            )
        # Maker-checker: a changed prompt is put into production by someone other than its author.
        activator = None
        if new_status == "active":
            try:
                activator = await prompt_activation.check_activation(
                    session, tid, agent, getattr(_effective_caller(caller), "user_id", None)
                )
            except prompt_activation.ActivationError as exc:
                raise _activation_refused(exc) from None
            # Evaluation gate: the prompt going into production has passed its dataset.
            try:
                await eval_gates.check_promotion(session, tid, agent)
            except eval_gates.GateError as exc:
                raise _gate_refused(exc) from None
            # Registry: the agent has been approved by a second person.
            try:
                await registry_approval.check_promotion(session, tid, agent)
            except registry_approval.ApprovalError as exc:
                raise _approval_refused(exc) from None
            # Risk tier: the controls the tier forces, whatever the switches above say.
            try:
                await risk_tiers.check_promotion(session, tid, agent)
            except risk_tiers.TierError as exc:
                raise _tier_refused(exc) from None
        old_status = agent.status
        old_version = agent.version or "1.0.0"
        new_version = _next_agent_version(old_version)
        # The unique constraint on (agent_id, version) protects against duplicates;
        # we still probe so promote returns a fresh version, but cap the probe at
        # 100 attempts so a misbehaving session mock can't infinite-loop us.
        for _ in range(100):
            existing = (
                await session.execute(
                    select(AgentVersion).where(
                        AgentVersion.agent_id == agent.id,
                        AgentVersion.version == new_version,
                    )
                )
            ).scalar_one_or_none()
            if not isinstance(existing, AgentVersion):
                break
            new_version = _next_agent_version(new_version)

        existing_shadow_snapshot = (
            await session.execute(
                select(AgentVersion).where(
                    AgentVersion.agent_id == agent.id,
                    AgentVersion.version == old_version,
                )
            )
        ).scalar_one_or_none()
        if not isinstance(existing_shadow_snapshot, AgentVersion):
            session.add(
                _agent_version_snapshot(
                    agent,
                    old_version,
                    is_verified_good=True,
                )
            )

        agent.status = new_status
        if new_status == "active":
            await registry_approval.follow_promotion(session, tid, agent, actor=activator)
        agent.version = new_version
        session.add(_agent_version_snapshot(agent, new_version, is_verified_good=True))

        event = AgentLifecycleEvent(
            tenant_id=tid,
            agent_id=agent.id,
            from_status=old_status,
            to_status=new_status,
            triggered_by="api",
            triggered_by_user=activator,
            reason=f"Promoted from {old_status} to {new_status}",
            shadow_accuracy=agent.shadow_accuracy_current,
            shadow_samples=agent.shadow_sample_count,
        )
        session.add(event)

    return {
        "id": str(agent_id),
        "promoted": True,
        "from": old_status,
        "to": new_status,
        "from_version": old_version,
        "to_version": new_version,
    }


# ── POST /agents/{id}/retire ───────────────────────────────────────────────────
# Bug sheet 2026-09-14 rows 19/22: owner-or-admin (require_agent_mutable).
@router.post(
    "/agents/{agent_id}/retire",
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.lifecycle",
    rate_limit="agent-control",
    idempotency="idempotent-lifecycle-state",
    audit_event="agents.retire",
)
async def retire_agent(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    caller: Caller | None = Depends(caller_from_request),
):
    """Retire an agent — marks as retired, removes from active fleet."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_mutable(agent, _effective_caller(caller))
        if agent.status == "retired":
            raise HTTPException(409, "Agent is already retired")

        allowed = _LIFECYCLE_FSM.get(agent.status, [])
        if "retired" not in allowed:
            raise HTTPException(
                409,
                f"Cannot retire agent from '{agent.status}' status",
            )

        old_status = agent.status
        agent.status = "retired"
        await registry_approval.follow_retirement(
            session, tid, agent, actor=getattr(_effective_caller(caller), "user_id", None)
        )

        event = AgentLifecycleEvent(
            tenant_id=tid,
            agent_id=agent.id,
            from_status=old_status,
            to_status="retired",
            triggered_by="api",
            reason="Agent retired via API",
        )
        session.add(event)

    revocation = await revoke_agent_authority(tenant_id, str(agent_id))
    return {
        "id": str(agent_id),
        "status": "retired",
        "previous_status": old_status,
        "token_revoked": revocation.token_revoked,
        "grants_revoked": revocation.revoked,
        "grants_failed": revocation.failed,
    }


# ── POST /agents/{id}/retest ─────────────────────────────────────────────────
@router.post("/agents/{agent_id}/retest")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.lifecycle",
    rate_limit="agent-control",
    idempotency="idempotent-shadow-retest-reset",
    audit_event="agents.retest",
)
async def retest_agent(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    caller: Caller | None = Depends(caller_from_request),
):
    """TC_AGENT-008: Reset shadow counters, including while paused from shadow."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid).with_for_update()
        )
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        # Bug sheet 2026-09-14 rows 19/22: retest had no gate at all.
        require_agent_mutable(agent, _effective_caller(caller))
        shadow_origin = agent.status == "shadow"
        if agent.status == "paused":
            pause_event = (
                await session.execute(
                    select(AgentLifecycleEvent)
                    .where(
                        AgentLifecycleEvent.tenant_id == tid,
                        AgentLifecycleEvent.agent_id == agent_id,
                        AgentLifecycleEvent.to_status == "paused",
                    )
                    .order_by(AgentLifecycleEvent.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            shadow_origin = pause_event is not None and pause_event.from_status == "shadow"
        if not shadow_origin:
            raise HTTPException(
                409,
                f"Cannot retest agent in '{agent.status}' status; must be in shadow mode or paused from shadow",
            )

        old_sample_count = agent.shadow_sample_count
        old_accuracy = float(agent.shadow_accuracy_current) if agent.shadow_accuracy_current is not None else None

        agent.shadow_sample_count = 0
        agent.shadow_scored_sample_count = 0
        agent.shadow_accuracy_current = None
        agent.shadow_model_confidence_current = None
        agent.shadow_human_confidence_current = None
        agent.shadow_feedback_count = 0

        event = AgentLifecycleEvent(
            tenant_id=tid,
            agent_id=agent.id,
            from_status="shadow",
            # Preserve the shadow origin for resume's latest-pause lookup,
            # including after repeated retests; retest never lifts the pause.
            to_status=agent.status,
            triggered_by="api",
            reason="Shadow counters reset for re-evaluation",
            shadow_accuracy=old_accuracy,
            shadow_samples=old_sample_count,
        )
        session.add(event)

    return {
        "id": str(agent_id),
        "retest": True,
        "shadow_sample_count": 0,
        "shadow_accuracy_current": None,
        "previous_sample_count": old_sample_count,
        "previous_accuracy": old_accuracy,
    }


# ── POST /agents/{id}/rollback ───────────────────────────────────────────────
# Bug sheet 2026-09-14 rows 19/22: owner-or-admin (require_agent_mutable).
@router.post(
    "/agents/{agent_id}/rollback",
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.lifecycle",
    rate_limit="agent-control",
    idempotency="idempotent-rollback-to-previous-version",
    audit_event="agents.rollback",
)
async def rollback_agent(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    caller: Caller | None = Depends(caller_from_request),
):
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_mutable(agent, _effective_caller(caller))

        # Find the previous verified-good version (not the current one)
        versions_result = await session.execute(
            select(AgentVersion)
            .where(
                AgentVersion.tenant_id == tid,
                AgentVersion.agent_id == agent_id,
                AgentVersion.version != agent.version,
            )
            .order_by(AgentVersion.created_at.desc())
            .limit(1)
        )
        prev_version = versions_result.scalar_one_or_none()
        if not prev_version:
            # Only an active agent can be rolled back to shadow via the
            # lifecycle-event checkpoint. Skip the extra query entirely
            # for non-active agents — there is nothing to roll back to.
            if agent.status == "active":
                transition = (
                    await session.execute(
                        select(AgentLifecycleEvent)
                        .where(
                            AgentLifecycleEvent.tenant_id == tid,
                            AgentLifecycleEvent.agent_id == agent_id,
                            AgentLifecycleEvent.from_status == "shadow",
                            AgentLifecycleEvent.to_status == "active",
                        )
                        .order_by(AgentLifecycleEvent.created_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                old_status = agent.status
                agent.status = "shadow"
                checkpoint_note = (
                    "using lifecycle checkpoint; no prior version snapshot existed"
                    if transition is not None
                    else "without a prior checkpoint; restoring shadow state for re-evaluation"
                )
                event = AgentLifecycleEvent(
                    tenant_id=tid,
                    agent_id=agent.id,
                    from_status=old_status,
                    to_status="shadow",
                    triggered_by="api",
                    reason=(f"Rolled back active agent to shadow {checkpoint_note}"),
                    shadow_accuracy=agent.shadow_accuracy_current,
                    shadow_samples=agent.shadow_sample_count,
                )
                session.add(event)
                return {
                    "id": str(agent_id),
                    "rolled_back": True,
                    "from_version": agent.version,
                    "to_version": agent.version,
                    "from_status": old_status,
                    "to_status": "shadow",
                    "checkpoint_available": transition is not None,
                }
            raise HTTPException(409, "No previous version to rollback to")

        old_status = agent.status
        old_version = agent.version

        # Restore agent fields from the prior version snapshot
        agent.system_prompt_ref = prev_version.system_prompt
        agent.authorized_tools = prev_version.authorized_tools
        agent.hitl_condition = prev_version.hitl_policy.get("condition", agent.hitl_condition)
        agent.llm_config = prev_version.llm_config
        agent.llm_model = prev_version.llm_config.get("model", agent.llm_model)
        agent.llm_provider = prev_version.llm_config.get("provider")
        agent.llm_fallback = prev_version.llm_config.get("fallback_model", agent.llm_fallback)
        agent.confidence_floor = prev_version.confidence_floor
        agent.version = prev_version.version
        new_status = "shadow" if old_status == "active" else old_status
        agent.status = new_status

        event = AgentLifecycleEvent(
            tenant_id=tid,
            agent_id=agent.id,
            from_status=old_status,
            to_status=new_status,
            triggered_by="api",
            reason=(f"Rolled back from version {old_version} to {prev_version.version}"),
            shadow_accuracy=agent.shadow_accuracy_current,
            shadow_samples=agent.shadow_sample_count,
        )
        session.add(event)

    return {
        "id": str(agent_id),
        "rolled_back": True,
        "from_version": old_version,
        "to_version": prev_version.version,
        "from_status": old_status,
        "to_status": new_status,
    }


# ── POST /agents/{id}/clone ──────────────────────────────────────────────────
# Bug sheet 2026-09-14 rows 19/22: owner-or-admin on the source agent.
@router.post(
    "/agents/{agent_id}/clone",
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.write",
    rate_limit="agent-write",
    idempotency="not-idempotent-agent-clone",
    audit_event="agents.clone",
)
async def clone_agent(
    agent_id: UUID,
    body: AgentCloneRequest,
    tenant_id: str = Depends(get_current_tenant),
    caller: Caller | None = Depends(caller_from_request),
):
    tid = _uuid.UUID(tenant_id)
    effective_caller = _effective_caller(caller)
    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        parent = result.scalar_one_or_none()
        if not parent:
            raise HTTPException(404, "Parent agent not found")
        require_agent_mutable(parent, effective_caller)
        # Maker-checker: a clone carries a prompt its creator chose; it does not start active.
        try:
            await prompt_activation.check_new_agent_status(tid, body.initial_status or "shadow")
        except prompt_activation.ActivationError as exc:
            raise _activation_refused(exc) from None
        try:
            registry_approval.check_new_agent_status(body.initial_status or "shadow")
        except registry_approval.ApprovalError as exc:
            raise _approval_refused(exc) from None
        # Admins keep the source's visibility/owner; a non-admin (who can only
        # mutate their own personal agent) always gets a personal clone they own.
        if effective_caller.is_admin:
            clone_is_personal = is_personal_agent(parent)
            clone_visibility = AGENT_VISIBILITY_PERSONAL if clone_is_personal else AGENT_VISIBILITY_TENANT
            clone_owner_user_id = getattr(parent, "owner_user_id", None) if clone_is_personal else None
        else:
            clone_visibility, clone_owner_user_id = resolve_new_agent_ownership(
                effective_caller, AGENT_VISIBILITY_PERSONAL, parent.domain
            )

        clone_company_id = (
            _parse_company_id(body.overrides.get("company_id"))
            if "company_id" in body.overrides
            else getattr(parent, "company_id", None)
        )
        if clone_company_id is not None:
            company_result = await session.execute(
                select(Company.id).where(
                    Company.id == clone_company_id,
                    Company.tenant_id == tid,
                )
            )
            if company_result.scalar_one_or_none() is None:
                raise HTTPException(404, "Company not found")

        # Validate scope ceiling: clone cannot have higher-privilege tools
        if body.overrides.get("authorized_tools"):
            parent_tools = set(parent.authorized_tools or [])
            clone_tools = set(body.overrides["authorized_tools"])
            if not clone_tools.issubset(parent_tools):
                extra = clone_tools - parent_tools
                raise HTTPException(
                    403,
                    f"Clone cannot exceed parent scope ceiling; unauthorized tools: {sorted(extra)}",
                )

        clone = Agent(
            tenant_id=tid,
            name=body.name,
            agent_type=body.agent_type,
            domain=parent.domain,
            description=parent.description,
            system_prompt_ref=body.overrides.get("system_prompt", parent.system_prompt_ref),
            system_prompt_text=body.overrides.get("system_prompt_text", parent.system_prompt_text),
            prompt_variables=body.overrides.get("prompt_variables", parent.prompt_variables),
            llm_model=parent.llm_model,
            llm_provider=parent.llm_provider,
            llm_fallback=parent.llm_fallback,
            llm_config=parent.llm_config,
            confidence_floor=Decimal(str(body.overrides.get("confidence_floor", parent.confidence_floor))),
            hitl_condition=parent.hitl_condition,
            max_retries=parent.max_retries,
            authorized_tools=body.overrides.get("authorized_tools", parent.authorized_tools),
            output_schema=parent.output_schema,
            status=body.initial_status or "shadow",
            version="1.0.0",
            parent_agent_id=parent.id,
            shadow_comparison_agent_id=(
                _uuid.UUID(body.shadow_comparison_agent) if body.shadow_comparison_agent else parent.id
            ),
            shadow_min_samples=parent.shadow_min_samples,
            shadow_accuracy_floor=parent.shadow_accuracy_floor,
            cost_controls=parent.cost_controls,
            scaling=parent.scaling,
            ttl_hours=parent.ttl_hours,
            # Copy persona fields from parent, allow overrides
            employee_name=body.overrides.get("employee_name", body.name),
            avatar_url=body.overrides.get("avatar_url", parent.avatar_url),
            designation=body.overrides.get("designation", parent.designation),
            specialization=body.overrides.get("specialization", parent.specialization),
            routing_filter=body.overrides.get("routing_filter", parent.routing_filter),
            # Codex 2026-04-22 audit gap #6 — clone dropped company_id and
            # connector_ids, so the new agent looked valid in the UI but
            # lost the company scope and connector bindings the original
            # depended on. Preserve both by default (overrides can still
            # move the clone to a different company or clear connectors).
            company_id=(clone_company_id),
            connector_ids=list(body.overrides.get("connector_ids", parent.connector_ids or [])),
            reporting_to=body.overrides.get("reporting_to", parent.reporting_to),
            org_level=body.overrides.get("org_level", parent.org_level),
            owner_user_id=clone_owner_user_id,
            visibility=clone_visibility,
        )
        await _assert_connector_links_allowed(
            session,
            tid,
            list(clone.connector_ids or []),
            agent_visibility=clone_visibility,
            agent_owner_user_id=clone_owner_user_id,
            caller=effective_caller,
        )
        session.add(clone)
        try:
            await session.flush()
        except IntegrityError as exc:
            raise HTTPException(
                409,
                f"An agent named '{clone.employee_name}' of type '{clone.agent_type}' already exists",
            ) from exc

        # The clone's prompt is its creator's choice: recorded as its first author.
        prompt_activation.record_initial_prompt(session, tid, clone, effective_caller.user_id)
        prompt_activation.record_created_active(session, tid, clone, effective_caller.user_id)

        # Create initial version snapshot for clone
        version_row = AgentVersion(
            tenant_id=tid,
            agent_id=clone.id,
            version=clone.version,
            system_prompt=clone.system_prompt_ref,
            authorized_tools=clone.authorized_tools,
            hitl_policy={"condition": clone.hitl_condition},
            llm_config=clone.llm_config,
            confidence_floor=clone.confidence_floor,
            deployed_at=datetime.now(UTC),
        )
        session.add(version_row)

    return {
        "clone_id": str(clone.id),
        "status": clone.status,
        "parent_id": str(agent_id),
    }


# ── GET /agents/{id}/prompt-history ────────────────────────────────────────
@router.get("/agents/{agent_id}/prompt-history")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.sensitive.prompt_history",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.prompt_history.read",
)
async def get_prompt_history(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Return prompt edit audit trail for an agent."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        agent = (
            await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        ).scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_visible(agent, _effective_caller(caller, user_domains))
        result = await session.execute(
            select(PromptEditHistory)
            .where(
                PromptEditHistory.agent_id == agent_id,
                PromptEditHistory.tenant_id == tid,
                # Edits only: the row that records who set a new agent's first
                # prompt is authorship for maker-checker, not an edit.
                or_(
                    PromptEditHistory.prompt_before.is_not(None),
                    PromptEditHistory.change_reason.is_distinct_from(prompt_activation.INITIAL_PROMPT_REASON),
                ),
            )
            .order_by(PromptEditHistory.created_at.desc())
            .limit(50)
        )
        entries = result.scalars().all()

    return [
        {
            "id": str(e.id),
            "agent_id": str(e.agent_id),
            "edited_by": str(e.edited_by) if e.edited_by else None,
            "prompt_before": e.prompt_before,
            "prompt_after": e.prompt_after,
            "change_reason": e.change_reason,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in entries
    ]


# ── GET /agents/{id}/budget ────────────────────────────────────────────────
@router.get("/agents/{agent_id}/budget")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.sensitive.budget.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.budget.read",
)
async def get_agent_budget(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Return current budget usage for an agent."""
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_visible(agent, _effective_caller(caller, user_domains))

        cost_controls = agent.cost_controls or {}
        monthly_cap = cost_controls.get("monthly_cost_cap_usd", 0)
        daily_budget = cost_controls.get("daily_token_budget", 0)

        # Query monthly spend
        from sqlalchemy import func as sqlfunc

        month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
        spent_q = await session.execute(
            select(
                sqlfunc.coalesce(sqlfunc.sum(AgentCostLedger.cost_usd), 0),
                sqlfunc.coalesce(sqlfunc.sum(AgentCostLedger.token_count), 0),
                sqlfunc.coalesce(sqlfunc.sum(AgentCostLedger.task_count), 0),
            ).where(
                AgentCostLedger.agent_id == agent_id,
                AgentCostLedger.period_date >= month_start,
            )
        )
        row = spent_q.fetchone()
        monthly_spent = float(row[0]) if row else 0
        monthly_tokens = int(row[1]) if row else 0
        monthly_tasks = int(row[2]) if row else 0

    pct_used = (monthly_spent / monthly_cap * 100) if monthly_cap > 0 else 0
    warnings = []
    if pct_used >= 100:
        warnings.append("Monthly budget exceeded — agent will be paused on next run")
    elif pct_used >= 80:
        warnings.append("Monthly budget at 80%+ — approaching limit")

    return {
        "agent_id": str(agent_id),
        "monthly_cap_usd": monthly_cap,
        "monthly_spent_usd": round(monthly_spent, 4),
        "monthly_pct_used": round(pct_used, 1),
        "monthly_tokens": monthly_tokens,
        "monthly_tasks": monthly_tasks,
        "daily_token_budget": daily_budget,
        "warnings": warnings,
    }


# ═══════════════════════════════════════════════════════════════════════════
# FEEDBACK LOOP — Self-Improving Agents (PRD v4 Section 8)
# ═══════════════════════════════════════════════════════════════════════════


# ── POST /agents/{id}/feedback ──────────────────────────────────────────────
@router.post("/agents/{agent_id}/feedback")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.feedback.write",
    rate_limit="agent-feedback",
    idempotency="not-idempotent-feedback-submit",
    audit_event="agents.feedback.submit",
)
async def submit_agent_feedback(
    agent_id: UUID,
    body: AgentFeedbackSubmit,
    tenant_id: str = Depends(get_current_tenant),
    user: dict = Depends(get_current_user),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Submit feedback (thumbs up/down, correction, HITL reject) for an agent run.

    The actor is recorded from the authenticated session, never from the
    body: learned rules are derived from this data and must be attributable.
    """
    from core.feedback.collector import submit_feedback

    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        agent = (
            await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        ).scalar_one_or_none()
        if agent is None:
            raise HTTPException(404, "Agent not found")
        require_agent_visible(agent, _effective_caller(caller, user_domains))

    result = await submit_feedback(
        agent_id=str(agent_id),
        run_id=body.run_id,
        feedback_type=body.feedback_type,
        text=body.text,
        corrected_output=body.corrected_output,
        original_output=body.original_output,
        tenant_id=tenant_id,
        actor_id=str(user.get("sub") or user.get("user_id") or "") or None,
    )

    if result.get("status") == "error":
        raise HTTPException(422, result.get("message", "Invalid feedback"))

    return result


# ── GET /agents/{id}/feedback ───────────────────────────────────────────────
@router.get("/agents/{agent_id}/feedback")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.sensitive.feedback.list",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.feedback.list",
)
async def list_agent_feedback(
    agent_id: UUID,
    limit: int = 50,
    offset: int = 0,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """List feedback entries for an agent (paginated)."""
    from core.feedback.collector import list_feedback

    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        agent = (
            await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        ).scalar_one_or_none()
        if agent is None:
            raise HTTPException(404, "Agent not found")
        require_agent_visible(agent, _effective_caller(caller, user_domains))

    entries = await list_feedback(
        agent_id=str(agent_id),
        tenant_id=tenant_id,
        limit=min(limit, 100),
        offset=max(offset, 0),
    )
    return {"agent_id": str(agent_id), "feedback": entries, "count": len(entries)}


# ── GET /agents/{id}/explanation/latest ─────────────────────────────────────
@router.get("/agents/{agent_id}/explanation/latest")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.sensitive.explanation.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.explanation.latest",
)
async def get_latest_explanation(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Derive a real, human-readable explanation of the agent's most recent
    run from stored `AgentTaskResult` data, or direct-run audit evidence when enabled.

    Replaces the mock explanation that used to live in the UI
    (`ui/src/pages/AgentDetail.tsx`, removed in PR-C1). Returns the empty
    state when the agent hasn't run yet — callers must handle
    ``has_run: false`` rather than fabricating bullets.

    Response shape:
      {
        "has_run": bool,
        "run_id": str | None,
        "status": str | None,
        "confidence": float | None,
        "bullets": list[str],     # derived from hitl, confidence, tool usage
        "tools_cited": list[str], # unique tool names from tool_calls
        "hitl_required": bool,
        "hitl_decision": str | None,
        "duration_ms": int,
        "completed_at": ISO str | None,
      }
    """
    from core.config import settings
    from core.models.agent_task_result import AgentTaskResult

    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        agent = (
            await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        ).scalar_one_or_none()
        if agent is None:
            raise HTTPException(404, "Agent not found")
        require_agent_visible(agent, _effective_caller(caller, user_domains))
        row = (
            await session.execute(
                select(AgentTaskResult)
                .where(
                    AgentTaskResult.agent_id == agent_id,
                    AgentTaskResult.tenant_id == tid,
                )
                .order_by(AgentTaskResult.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

        # Direct /run writes an agent.run audit row, not AgentTaskResult.
        # Keep the same authenticated agent visibility boundary and use only
        # the existing tenant/agent index; no provider call or history rewrite.
        if settings.agent_explanation_audit_enabled:
            direct_run = (
                await session.execute(
                    select(AuditLog)
                    .where(
                        AuditLog.tenant_id == tid,
                        AuditLog.agent_id == agent_id,
                        AuditLog.event_type == "agent.run",
                        AuditLog.resource_type == "task_result",
                        AuditLog.action == "execute",
                    )
                    .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if direct_run is not None and (row is None or direct_run.created_at > row.created_at):
                return _direct_run_explanation(direct_run)

    if row is None:
        return {
            "has_run": False,
            "run_id": None,
            "status": None,
            "confidence": None,
            "bullets": [],
            "tools_cited": [],
            "hitl_required": False,
            "hitl_decision": None,
            "duration_ms": 0,
            "completed_at": None,
        }

    # Derive bullets from real trace — no hardcoded filler.
    bullets: list[str] = []
    tool_calls_list = row.tool_calls or []
    tools_cited = sorted({(tc.get("tool") if isinstance(tc, dict) else None) or "" for tc in tool_calls_list} - {""})

    if tools_cited:
        bullets.append(
            f"Called {len(tool_calls_list)} tool invocation"
            f"{'s' if len(tool_calls_list) != 1 else ''} "
            f"across {len(tools_cited)} distinct tool"
            f"{'s' if len(tools_cited) != 1 else ''}: " + ", ".join(tools_cited)
        )
    else:
        bullets.append("No tool calls were required for this run.")

    if row.confidence is not None:
        pct = int(round(row.confidence * 100))
        bullets.append(f"Confidence was {pct}% ({row.status}).")

    if row.hitl_required:
        decision = row.hitl_decision or "pending review"
        bullets.append(f"HITL gate triggered — {decision}.")
    else:
        bullets.append("No HITL gate conditions were met.")

    if row.error_message:
        # Constant summary (no exception text in the response body).
        bullets.append("The run ended with an error — see the audit log.")

    return {
        "has_run": True,
        "run_id": str(row.id),
        "status": row.status,
        "confidence": row.confidence,
        "bullets": bullets,
        "tools_cited": tools_cited,
        "hitl_required": row.hitl_required,
        "hitl_decision": row.hitl_decision,
        "duration_ms": row.duration_ms,
        "completed_at": row.created_at.isoformat() if row.created_at else None,
    }


def _direct_run_explanation(row: AuditLog) -> dict[str, Any]:
    """Explain recorded facts only: legacy audits do not contain tool-call details."""
    import math

    details = row.details if isinstance(row.details, dict) else {}
    raw_confidence = details.get("confidence")
    confidence = None
    if isinstance(raw_confidence, (int, float)) and not isinstance(raw_confidence, bool):
        if 0 <= raw_confidence <= 1 and math.isfinite(raw_confidence):
            confidence = float(raw_confidence)
    bullets = [f"Recorded runtime status: {row.outcome}."]
    if confidence is not None:
        bullets.append(f"Confidence was {round(confidence * 100)}% ({row.outcome}).")
    bullets.append("Tool-call details were not captured in this run record.")
    hitl_required = row.outcome == "hitl_triggered" or details.get("has_hitl") is True
    if hitl_required:
        bullets.append("Review outcome is available in Approvals; no decision is inferred here.")
    return {
        "has_run": True,
        "run_id": row.resource_id,
        "status": row.outcome,
        "confidence": confidence,
        "bullets": bullets,
        "tools_cited": [],
        "tool_usage_recorded": False,
        "record_source": "direct_run_audit",
        "hitl_required": hitl_required,
        "hitl_decision": None,
        "duration_ms": 0,
        "completed_at": row.created_at.isoformat() if row.created_at else None,
    }


# ── POST /agents/{id}/feedback/analyze ──────────────────────────────────────
@router.post("/agents/{agent_id}/feedback/analyze")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.feedback.analyze",
    rate_limit="agent-control",
    idempotency="not-idempotent-analysis-job",
    audit_event="agents.feedback.analyze",
)
async def analyze_agent_feedback(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Trigger feedback analysis to generate prompt amendment suggestions."""
    from core.feedback.analyzer import analyze_feedback

    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        agent = (
            await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        ).scalar_one_or_none()
        if agent is None:
            raise HTTPException(404, "Agent not found")
        require_agent_visible(agent, _effective_caller(caller, user_domains))

    result = await analyze_feedback(
        agent_id=str(agent_id),
        tenant_id=tenant_id,
    )
    return {"agent_id": str(agent_id), **result}


# ── GET /agents/{id}/amendments ─────────────────────────────────────────────
@router.get("/agents/{agent_id}/amendments")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.sensitive.amendments.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="agents.amendments.list",
)
async def list_agent_amendments(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """List current prompt amendments (learned rules) for an agent."""
    tid = _uuid.UUID(tenant_id)
    amendments: list[str] = []

    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_visible(agent, _effective_caller(caller, user_domains))

        # prompt_amendments is a JSONB list on the agent record
        raw = getattr(agent, "prompt_amendments", None) or []
        if isinstance(raw, list):
            amendments = [str(a) for a in raw]

    return {
        "agent_id": str(agent_id),
        "amendments": amendments,
        "count": len(amendments),
    }


# ── DELETE /agents/{id} ─────────────────────────────────────────────────────
# Bug sheet 2026-09-14 rows 19/22: owner-or-admin (require_agent_mutable).
@router.delete(
    "/agents/{agent_id}",
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.write",
    rate_limit="agent-write",
    idempotency="idempotent-delete-by-agent-id",
    audit_event="agents.delete",
)
async def delete_agent(
    agent_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
    caller: Caller | None = Depends(caller_from_request),
):
    """Delete an agent without row-level FK fragility.

    Agents have execution history, prompt history, HITL rows, workflow steps,
    org-chart links, and optional sales assignments. A physical row delete
    succeeds only for agents with no remaining references and fails
    intermittently for agents that have actually been used. Treat user-facing
    deletion as a lifecycle state transition instead: hide the agent from all
    normal fleet surfaces, preserve audit/history, and clear live references
    that could route new work to the deleted agent.
    """
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid))
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_mutable(agent, _effective_caller(caller, user_domains))

        if agent.status == "deleted":
            return {"id": str(agent_id), "deleted": True, "status": "deleted", "already_deleted": True}

        deletable_statuses = {"paused", "retired", "inactive", "shadow"}
        if agent.status not in deletable_statuses:
            raise HTTPException(
                409,
                f"Cannot delete agent in '{agent.status}' status. Pause or retire the agent first.",
            )

        # Audit log entry before deletion (all NOT NULL fields populated)
        audit = AuditLog(
            tenant_id=tid,
            company_id=agent.company_id,
            event_type="agent.deleted",
            actor_type="user",
            actor_id="api",
            agent_id=agent_id,
            action="delete",
            outcome="success",
            resource_type="agent",
            resource_id=str(agent_id),
            details={"agent_name": agent.name, "agent_type": agent.agent_type},
        )
        session.add(audit)

        previous_status = agent.status

        # Clear active/live references so deleted agents cannot remain in
        # routing, approval, org-chart, workflow, or sales assignment paths.
        await session.execute(
            update(Agent)
            .where(Agent.tenant_id == tid, Agent.parent_agent_id == agent_id)
            .values(parent_agent_id=None, reporting_to=None)
        )
        await session.execute(
            update(Agent)
            .where(Agent.tenant_id == tid, Agent.shadow_comparison_agent_id == agent_id)
            .values(shadow_comparison_agent_id=None)
        )
        await session.execute(
            update(StepExecution)
            .where(StepExecution.tenant_id == tid, StepExecution.agent_id == agent_id)
            .values(agent_id=None)
        )
        await session.execute(
            update(LeadPipeline)
            .where(LeadPipeline.tenant_id == tid, LeadPipeline.assigned_agent_id == agent_id)
            .values(assigned_agent_id=None)
        )
        await session.execute(
            update(ApprovalPolicy)
            .where(ApprovalPolicy.tenant_id == tid, ApprovalPolicy.agent_id == agent_id)
            .values(agent_id=None)
        )

        # Pending HITL items should not remain actionable once the agent is
        # deleted. Historical execution rows stay intact for explanations and
        # audit review.
        await session.execute(
            HITLQueue.__table__.delete().where(
                HITLQueue.tenant_id == tid,
                HITLQueue.agent_id == agent_id,
            )
        )

        lifecycle = AgentLifecycleEvent(
            tenant_id=tid,
            agent_id=agent_id,
            from_status=previous_status,
            to_status="deleted",
            triggered_by="user",
            reason="agent_deleted",
        )
        session.add(lifecycle)

        config = dict(agent.config or {})
        config["deleted_at"] = datetime.now(UTC).isoformat()
        config["deleted_by"] = "api"
        agent.config = config
        agent.status = "deleted"
        agent.updated_at = datetime.now(UTC)
        session.add(agent)

    return {"id": str(agent_id), "deleted": True, "status": "deleted"}


# ── DELETE /agents/{id}/amendments/{index} ──────────────────────────────────
# Bug sheet 2026-09-14 rows 19/22: owner-or-admin (require_agent_mutable).
@router.delete(
    "/agents/{agent_id}/amendments/{index}",
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.sensitive.amendments.write",
    rate_limit="agent-write",
    idempotency="idempotent-delete-by-index",
    audit_event="agents.amendments.delete",
)
async def delete_agent_amendment(
    agent_id: UUID,
    index: int,
    tenant_id: str = Depends(get_current_tenant),
    caller: Caller | None = Depends(caller_from_request),
):
    """Remove a learned rule that a human reviewer rejects.

    Learned rules are prepended to the system prompt on every run, so an
    unwanted or wrong rule must be revocable by a tenant admin (or, since
    bug sheet 2026-09-14 rows 19/22, a personal agent's owner) without a
    redeploy.
    """
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tid).with_for_update()
        )
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(404, "Agent not found")
        require_agent_mutable(agent, _effective_caller(caller))
        raw = getattr(agent, "prompt_amendments", None) or []
        amendments = [str(a) for a in raw] if isinstance(raw, list) else []
        if index < 0 or index >= len(amendments):
            raise HTTPException(404, f"No amendment at index {index}")
        removed = amendments.pop(index)
        agent.prompt_amendments = amendments
        session.add(
            AuditLog(
                tenant_id=tid,
                company_id=agent.company_id,
                event_type="agent.amendment_removed",
                actor_type="user",
                actor_id="api",
                agent_id=agent.id,
                resource_type="agent",
                resource_id=str(agent.id),
                action="delete",
                outcome="success",
                details={"index": index, "amendment": removed[:500]},
            )
        )

    return {"agent_id": str(agent_id), "removed": removed, "count": len(amendments)}
