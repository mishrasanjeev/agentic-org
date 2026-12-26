"""NL query chat endpoint — routes user questions to domain agents."""

from __future__ import annotations

import asyncio
import json as _json
import re
import uuid as _uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError

from api.deps import get_current_tenant, get_user_domains
from api.route_metadata import route_meta
from api.v1.agents import _pinned_llm_provider, _record_cost_ledger
from auth.run_grants import direct_tool_call_permitted, resolve_run_grant
from core.config import (
    is_strict_runtime_env,
    redis_connection_resilience_kwargs,
    redis_socket_timeout_kwargs,
    redis_url_from_env,
    settings,
)
from core.conversation import context as conversation_context
from core.conversation import fallbacks as conversation_fallbacks
from core.conversation import runtime as conversation_runtime
from core.database import get_tenant_session
from core.governance.agent_status import refusal_for as agent_status_refusal
from core.governance.operator_override import check as check_operator_override
from core.insights.context import entrypoint as insights_entrypoint
from core.langgraph import limits as execution_limits
from core.models.agent import Agent
from core.models.hitl import HITLQueue
from core.ownership import (
    AGENT_VISIBILITY_PERSONAL,
    Caller,
    agent_ownership_fields,
    agent_visibility_clause,
    caller_from_request,
    require_agent_visible,
    shared_agents_only_clause,
)
from core.spend import context as spend_context

router = APIRouter()
_log = structlog.get_logger()

# ---------------------------------------------------------------------------
# Domain keyword routing (heuristic — augmented by dynamic DB lookup)
# ---------------------------------------------------------------------------

_DOMAIN_KEYWORDS: dict[str, list[str]] = {
    "finance": [
        "invoice",
        "payment",
        "revenue",
        "expense",
        "profit",
        "loss",
        "tax",
        "gst",
        "tds",
        "balance sheet",
        "p&l",
        "ledger",
        "accounts",
        "receivable",
        "payable",
        "cash flow",
        "audit",
        "billing",
        "salary",
        "reimbursement",
        "budget",
        "forecast",
        "reconciliation",
        "bank",
        # TC_004: a CFO-sense query like "what is our cash runway" never
        # matched because "cash flow" is a distinct bigram from "cash" and
        # "runway". Adding the standalone finance lexicon so the common
        # metrics questions route to the CFO agent.
        "cash",
        "runway",
        "burn",
        "burn rate",
        "liquidity",
        "working capital",
        "receivables",
        "payables",
        "arr",
        "mrr",
        "ebitda",
        "gross margin",
        "net income",
        "financials",
    ],
    "hr": [
        "employee",
        "leave",
        "attendance",
        "payroll",
        "hiring",
        "recruit",
        "onboarding",
        "performance",
        "appraisal",
        "resign",
        "termination",
        "headcount",
        "attrition",
        "training",
        "compliance",
        "policy",
        "hr",
    ],
    "marketing": [
        "campaign",
        "lead",
        "seo",
        "social media",
        "content",
        "brand",
        "advertising",
        "conversion",
        "funnel",
        "email marketing",
        "analytics",
        "engagement",
        "traffic",
        "impression",
        "click",
        "ctr",
        "ad spend",
    ],
    "operations": [
        "inventory",
        "supply chain",
        "logistics",
        "warehouse",
        "shipping",
        "vendor",
        "procurement",
        "order",
        "fulfillment",
        "delivery",
        "sla",
        "ops",
        "operations",
        "workflow",
        "process",
        "ticket",
    ],
    "sales": [
        "deal",
        "pipeline",
        "quota",
        "crm",
        "prospect",
        "close",
        "opportunity",
        "commission",
        "territory",
        "forecast",
        "customer",
        "client",
        "contract",
    ],
    "communications": [
        "email",
        "gmail",
        "inbox",
        "outbox",
        "mail",
        "slack",
        "notification",
        "message",
        "announcement",
        "memo",
        "newsletter",
        "whatsapp",
        "sms",
        "calendar",
        "meeting",
        "schedule",
        "send email",
        "read email",
    ],
}

# Maps keyword-routing domain names to DB domain values
_DOMAIN_TO_DB_DOMAIN: dict[str, str] = {
    "finance": "finance",
    "hr": "hr",
    "marketing": "marketing",
    "operations": "ops",
    "sales": "marketing",
    "communications": "comms",
}


def _classify_domain(query: str) -> str:
    """Return the best-matching domain for a query using keyword overlap."""
    query_lower = query.lower()
    scores: dict[str, int] = {}
    for domain, keywords in _DOMAIN_KEYWORDS.items():
        score = sum(1 for kw in keywords if re.search(r"\b" + re.escape(kw) + r"\b", query_lower))
        if score > 0:
            scores[domain] = score
    if not scores:
        return "general"
    return max(scores, key=scores.get)  # type: ignore[arg-type]


def _chat_routing_clause(caller: Caller | None):
    """Agents chat may pick for ``caller`` (bug sheet 2026-09-14 row 30).

    Shared agents the caller may see plus the caller's OWN personal agents,
    never another user's personal agent -- not even for an admin, because
    routing is automatic selection. No human caller: shared agents only.
    """
    if caller is None or caller.user_id is None:
        return shared_agents_only_clause(Agent)
    return and_(
        agent_visibility_clause(Agent, caller),
        or_(
            shared_agents_only_clause(Agent),
            and_(Agent.visibility == AGENT_VISIBILITY_PERSONAL, Agent.owner_user_id == caller.user_id),
        ),
    )


async def _find_agent_for_domain(
    domain: str,
    tenant_id: str,
    company_id: _uuid.UUID,
    caller: Caller | None = None,
) -> tuple[str, str | None, str | None, list[str]]:
    """Find the best active agent for a domain from the DB.

    Returns (agent_display_name, agent_id_str, agent_type, authorized_tools)
    or falls back to a default. Only agents in :func:`_chat_routing_clause`
    for ``caller`` are candidates.
    """
    db_domain = _DOMAIN_TO_DB_DOMAIN.get(domain, domain)
    try:
        tid = _uuid.UUID(tenant_id)
        async with get_tenant_session(tid, company_id) as session:
            result = await session.execute(
                select(Agent)
                .where(
                    Agent.tenant_id == tid,
                    Agent.company_id == company_id,
                    Agent.domain == db_domain,
                    Agent.status.in_(["active", "shadow"]),
                    _chat_routing_clause(caller),
                )
                .order_by(Agent.status.asc(), Agent.created_at.desc())
                .limit(1)
            )
            agent = result.scalar_one_or_none()
            if agent:
                display = agent.employee_name or agent.name
                # An agent with no tools gets none — no static type/domain
                # defaults (bug sheet #46, 2026-09-14).
                tools = list(agent.authorized_tools or [])
                return display, str(agent.id), agent.agent_type, tools
    # enterprise-gate: broad-except-ok reason=chat-agent-display-read-model-falls-back-to-static-names
    except Exception:
        _log.warning("chat_agent_lookup_failed", domain=domain)

    # Fallback display names when no DB agents exist
    fallback_agents: dict[str, str] = {
        "finance": "CFO Agent (Ananya)",
        "hr": "CHRO Agent (Priya)",
        "marketing": "CMO Agent (Rahul)",
        "operations": "COO Agent (Vijay)",
        "sales": "Sales Agent (Meera)",
        "communications": "Comms Agent (Arjun)",
    }
    fallback_name = fallback_agents.get(domain, "General Assistant")
    return fallback_name, None, None, []


# ---------------------------------------------------------------------------
# Session history — Redis-backed with in-memory fallback
# ---------------------------------------------------------------------------

# enterprise-gate: process-local-ok reason=relaxed-env-only-chat-session-fallback
_sessions: dict[str, list[dict]] = {}
_SESSION_TTL_SECONDS = 86400  # 24 hours

_redis_client: Any = None


def _chat_sessions_strict() -> bool:
    env = getattr(settings, "env", "development")
    runtime_env = env if isinstance(env, str) else "development"
    return is_strict_runtime_env(runtime_env)


try:
    import redis.asyncio as _aioredis

    _redis_url = redis_url_from_env(default_db=0)
    _redis_client = _aioredis.from_url(
        _redis_url,
        decode_responses=True,
        **redis_socket_timeout_kwargs(),
        **redis_connection_resilience_kwargs(),
    )
# enterprise-gate: broad-except-ok reason=chat-session-strict-runtime-refuses-memory-fallback-on-use
except Exception:
    if _chat_sessions_strict():
        _log.error("chat_redis_unavailable_strict_runtime")
    else:
        _log.info("chat_redis_unavailable_using_memory_fallback")


def _session_key(tenant_id: str, company_id: str, agent_id: str = "", user_id: str = "") -> str:
    """Compose the Redis bucket key for chat history.

    Root-cause fix for the 2026-04-22 review isolation gap: without
    ``agent_id`` in the key, every agent you talked to under one company
    shared the same bucket — a support agent's chat would leak into the
    accounting agent's sidebar. When the caller provides an agent id,
    scope the history to it. Callers that omit ``agent_id`` continue to
    use the legacy bucket so we don't orphan existing sessions.

    ``user_id`` (the authenticated principal) is always part of the key:
    chat history is per user, and two members of the same tenant/company
    must never read each other's conversations.
    """
    base = f"{tenant_id}:{company_id}"
    if agent_id:
        base = f"{base}:{agent_id}"
    return f"{base}:u:{user_id}" if user_id else base


def _session_user_id(request: Request) -> str:
    """Authenticated principal for chat-history scoping. Fails closed."""
    claims = getattr(request.state, "claims", None) or {}
    user_id = claims.get("agenticorg:user_id") or claims.get("sub") or getattr(request.state, "user_sub", "")
    if not user_id:
        raise HTTPException(401, "Not authenticated")
    return str(user_id)


async def _load_session(key: str) -> list[dict]:
    """Load session history from Redis, falling back to in-memory dict."""
    if _redis_client is not None:
        try:
            raw = await _redis_client.get(f"chat:session:{key}")
            if raw:
                return _json.loads(raw)
            return []
        # enterprise-gate: broad-except-ok reason=chat-session-strict-runtime-reraises-redis-read-failure
        except Exception as exc:
            if _chat_sessions_strict():
                raise RuntimeError("Chat session Redis read failed in strict runtime") from exc
            _log.debug("chat_redis_load_fallback", key=key)
    if _chat_sessions_strict():
        raise RuntimeError("Chat sessions require Redis in strict runtime")
    return _sessions.get(key, [])


async def _save_session(key: str, entries: list[dict]) -> None:
    """Persist session history to Redis, falling back to in-memory dict."""
    if _redis_client is not None:
        try:
            await _redis_client.set(
                f"chat:session:{key}",
                _json.dumps(entries, default=str),
                ex=_SESSION_TTL_SECONDS,
            )
            return
        # enterprise-gate: broad-except-ok reason=chat-session-strict-runtime-reraises-redis-write-failure
        except Exception as exc:
            if _chat_sessions_strict():
                raise RuntimeError("Chat session Redis write failed in strict runtime") from exc
            _log.debug("chat_redis_save_fallback", key=key)
    if _chat_sessions_strict():
        raise RuntimeError("Chat sessions require Redis in strict runtime")
    _sessions[key] = entries


# ---------------------------------------------------------------------------
# Output formatting helper (BUG TC-002)
# ---------------------------------------------------------------------------

# Internal/security fields that should never appear in chat output
_INTERNAL_FIELDS = {
    "status",
    "confidence",
    "trace",
    "tool_calls",
    "signature",
    "sig_hash",
    "hash",
    "hmac",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "password",
    "api_key",
    "correlation_id",
    "thread_id",
    "trace_id",
    "request_id",
    "tenant_id",
    "agent_id",
    "extras",
    "metadata",
    "debug",
    "debug_info",
    "debugging_information",
    "internal_id",
    "internal_ids",
    "tool_outputs",
    "tool_results",
    "tool_calls_log",
}


_READABLE_KEYS = (
    "text",
    "content",
    "answer",
    "response",
    "message",
    "summary",
    "result",
    "raw_output",
)


def _try_parse_dict_string(raw: str) -> Any | None:
    """If ``raw`` is the JSON/Python-repr text of a dict or list, return
    the parsed object. Otherwise return ``None``.

    Used to unwrap LangChain message blocks that the runner sometimes
    serializes as ``"{'type': 'text', 'text': '...'}"`` (single-quoted
    Python repr) or as JSON. ``ast.literal_eval`` is intentionally used
    instead of ``eval`` — it accepts only literal types (dict, list,
    str, int, etc.) and raises on anything that would execute code.
    """
    stripped = raw.lstrip()
    if not stripped.startswith(("{", "[")):
        return None
    import ast
    import json as _json

    for parser in (_json.loads, ast.literal_eval):
        try:
            parsed = parser(raw)
        except (ValueError, SyntaxError):
            continue
        if isinstance(parsed, (dict, list)):
            return parsed
    return None


def _extract_readable(val: Any) -> str | None:
    """Best-effort extract of user-facing text from a nested LLM payload.

    TC_008 (Aishwarya 2026-04-24): agents sometimes return a structured
    block like ``{"type": "text", "text": "...", "extras": {"signature":
    "..."}}`` as the ``answer``. The old code did ``str(val)`` on the
    dict, which produces Python repr with SINGLE quotes and leaks the
    raw block into chat bubbles. Recurse through known text-carrying
    keys instead.

    Returns ``None`` when no readable text can be extracted so the
    caller can fall back to its own formatting.
    """
    if val is None:
        return None
    if isinstance(val, str):
        s = val.strip()
        unwrapped = _try_parse_dict_string(s)
        if unwrapped is not None:
            return _extract_readable(unwrapped)
        return s if s else None
    if isinstance(val, (int, float, bool)):
        return str(val)
    if isinstance(val, dict):
        for key in _READABLE_KEYS:
            inner = val.get(key)
            text = _extract_readable(inner)
            if text:
                return text
        return None
    if isinstance(val, (list, tuple)):
        parts: list[str] = []
        for item in val:
            text = _extract_readable(item)
            if text:
                parts.append(text)
        return "\n".join(parts) if parts else None
    return None


def _format_agent_output(output: dict | str | Any) -> str:
    """Convert a LangGraph agent output dict into a human-readable string.

    The agent runner may return:
      * a free-text string,
      * a dict containing ``raw_output`` (LLM didn't return JSON),
      * a dict with standard ``answer``/``response`` keys, or
      * a dict with arbitrary structured fields.

    Never returns a raw JSON/Python dict repr as the user-facing answer.
    """
    if isinstance(output, str):
        # Issue #438 (post-#434 prod observation 2026-05-03): the runner
        # sometimes hands us a string that is the *Python repr* of a
        # ``{"type": "text", "text": "..."}`` LangChain message wrapper —
        # single quotes, escaped \n's. Returning it verbatim leaks the
        # whole repr into the chat bubble. Try to parse it as JSON or a
        # Python literal and recurse so the unwrapped text is what the
        # user sees. Bare text strings fall through unchanged.
        unwrapped = _try_parse_dict_string(output)
        if unwrapped is not None:
            return _format_agent_output(unwrapped)
        return output
    if not isinstance(output, dict):
        text = _extract_readable(output)
        return text if text is not None else str(output)
    # Free-text response (LLM didn't return JSON)
    if "raw_output" in output and output["raw_output"]:
        raw = output["raw_output"]
        # The raw_output may itself be a JSON or Python-repr string — try
        # both so the unwrap also works for runs where raw_output stores
        # the LangChain {type, text} block as a Python repr (single
        # quotes). Issue #438 part 2: prod-verified post-#439 deploy.
        if isinstance(raw, str):
            unwrapped = _try_parse_dict_string(raw)
            if unwrapped is not None:
                if isinstance(unwrapped, dict):
                    text = _extract_readable(unwrapped)
                    if text:
                        return text
                return _format_agent_output(unwrapped)
            return raw
        text = _extract_readable(raw)
        if text:
            return text
    # Standard answer/response keys — recurse through nested structured
    # blocks (TC_008 fix) so a payload like ``answer={type, text, ...}``
    # renders as just the text.
    for key in ("answer", "response", "message", "summary", "result"):
        if key in output and output[key]:
            text = _extract_readable(output[key])
            if text:
                return text
    # Bare text/content block at top level (e.g.
    # ``{"type": "text", "text": "..."}``) — TC_008 fix.
    for key in ("text", "content"):
        if key in output and isinstance(output[key], str) and output[key].strip():
            return output[key]
    # Format remaining structured output as readable text.
    lines = []
    for k, v in output.items():
        if k in _INTERNAL_FIELDS:
            continue
        if isinstance(v, (dict, list)):
            continue  # skip nested structures
        lines.append(f"{k.replace('_', ' ').title()}: {v}")
    return "\n".join(lines) if lines else "Task completed successfully."


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class ChatQueryRequest(BaseModel):
    query: str
    company_id: str = ""
    agent_id: str = ""
    thread_id: str = ""
    attachments: list[str] | None = None
    content_blocks: list[dict[str, Any]] | None = None


class ChatQueryResponse(BaseModel):
    answer: str
    agent: str
    confidence: float
    domain: str
    hitl_trigger: str | None = None
    hitl_item_id: str | None = None
    # Issue #440 (TDS deterministic route) and Wave 2 LangGraph chat parity:
    # populated whenever real tool invocations happened; ``None`` when no tools ran.
    tool_calls: list[dict] | None = None
    citations: list[dict[str, Any]] | None = None
    artifacts: list[dict[str, Any]] | None = None
    thread_id: str | None = None
    message_id: str | None = None
    # Conversational services (core/conversation/): the outcome of a banking
    # turn (ask, clarify, confirm, execute, escalate) when the message was one.
    conversation: dict | None = None


class ChatThreadCreateRequest(BaseModel):
    company_id: str = ""
    agent_id: str = ""
    title: str | None = None


class ChatThreadUpdateRequest(BaseModel):
    title: str | None = None
    pinned: bool | None = None
    archived: bool | None = None


class ChatThreadStreamRequest(BaseModel):
    query: str = ""
    company_id: str = ""
    agent_id: str = ""
    attachments: list[str] | None = None
    content_blocks: list[dict[str, Any]] | None = None
    parent_message_id: str | None = None


async def _record_chat_hitl(
    *,
    tenant_id: str,
    agent_id: str | None,
    agent_type: str | None,
    agent_name: str,
    domain: str,
    query: str,
    hitl_trigger: str | None,
    confidence: float,
    hitl_context: dict[str, Any] | None = None,
    requested_by_user_id: _uuid.UUID | None = None,
) -> bool:
    """Persist chat-triggered HITL so the approval queue is not bypassed.

    The /agents/{id}/run endpoint creates HITLQueue rows after LangGraph
    execution. Chat previously only surfaced text, so deterministic policy
    gates such as high-value TDS calculations had no approval artifact.
    """
    if not hitl_trigger:
        return True
    if not agent_id:
        return False
    try:
        tid = _uuid.UUID(tenant_id)
        aid = _uuid.UUID(agent_id)
    except (TypeError, ValueError):
        return False

    context = {
        "source": "chat",
        "query": query[:2000],
        "agent_type": agent_type,
        "agent_name": agent_name,
        "domain": domain,
        "confidence": confidence,
        "trigger": hitl_trigger,
    }
    if hitl_context:
        context.update(hitl_context)

    try:
        async with get_tenant_session(tid) as session:
            agent_row = (
                await session.execute(select(Agent).where(Agent.id == aid, Agent.tenant_id == tid))
            ).scalar_one_or_none()
            hitl_item = HITLQueue(
                tenant_id=tid,
                agent_id=aid,
                workflow_run_id=None,
                title=f"HITL: {agent_type or agent_name} — {hitl_trigger}",
                trigger_type="chat_policy",
                priority="high",
                assignee_role=domain or "admin",
                requested_by_user_id=requested_by_user_id,
                # Bug sheet #44 (2026-09-14): context is stored once, in
                # ``context`` (which carries ``output``), not duplicated here.
                decision_options={"options": ["approve", "reject", "override"]},
                context=context,
                expires_at=datetime.now(UTC) + timedelta(hours=4),
            )
            session.add(hitl_item)
        from core.push.sender import notify_approval_created

        # A personal agent's approval push goes to its owner only (row 30).
        push_scope = agent_ownership_fields(agent_row) if agent_row is not None else {}
        await notify_approval_created(
            str(tid),
            item_id=str(hitl_item.id),
            agent_name=agent_name or agent_type or "",
            action=str(hitl_trigger),
            agent_visibility=push_scope.get("visibility"),
            agent_owner_user_id=push_scope.get("owner_user_id"),
        )
        return True
    # enterprise-gate: broad-except-ok reason=chat-hitl-queue-failure-returns-retryable-503
    except Exception:  # noqa: BLE001
        _log.warning("chat_hitl_queue_create_failed", agent_id=agent_id, exc_info=True)
        return False


def _raise_chat_hitl_persist_failed(agent_id: str | None, trigger: str | None) -> None:
    raise HTTPException(
        status_code=503,
        detail={
            "error": "chat_hitl_queue_unavailable",
            "message": (
                "The agent requires human approval, but the approval queue could "
                "not be persisted. Retry instead of treating this chat response as approved."
            ),
            "agent_id": agent_id,
            "hitl_trigger": trigger,
        },
    )


class ChatMessage(BaseModel):
    id: str
    role: str
    text: str
    agent: str | None = None
    domain: str | None = None
    confidence: float | None = None
    timestamp: str


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


async def _load_routed_agent(
    tenant_id: str, company_id: _uuid.UUID, agent_id: str, caller: Caller | None = None
) -> Any | None:
    """Agent row for a keyword-routed agent (sheet #31 and row 30, 2026-09-14).

    ``_find_agent_for_domain`` returns only display fields, so the provider
    pin and the ownership used by the connector dispatch guard are read here.
    A read failure is a 503 rather than a silent unpinned run on whatever
    provider the model name happens to resolve to.
    """
    tid = _uuid.UUID(tenant_id)
    try:
        async with get_tenant_session(tid, company_id) as session:
            agent = (
                await session.execute(
                    select(Agent).where(
                        Agent.id == _uuid.UUID(agent_id),
                        Agent.tenant_id == tid,
                        Agent.company_id == company_id,
                        _chat_routing_clause(caller),
                    )
                )
            ).scalar_one_or_none()
            return agent
    except (OSError, RuntimeError, SQLAlchemyError) as exc:
        _log.error("chat_agent_provider_lookup_failed", agent_id=agent_id, error=str(exc))
        raise HTTPException(
            status_code=503,
            detail={
                "error": "chat_agent_execution_failed",
                "message": "The agent's model configuration could not be read. Retry shortly.",
                "agent_id": agent_id,
            },
        ) from exc


async def _append_history(
    tenant_id: str,
    company_uuid: Any,
    body: ChatQueryRequest,
    request: Request,
    answer: str,
    agent_name: str,
    domain: str,
    confidence: float | None,
    fallback: str | None = None,
) -> None:
    """Store the turn in the caller's session history (Redis-backed, BUG #22).

    Root-cause fix for the 2026-04-22 review on chat history
    isolation: the session key was only ``tenant_id:company_id``, so
    history from agent A leaked into agent B's sidebar when the user
    switched agents with the same company context. When the caller
    scopes the query to a specific ``agent_id``, scope the history
    bucket to it too. The ``agent_id`` suffix is opaque to Redis and
    costs nothing; callers that don't pass ``agent_id`` keep the old
    bucket layout.
    """
    session_key = _session_key(tenant_id, str(company_uuid), body.agent_id, _session_user_id(request))
    entries = await _load_session(session_key)
    now = datetime.now(UTC).isoformat()
    entries.append({"id": str(_uuid.uuid4()), "role": "user", "text": body.query, "timestamp": now})
    agent_entry: dict[str, Any] = {
        "id": str(_uuid.uuid4()),
        "role": "agent",
        "text": answer,
        "agent": agent_name,
        "domain": domain,
        "confidence": confidence,
        "timestamp": now,
    }
    if fallback:
        # The fallback streak is read back from the history on the next query.
        agent_entry[conversation_fallbacks.FALLBACK_KEY] = fallback
    entries.append(agent_entry)
    await _save_session(session_key, entries)


@router.post("/chat/query", response_model=ChatQueryResponse)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.agent_execution.external_tool_sensitive.write",
    rate_limit="chat-query",
    idempotency="not_idempotent-appends-chat-history-and-may-trigger-hitl",
    audit_event="chat.query",
)
async def chat_query(
    body: ChatQueryRequest,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
):
    """Accept a natural-language query, route to domain agent, return answer."""
    from core.runs.durable_runs import execute_hybrid_run, hybrid_runs_active

    if hybrid_runs_active(request):
        caller = caller_from_request(request)
        return await execute_hybrid_run(
            request,
            tenant_id=tenant_id,
            run_kind="chat",
            target_id=str(body.agent_id) if getattr(body, "agent_id", None) else None,
            queue_name="agents-interactive",
            request_payload={"agent_id": str(body.agent_id) if getattr(body, "agent_id", None) else None},
            runner=lambda: chat_query(body, request, tenant_id, user_domains),
            created_by=getattr(caller, "user_id", None),
        )
    from api.v1.agents import _require_company_for_tenant

    company_uuid = await _require_company_for_tenant(tenant_id, body.company_id)
    caller = caller_from_request(request)
    resolved_attachments: list[dict[str, Any]] = []
    if body.attachments or body.content_blocks:
        from core.chat.service import ChatAttachmentNotFoundError, ChatService
        from core.llm.blocks import extract_attachment_asset_ids

        referenced_asset_ids = extract_attachment_asset_ids(
            {
                "attachments": body.attachments or [],
                "content_blocks": body.content_blocks or [],
            }
        )
        if referenced_asset_ids:
            try:
                resolved_attachments = await ChatService().resolve_attachments(
                    tenant_id=_uuid.UUID(tenant_id),
                    asset_ids=referenced_asset_ids,
                )
            except ChatAttachmentNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
    agent_connector_ids: list[str] = []
    agent_system_prompt = ""
    agent_llm_provider: str | None = None
    # The agent's own execution limits (core/langgraph/limits.py); the
    # runner applies them only while AGENTICORG_RUNTIME_LIMITS_ENABLED is on.
    agent_limits: dict[str, Any] | None = None
    # Ownership of the agent that will run, for the personal-connector guard
    # in _assert_connectors_ready_for_dispatch (bug sheet 2026-09-14 rows 19/30).
    # Unknown agent: shared semantics, so any personal connector is refused.
    agent_visibility = "tenant"
    agent_owner_user_id: _uuid.UUID | None = None
    agent_linked_connector_ids: list[str] = []
    # If the caller specified an agent_id, look it up directly instead of
    # relying on keyword-based domain classification. An id that does not
    # resolve to an agent the caller may see is a 404 — never a silent
    # fallback to keyword routing (bug sheet #53, 2026-09-14).
    if body.agent_id:
        try:
            aid = _uuid.UUID(body.agent_id)
        except ValueError:
            raise HTTPException(404, "Agent not found") from None
        tid = _uuid.UUID(tenant_id)
        async with get_tenant_session(tid, company_uuid) as session:
            agent = (
                await session.execute(
                    select(Agent).where(
                        Agent.id == aid,
                        Agent.tenant_id == tid,
                        Agent.company_id == company_uuid,
                    )
                )
            ).scalar_one_or_none()
            if agent is None:
                raise HTTPException(404, "Agent not found")
            # Domain RBAC for shared agents, owner/admin for personal ones
            # (bug sheet 2026-09-14 rows 30/53); 404 either way.
            require_agent_visible(agent, caller)
            status_refusal = agent_status_refusal(agent.status)
            if status_refusal is not None:
                raise HTTPException(409, status_refusal)
            domain = agent.domain or "general"
            agent_name = agent.employee_name or agent.name
            agent_id: str | None = str(agent.id)
            agent_type = agent.agent_type
            # An agent with no tools gets none — no static type/domain
            # defaults (bug sheet #46, 2026-09-14).
            agent_tools = list(agent.authorized_tools or [])
            agent_connector_ids = list(agent.connector_ids or [])
            agent_system_prompt = agent.system_prompt_text or ""
            agent_llm_provider = _pinned_llm_provider(
                getattr(agent, "llm_provider", None), getattr(agent, "llm_config", None)
            )
            agent_limits = execution_limits.declared(agent)
            agent_visibility = agent_ownership_fields(agent)["visibility"]
            agent_owner_user_id = getattr(agent, "owner_user_id", None)
            agent_linked_connector_ids = list(agent_connector_ids)
    else:
        domain = _classify_domain(body.query)
        # Keyword routing must not hand a domain-limited caller an agent
        # outside their domains (bug sheet #53, 2026-09-14). Refuse before
        # the lookup so the answer does not reveal whether such an agent
        # exists; "general" (no keyword hit) is only refused if it would
        # actually pick an out-of-domain agent.
        picked_domain = _DOMAIN_TO_DB_DOMAIN.get(domain, domain)
        domain_denied = isinstance(user_domains, list) and picked_domain not in user_domains
        if domain_denied and domain != "general":
            raise HTTPException(403, f"You do not have access to the '{picked_domain}' domain.")
        agent_name, agent_id, agent_type, agent_tools = await _find_agent_for_domain(
            domain,
            tenant_id,
            company_uuid,
            caller=caller,
        )
        if agent_id and domain_denied:
            raise HTTPException(403, f"You do not have access to the '{picked_domain}' domain.")
        if agent_id:
            routed_agent = await _load_routed_agent(tenant_id, company_uuid, agent_id, caller=caller)
            if routed_agent is not None:
                agent_llm_provider = _pinned_llm_provider(
                    getattr(routed_agent, "llm_provider", None), getattr(routed_agent, "llm_config", None)
                )
                agent_visibility = agent_ownership_fields(routed_agent)["visibility"]
                agent_owner_user_id = getattr(routed_agent, "owner_user_id", None)
                agent_linked_connector_ids = list(getattr(routed_agent, "connector_ids", None) or [])
                agent_limits = execution_limits.declared(routed_agent)
    # Start without a fixed confidence — it gets set from the real
    # agent signal below. Initializing to a constant here was exactly
    # what kept user-visible confidence pinned at 60% on reopen TC_003
    # (Aishwarya 2026-04-22): downstream code used `min(confidence, 0.6)`
    # for tool-less answers, so any path that routed to a domain agent
    # still showed 60% even when the LLM had high-quality reasoning.
    tools_used = False
    confidence: float | None = None
    hitl_trigger: str | None = None

    # Resolve agent_type: prefer DB value, fall back to domain keyword (BUG #3)
    resolved_agent_type = agent_type or domain

    # Issue #440 / BUG-17 closure: TDS Compliance Agent gets a narrow
    # deterministic route. When the user message clearly contains the
    # parameters calculate_tds needs (amount + section + an action verb),
    # bypass the LLM, invoke the calculator directly (pure math, no
    # Zoho API), and surface a tool_calls trace + a fail-closed filing
    # blocker if Form 26Q was requested. Behavior independent of LLM
    # tuning — closes the "agent asks for fields already in the same
    # sentence" symptom that survived prompt-extraction fixes
    # (PR #443) because gpt-4o was treating the worked example as a
    # clarification template.
    #
    # Scope is intentionally narrow: only TDS Compliance Agent, only
    # when all required signals are present, never invokes the actual
    # filing API. If detection fails, returns None and the LLM path
    # below runs unchanged.
    try:
        from api.v1._tds_routing import try_tds_deterministic_route

        det = await try_tds_deterministic_route(
            agent_type=resolved_agent_type,
            query=body.query,
        )
    except (ImportError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        # Detection failure must never block the chat path. Fall through
        # to the LLM and let the user get an answer somehow.
        _log.warning("chat_tds_route_helper_raised", error=str(exc), exc_info=True)
        det = None
    # PRD F-1: the chat run's grant is the routed agent's; a caller Grantex
    # token for another agent must also allow every tool call.
    # Resolved once for the deterministic TDS route and the LangGraph run.
    run_grant = await resolve_run_grant(
        tenant_id=tenant_id,
        agent_id=agent_id or "",
        caller_token=getattr(request.state, "grant_token", None),
        caller_agent_id=str(getattr(request.state, "agent_id", "") or ""),
        runtime="chat",
    )
    if det is not None and not await direct_tool_call_permitted(
        run_grant,
        connector="zoho_books",
        tool="calculate_tds",
        tenant_id=tenant_id,
        agent_id=agent_id or "",
        agent_type=str(resolved_agent_type or ""),
        runtime="deterministic_tds",
    ):
        # The calculation already ran locally (pure math, no side effect), but
        # its answer is not returned; the LangGraph path below checks again.
        det = None
    # An operator override on the agent: a halt refuses the chat here (423),
    # before the deterministic route answers without the agent runner. The
    # agent throttle is counted here only for that route; the runner counts
    # the LangGraph run.
    override = await check_operator_override(
        tenant_id, agent_id=agent_id or None, throttle_unit="agent" if det is not None else None
    )
    if override.blocked:
        raise HTTPException(
            423,
            detail={
                "error": "operator_override",
                "message": override.reason,
                "override": override.override.to_dict() if override.override else None,
            },
        )
    if det is not None:
        hitl_trigger = det.get("hitl_trigger") or None
        det_confidence = float(det["confidence"])
        hitl_recorded = await _record_chat_hitl(
            tenant_id=tenant_id,
            agent_id=agent_id,
            agent_type=resolved_agent_type,
            agent_name=agent_name,
            domain=domain,
            query=body.query,
            hitl_trigger=hitl_trigger,
            confidence=det_confidence,
            hitl_context=det.get("hitl_context") or None,
            requested_by_user_id=caller.user_id,
        )
        if hitl_trigger and not hitl_recorded:
            _raise_chat_hitl_persist_failed(agent_id, hitl_trigger)
        return ChatQueryResponse(
            answer=det["answer"],
            agent=agent_name,
            confidence=det_confidence,
            domain=domain,
            hitl_trigger=hitl_trigger,
            tool_calls=det.get("tool_calls") or None,
        )

    # Build connector config (Ramesh/Uday 2026-04-28). Previously chat
    # only checked `request.state.connector_config` — but no middleware
    # ever sets that attribute, so it was always {}. Same defect class
    # as the original Ramesh BUG-012 sibling on /agents/{id}/run: tools
    # downstream hit empty auth, producing the "shadow accuracy stuck
    # at 40%" symptom for any agent invoked via chat. Resolve via the
    # canonical helper so chat picks up Zoho/Tally/QuickBooks creds the
    # same way the explicit /run route does.
    connector_config: dict[str, Any] = {}
    connector_names: list[str] | None = None
    try:
        from api.v1.agents import (
            _assert_connectors_ready_for_dispatch,
            _resolve_agent_connector_ids_for_type,
            _resolve_connector_configs,
        )

        connector_ids = agent_connector_ids or await _resolve_agent_connector_ids_for_type(
            tenant_id=tenant_id,
            agent_type=resolved_agent_type,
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
                    agent_visibility=agent_visibility,
                    agent_owner_user_id=agent_owner_user_id,
                    linked_connector_ids=agent_linked_connector_ids,
                )
            connector_config, resolved_names = await _resolve_connector_configs(
                tenant_id=tenant_id,
                connector_ids=connector_ids,
                agent_level_config=connector_config or None,
                company_id=company_uuid,
            )
            connector_names = resolved_names
            if not resolved_names:
                _log.warning(
                    "chat_connector_ids_unresolved_fail_closed",
                    domain=domain,
                    agent_id=agent_id,
                    connector_ids=connector_ids,
                )
    except (SQLAlchemyError, RuntimeError, TypeError, ValueError) as exc:
        _log.error(
            "chat_connector_resolve_failed",
            domain=domain,
            agent_id=agent_id,
            error=str(exc),
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "chat_connector_resolution_failed",
                "message": (
                    "Could not resolve the agent's connector configuration. "
                    "Retry instead of running the agent with missing tools."
                ),
                "agent_id": agent_id,
            },
        ) from exc

    # Resolve authorized_tools: the agent's own tools from the DB lookup
    # (BUG #2). No static type/domain fallback — an agent with no tools
    # runs with none (bug sheet #46, 2026-09-14).
    resolved_tools = list(agent_tools or [])

    # Conversational services (core/conversation/): a banking message is a
    # dialogue turn (slots, clarification, confirmation) and a confirmed action
    # runs the bound tool under the grant; any other message goes on to the agent.
    if conversation_runtime.enabled():
        handled = await conversation_runtime.chat_turn(
            tenant_id=tenant_id,
            company_id=str(company_uuid),
            user_id=_session_user_id(request),
            agent_id=agent_id or "",
            text=body.query,
            context=conversation_runtime.ExecutionContext(
                tenant_id=tenant_id,
                agent_id=agent_id or "",
                agent_type=str(resolved_agent_type or ""),
                domain=_DOMAIN_TO_DB_DOMAIN.get(domain, domain),
                authorized_tools=resolved_tools,
                connector_config=connector_config,
                connector_names=connector_names,
                company_id=str(company_uuid),
                run_grant=run_grant,
                bindings=await conversation_runtime.agent_bindings(tenant_id, agent_id or ""),
            )
            if agent_id
            else None,
        )
        if handled is not None:
            await _append_history(
                tenant_id, company_uuid, body, request, handled["answer"], agent_name, domain, handled["confidence"]
            )
            return ChatQueryResponse(
                answer=handled["answer"],
                agent=agent_name,
                confidence=handled["confidence"],
                domain=domain,
                tool_calls=handled.get("tool_calls"),
                conversation={**handled["outcome"], "session_key": handled.get("session_key")},
            )

    # Conversational services: the recent turns reach the agent as the run's
    # context, so a follow-up is answered against what was said (CONV-02).
    run_context: dict[str, Any] = {}
    context_note: str = ""
    history_entries: list[dict] = []
    if conversation_runtime.enabled():
        history_entries = await _load_session(
            _session_key(tenant_id, str(company_uuid), body.agent_id, _session_user_id(request))
        )
        run_context = conversation_context.context_block(history_entries)
        context_note = conversation_context.with_context_note("", history_entries).strip()
    # Try to execute via LangGraph if an agent was found in DB
    answer: str | None = None
    lg_tool_calls: list[dict[str, Any]] | None = None
    lg_citations: list[dict[str, Any]] | None = None
    lg_artifacts: list[dict[str, Any]] | None = None
    if agent_id:
        try:
            from core.chat.service import extract_artifacts_from_output, extract_citations_from_result
            from core.langgraph.runner import run_agent as langgraph_run

            chat_task_input: dict[str, Any]
            chat_task_input = {"action": "query", "inputs": {"query": body.query}, "context": run_context}
            if body.attachments:
                chat_task_input["attachments"] = list(body.attachments)
            if body.content_blocks:
                chat_task_input["content_blocks"] = list(body.content_blocks)

            grant_token = getattr(request.state, "grant_token", None)
            with spend_context.scope(application="chat"), insights_entrypoint("chat"):
                lg_result = await langgraph_run(
                    agent_id=agent_id,
                    agent_type=resolved_agent_type,
                    domain=_DOMAIN_TO_DB_DOMAIN.get(domain, domain),
                    tenant_id=tenant_id,
                    system_prompt=(
                        agent_system_prompt
                        or (
                            f"You are {agent_name}, a domain expert for {domain}. "
                            "Answer the user's question concisely and helpfully. "
                            "Extract amount, period, section, customer, ledger, "
                            "and filing details already present before asking "
                            "for clarification."
                        )
                    )
                    + (f"\n\n{context_note}" if context_note else ""),
                    authorized_tools=resolved_tools,
                    task_input=chat_task_input,
                    llm_model="",
                    llm_provider=agent_llm_provider,
                    confidence_floor=0.88,
                    grant_token=grant_token,
                    run_grant=run_grant,
                    connector_config=connector_config,
                    connector_names=connector_names,
                    company_id=str(company_uuid),
                    limits=agent_limits,
                )
            # Bug sheet #28 (2026-09-14): every chat turn with a known agent
            # is a task for the cost ledger, even when no tokens were
            # reported. A ledger failure is logged, never a chat failure.
            if not await _record_cost_ledger(
                _uuid.UUID(tenant_id),
                _uuid.UUID(agent_id),
                lg_result.get("performance") or {},
                count_zero_usage_task=True,
            ):
                _log.warning("chat_cost_ledger_write_failed", agent_id=agent_id)
            hitl_trigger = lg_result.get("hitl_trigger") or None
            raw_tcs = lg_result.get("tool_calls") or lg_result.get("tool_calls_log") or []
            if isinstance(raw_tcs, list) and raw_tcs:
                lg_tool_calls = [tc for tc in raw_tcs if isinstance(tc, dict)] or None
            lg_citations = extract_citations_from_result(lg_result) or None
            lg_artifacts = extract_artifacts_from_output(lg_result) or None
            if lg_result.get("status") in ("completed", "hitl_triggered") and lg_result.get("output"):
                output = lg_result["output"]
                answer = _format_agent_output(output)
                # Extract real confidence from LLM response (BUG #21).
                # Fall through to the adjustment block if the agent
                # didn't provide one — don't wedge in a constant here.
                raw_confidence = lg_result.get("confidence")
                if isinstance(raw_confidence, (int, float)):
                    confidence = float(raw_confidence)
                tools_used = bool(lg_result.get("tool_calls") or lg_result.get("tool_calls_log"))
            if hitl_trigger:
                confidence_for_hitl = (
                    float(confidence)
                    if isinstance(confidence, (int, float))
                    else float(lg_result.get("confidence") or 0.0)
                )
                hitl_recorded = await _record_chat_hitl(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    agent_type=resolved_agent_type,
                    agent_name=agent_name,
                    domain=domain,
                    query=body.query,
                    hitl_trigger=hitl_trigger,
                    confidence=confidence_for_hitl,
                    hitl_context={
                        "output": lg_result.get("output", {}),
                        "tool_calls": lg_result.get("tool_calls") or lg_result.get("tool_calls_log") or [],
                    },
                    requested_by_user_id=caller.user_id,
                )
                if not hitl_recorded:
                    _raise_chat_hitl_persist_failed(agent_id, hitl_trigger)
                if not answer:
                    answer = f"HITL triggered: {hitl_trigger}. The agent stopped and queued this for human review."
                    confidence = confidence_for_hitl
        except (KeyError, RuntimeError, TypeError, ValueError) as exc:
            _log.error(
                "chat_langgraph_failed",
                domain=domain,
                agent_id=agent_id,
                error=str(exc),
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "chat_agent_execution_failed",
                    "message": (
                        "The agent runtime failed before producing a durable answer. "
                        "Retry instead of treating a fallback response as successful execution."
                    ),
                    "agent_id": agent_id,
                },
            ) from exc

    # Confidence adjustment (TC_003 reopen fix, Aishwarya 2026-04-22):
    # the old block did ``min(confidence, 0.6)`` whenever tools weren't
    # called, which capped LLM-only reasoning at 60% forever. An LLM
    # answering "what is our cash runway" from training data + prompt
    # can still be 0.75+ confident; we shouldn't stamp it down to 0.6.
    # New rules:
    #   - tools_used → floor at 0.85 (had supporting evidence).
    #   - no tools + answer exists + LLM gave a confidence → trust it.
    #   - no tools + answer exists + no LLM confidence → floor at 0.75
    #     (the model produced something; we have no signal it's wrong).
    #   - no answer → leave at None, the no-answer block below sets 0.0.
    if answer and tools_used:
        confidence = max(confidence or 0.85, 0.85)
    elif answer and not tools_used and confidence is None:
        confidence = 0.75

    # Root-cause fix for TC_004 / the 2026-04-22 review: the old
    # fallback path fabricated a "[AgentName] I've analyzed your query
    # about X..." response with a forced 0.6/0.7 confidence whenever
    # the real agent couldn't produce an answer. That was dishonest —
    # users saw a plausible-looking reply and trusted it as if an agent
    # had actually reasoned about their query. Surface the no-answer
    # condition explicitly so the UI can show a "try again / connect
    # this data source" state instead of a phantom response. The
    # confidence drops to the minimum because the system genuinely
    # has no grounded answer.
    fallback_kind: str | None = None
    if conversation_runtime.enabled():
        # A graceful fallback (CONV-06): every run is classified with its
        # computed confidence before the answer is accepted, so an empty,
        # failed or low-confidence answer is held back. The streak of
        # fallbacks is carried across queries through the session history,
        # so the second in a row offers to connect a person.
        fallback_kind = conversation_fallbacks.hold_back(
            lg_result if agent_id else None, answer=answer, confidence=confidence, hitl=bool(hitl_trigger)
        )
        if fallback_kind is not None:
            consecutive = conversation_fallbacks.streak(history_entries) + 1
            answer = conversation_fallbacks.message(fallback_kind, consecutive=consecutive)
            confidence = 0.0
    if not answer:
        answer = (
            "No agent was able to answer that query. "
            "Check that the relevant connector is configured (for example, "
            "link Gmail for inbox questions or Tally for GST queries) and "
            "that an agent is deployed in the matching domain. "
            "Rephrasing the question or picking an agent explicitly from "
            "the header bar may also help."
        )
        confidence = 0.0

    await _append_history(
        tenant_id, company_uuid, body, request, answer, agent_name, domain, confidence, fallback=fallback_kind
    )

    persisted_thread_id: str | None = None
    persisted_message_id: str | None = None
    if (
        body.thread_id
        and settings.multimedia_chat_enabled
        and not getattr(request.state, "_chat_stream_persisted", False)
    ):
        from core.chat.service import ChatService, ChatThreadNotFoundError

        try:
            thread_uuid = _uuid.UUID(body.thread_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Chat thread not found") from exc
        chat_svc = ChatService()
        parsed_agent_uuid = _uuid.UUID(agent_id) if agent_id else None
        try:
            await chat_svc.append_message(
                tenant_id=_uuid.UUID(tenant_id),
                thread_id=thread_uuid,
                owner_user_id=caller.user_id,
                role="user",
                text=body.query,
                content_blocks=body.content_blocks,
                company_id=company_uuid,
                attachments=resolved_attachments,
                auto_retitle_if_default=True,
            )
            agent_msg = await chat_svc.append_message(
                tenant_id=_uuid.UUID(tenant_id),
                thread_id=thread_uuid,
                owner_user_id=caller.user_id,
                role="agent",
                text=answer,
                company_id=company_uuid,
                agent_id=parsed_agent_uuid,
                agent_name=agent_name,
                domain=domain,
                tool_calls=lg_tool_calls or [],
                citations=lg_citations or [],
                artifacts=lg_artifacts or [],
                hitl_trigger=hitl_trigger,
                confidence=confidence,
            )
            persisted_thread_id = str(thread_uuid)
            persisted_message_id = agent_msg.id
        except ChatThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Chat thread not found") from exc

    return ChatQueryResponse(
        answer=answer,
        agent=agent_name,
        confidence=confidence,
        domain=domain,
        hitl_trigger=hitl_trigger,
        tool_calls=lg_tool_calls,
        citations=lg_citations,
        artifacts=lg_artifacts,
        thread_id=persisted_thread_id,
        message_id=persisted_message_id,
    )


@router.get("/chat/history", response_model=list[ChatMessage])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.history.sensitive.read",
    rate_limit="chat-history-read",
    idempotency="read-only",
    audit_event="chat.history.read",
)
async def chat_history(
    request: Request,
    company_id: str = "",
    agent_id: str = "",
    tenant_id: str = Depends(get_current_tenant),
):
    """Return chat history for the current session (Redis-backed).

    Root-cause fix for the 2026-04-22 review chat history isolation gap:
    the session key was just ``tenant_id:company_id``, so switching
    between agents with the same company loaded the wrong history. The
    key now includes ``agent_id`` when provided, matching the ``POST
    /chat/query`` write path so reads and writes agree. Callers that
    omit ``agent_id`` see the legacy tenant+company bucket (no data
    loss for existing sessions).

    ``company_id`` is proven to belong to the caller's tenant (same check
    as ``POST /chat/query``) and the bucket is scoped to the authenticated
    user, so a client cannot read another member's or another company's
    history by supplying a foreign id.
    """
    from api.v1.agents import _require_company_for_tenant

    company_uuid = await _require_company_for_tenant(tenant_id, company_id)
    session_key = _session_key(tenant_id, str(company_uuid), agent_id, _session_user_id(request))
    entries = await _load_session(session_key)
    return [ChatMessage(**e) for e in entries]


# ---------------------------------------------------------------------------
# Wave 2: Durable Multi-Thread Multimedia Chat & SSE Streaming Endpoints
# ---------------------------------------------------------------------------


def _require_multimedia_chat() -> None:
    if not settings.multimedia_chat_enabled:
        raise HTTPException(status_code=404, detail="Multimedia chat threads are disabled")


@router.get("/chat/status")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.status.read",
    rate_limit="chat-history-read",
    idempotency="read-only",
    audit_event="chat.status.read",
)
async def chat_status(
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Report availability of multimedia chat threads, MediaVault, and SSE streaming."""
    del tenant_id
    return {
        "enabled": bool(settings.multimedia_chat_enabled),
        "streaming_enabled": bool(settings.streaming_runs_enabled),
        "media_vault_enabled": bool(settings.media_vault_enabled),
    }


@router.get("/chat/threads")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.threads.sensitive.read",
    rate_limit="chat-history-read",
    idempotency="read-only",
    audit_event="chat.threads.list",
)
async def list_chat_threads(
    request: Request,
    company_id: str = "",
    agent_id: str = "",
    search: str = "",
    include_archived: bool = False,
    limit: int = 50,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """List durable encrypted chat threads owned by the authenticated caller."""
    from api.v1.agents import _require_company_for_tenant
    from core.chat.service import ChatService

    _require_multimedia_chat()
    _session_user_id(request)
    caller = caller_from_request(request)
    company_uuid = await _require_company_for_tenant(tenant_id, company_id) if company_id else None
    agent_uuid: _uuid.UUID | None = None
    if agent_id:
        try:
            agent_uuid = _uuid.UUID(agent_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Agent not found") from exc

    threads = await ChatService().list_threads(
        tenant_id=_uuid.UUID(tenant_id),
        owner_user_id=caller.user_id,
        company_id=company_uuid,
        agent_id=agent_uuid,
        include_archived=include_archived,
        search=search or None,
        limit=limit,
    )
    return {"items": [t.to_dict() for t in threads], "total": len(threads)}


@router.post("/chat/threads", status_code=201)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.threads.sensitive.write",
    rate_limit="chat-query",
    idempotency="not-idempotent-creates-chat-thread",
    audit_event="chat.threads.create",
)
async def create_chat_thread(
    body: ChatThreadCreateRequest,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Create a new owner-isolated multimedia chat thread."""
    from api.v1.agents import _require_company_for_tenant
    from core.chat.service import ChatService

    _require_multimedia_chat()
    _session_user_id(request)
    caller = caller_from_request(request)
    company_uuid = await _require_company_for_tenant(tenant_id, body.company_id)
    tid = _uuid.UUID(tenant_id)
    agent_uuid: _uuid.UUID | None = None
    agent_name: str | None = None
    domain: str | None = None

    if body.agent_id:
        try:
            agent_uuid = _uuid.UUID(body.agent_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Agent not found") from exc
        async with get_tenant_session(tid, company_uuid) as session:
            agent = (
                await session.execute(
                    select(Agent).where(
                        Agent.id == agent_uuid,
                        Agent.tenant_id == tid,
                        Agent.company_id == company_uuid,
                    )
                )
            ).scalar_one_or_none()
            if agent is None:
                raise HTTPException(status_code=404, detail="Agent not found")
            require_agent_visible(agent, caller)
            agent_name = agent.employee_name or agent.name
            domain = agent.domain or "general"

    created = await ChatService().create_thread(
        tenant_id=tid,
        owner_user_id=caller.user_id,
        company_id=company_uuid,
        agent_id=agent_uuid,
        agent_name=agent_name,
        domain=domain,
        title=body.title,
    )
    return created.to_dict()


@router.get("/chat/threads/{thread_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.threads.sensitive.read",
    rate_limit="chat-history-read",
    idempotency="read-only",
    audit_event="chat.threads.read",
)
async def get_chat_thread(
    thread_id: _uuid.UUID,
    request: Request,
    limit: int = 200,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Return decrypted metadata and ordered messages for an owned chat thread."""
    from core.chat.service import ChatService, ChatThreadNotFoundError

    _require_multimedia_chat()
    _session_user_id(request)
    caller = caller_from_request(request)
    try:
        detail = await ChatService().get_thread_detail(
            tenant_id=_uuid.UUID(tenant_id),
            thread_id=thread_id,
            owner_user_id=caller.user_id,
            message_limit=limit,
        )
    except ChatThreadNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Chat thread not found") from exc
    return detail.to_dict()


@router.patch("/chat/threads/{thread_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.threads.sensitive.write",
    rate_limit="chat-query",
    idempotency="idempotent-thread-metadata-update",
    audit_event="chat.threads.update",
)
async def update_chat_thread(
    thread_id: _uuid.UUID,
    body: ChatThreadUpdateRequest,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Rename, pin/unpin, or archive/unarchive an owned chat thread."""
    from core.chat.service import ChatService, ChatThreadNotFoundError

    _require_multimedia_chat()
    _session_user_id(request)
    caller = caller_from_request(request)
    try:
        updated = await ChatService().update_thread(
            tenant_id=_uuid.UUID(tenant_id),
            thread_id=thread_id,
            owner_user_id=caller.user_id,
            title=body.title,
            pinned=body.pinned,
            archived=body.archived,
        )
    except ChatThreadNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Chat thread not found") from exc
    return updated.to_dict()


@router.delete("/chat/threads/{thread_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.threads.sensitive.write",
    rate_limit="chat-query",
    idempotency="idempotent-soft-delete-by-thread-id",
    audit_event="chat.threads.delete",
)
async def delete_chat_thread(
    thread_id: _uuid.UUID,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Soft-delete an owned chat thread while retaining ciphertext for audit retention."""
    from core.chat.service import ChatService, ChatThreadNotFoundError

    _require_multimedia_chat()
    _session_user_id(request)
    caller = caller_from_request(request)
    try:
        await ChatService().delete_thread(
            tenant_id=_uuid.UUID(tenant_id),
            thread_id=thread_id,
            owner_user_id=caller.user_id,
        )
    except ChatThreadNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Chat thread not found") from exc
    return {"id": str(thread_id), "status": "deleted"}


@router.post("/chat/threads/{thread_id}/messages:stream")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.agent_execution.external_tool_sensitive.write",
    rate_limit="chat-query",
    idempotency="not_idempotent-streams-and-persists-chat-turn",
    audit_event="chat.threads.stream",
)
async def stream_chat_thread_message(
    thread_id: _uuid.UUID,
    body: ChatThreadStreamRequest,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
):
    """Persist a user multimedia turn, stream AG-UI SSE events, and persist the agent reply."""
    from fastapi.responses import StreamingResponse

    from api.v1.agents import _require_company_for_tenant
    from core.chat.service import (
        ChatAttachmentNotFoundError,
        ChatService,
        ChatThreadNotFoundError,
    )
    from core.langgraph.streaming import RunStreamSink, bind_stream_sink
    from core.llm.blocks import extract_attachment_asset_ids

    _require_multimedia_chat()
    if not settings.streaming_runs_enabled:
        raise HTTPException(status_code=404, detail="Streaming runs are disabled")
    _session_user_id(request)

    tid = _uuid.UUID(tenant_id)
    caller = caller_from_request(request)
    chat_svc = ChatService()

    try:
        detail = await chat_svc.get_thread_detail(
            tenant_id=tid,
            thread_id=thread_id,
            owner_user_id=caller.user_id,
            message_limit=1,
        )
    except ChatThreadNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Chat thread not found") from exc

    effective_company_id = body.company_id or (detail.thread.company_id or "")
    company_uuid = await _require_company_for_tenant(tenant_id, effective_company_id)
    effective_agent_id = body.agent_id or (detail.thread.agent_id or "")

    referenced_asset_ids = extract_attachment_asset_ids(
        {
            "attachments": body.attachments or [],
            "content_blocks": body.content_blocks or [],
        }
    )
    if not body.query.strip() and not referenced_asset_ids and not body.content_blocks:
        raise HTTPException(status_code=422, detail="Message must include text or at least one attachment")

    resolved_attachments: list[dict[str, Any]] = []
    if referenced_asset_ids:
        try:
            resolved_attachments = await chat_svc.resolve_attachments(
                tenant_id=tid,
                asset_ids=referenced_asset_ids,
            )
        except ChatAttachmentNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    parent_uuid: _uuid.UUID | None = None
    if body.parent_message_id:
        try:
            parent_uuid = _uuid.UUID(body.parent_message_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid parent_message_id") from exc

    user_msg = await chat_svc.append_message(
        tenant_id=tid,
        thread_id=thread_id,
        owner_user_id=caller.user_id,
        role="user",
        text=body.query,
        content_blocks=body.content_blocks,
        company_id=company_uuid,
        attachments=resolved_attachments,
        parent_message_id=parent_uuid,
        auto_retitle_if_default=True,
    )

    stream_run_id = f"crun_{_uuid.uuid4().hex[:16]}"
    sink = RunStreamSink(
        tenant_id=tenant_id,
        stream_run_id=stream_run_id,
        agent_id=effective_agent_id or "chat-router",
    )
    sse_headers = {
        "Cache-Control": "no-cache, no-transform",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }

    async def _drive_turn() -> None:
        try:
            request.state._chat_stream_persisted = True
            with bind_stream_sink(sink):
                await sink.emit(
                    "run.started",
                    {
                        "stream_run_id": stream_run_id,
                        "thread_id": str(thread_id),
                        "user_message_id": user_msg.id,
                        "agent_id": effective_agent_id or None,
                    },
                )
                query_res = await chat_query(
                    body=ChatQueryRequest(
                        query=body.query or "Analyze the attached files.",
                        company_id=str(company_uuid),
                        agent_id=effective_agent_id,
                        thread_id=str(thread_id),
                        attachments=body.attachments,
                        content_blocks=body.content_blocks,
                    ),
                    request=request,
                    tenant_id=tenant_id,
                    user_domains=user_domains,
                )
                await sink.flush_deltas()

                # If the agent took a non-streaming path (deterministic calculator, conversational
                # service, or cached/no-answer fallback), emit a final text.delta so SSE consumers
                # always receive the rendered text smoothly.
                if sink.seq <= 1 and query_res.answer:
                    await sink.emit("text.delta", {"delta": query_res.answer})

                for cit in query_res.citations or []:
                    await sink.emit("citation.added", cit)
                for art in query_res.artifacts or []:
                    await sink.emit("artifact.created", art)
                if query_res.hitl_trigger:
                    await sink.emit(
                        "hitl.interrupt",
                        {
                            "hitl_trigger": query_res.hitl_trigger,
                            "hitl_item_id": query_res.hitl_item_id,
                            "confidence": query_res.confidence,
                        },
                    )

                parsed_aid: _uuid.UUID | None = None
                if effective_agent_id:
                    try:
                        parsed_aid = _uuid.UUID(effective_agent_id)
                    except ValueError:
                        parsed_aid = None

                agent_msg = await chat_svc.append_message(
                    tenant_id=tid,
                    thread_id=thread_id,
                    owner_user_id=caller.user_id,
                    role="agent",
                    text=query_res.answer,
                    company_id=company_uuid,
                    agent_id=parsed_aid,
                    agent_name=query_res.agent,
                    domain=query_res.domain,
                    tool_calls=query_res.tool_calls or [],
                    citations=query_res.citations or [],
                    artifacts=query_res.artifacts or [],
                    hitl_trigger=query_res.hitl_trigger,
                    confidence=query_res.confidence,
                    run_id=stream_run_id,
                    parent_message_id=_uuid.UUID(user_msg.id),
                )
                await sink.emit(
                    "run.completed",
                    {
                        "thread_id": str(thread_id),
                        "user_message": user_msg.to_dict(),
                        "agent_message": agent_msg.to_dict(),
                        "answer": query_res.answer,
                        "agent": query_res.agent,
                        "domain": query_res.domain,
                        "confidence": query_res.confidence,
                        "hitl_trigger": query_res.hitl_trigger,
                        "tool_calls": query_res.tool_calls or [],
                        "citations": query_res.citations or [],
                        "artifacts": query_res.artifacts or [],
                    },
                )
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
                    "detail": f"Chat streaming execution failed ({type(exc).__name__})",
                },
            )
        finally:
            await sink.close()

    async def _sse_generator():
        driver = asyncio.create_task(_drive_turn())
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
