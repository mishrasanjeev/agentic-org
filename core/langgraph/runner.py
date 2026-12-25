"""Agent runner — compile and execute LangGraph agent graphs.

This is the public API that the FastAPI endpoint calls to run an agent.
It handles:
  - Building the graph from agent config
  - Setting up PostgreSQL checkpointing
  - Registering the agent on Grantex if needed
  - Executing with proper state initialization
  - Returning results compatible with the existing TaskResult schema
"""

from __future__ import annotations

import asyncio
import inspect
import os
import time
import uuid
from typing import Any

import structlog
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.errors import GraphInterrupt, GraphRecursionError

from auth.grant_enforcement import EnforcementMode
from auth.run_grants import RunGrant, resolve_run_grant
from core.explainer import generate_explanation
from core.feedback.analyzer import format_amendments_for_prompt
from core.governance.guardrails.engine import blocked_run_result as guardrail_blocked_result
from core.governance.guardrails.schema import GuardrailBlocked
from core.governance.model_gateway import (
    ModelGatewayRefused,
    bind_route,
    refused_run_result,
    reset_route,
    route_for_agent,
)
from core.insights.context import get_entrypoint
from core.insights.run_facts import RunRecorder
from core.langgraph import debugger
from core.langgraph import limits as execution_limits
from core.langgraph.agent_graph import build_agent_graph
from core.langgraph.checkpointer import (
    BACKEND_POSTGRES,
    CheckpointIntegrityError,
    configured_backend,
    get_checkpointer,
)
from core.langgraph.llm_factory import prefetch_llm_credential, reset_prefetched_llm_credential
from core.langgraph.state import AgentState
from core.langgraph.thread_ids import (
    CheckpointThreadError,
    canonical_tenant_id,
    scoped_thread_id,
    thread_belongs_to_tenant,
)
from core.memory import long_term as long_term_memory
from core.pii import pseudonymiser as pseudonymisation
from core.pii.redactor import PIIRedactor
from observability import timeline, tracing
from observability.trace_redaction import install_trace_redaction

logger = structlog.get_logger()

# Graph state carries the run's grant token; keep it out of LangSmith traces.
install_trace_redaction()

# Resource limits — prevent runaway agents from exhausting budget or the
# checkpoint store. Tuned to cover the 99th percentile of legitimate runs;
# see docs/PERFORMANCE.md for baselines.
MAX_AGENT_DURATION_SEC = int(os.getenv("AGENTICORG_MAX_AGENT_DURATION_SEC", "1800"))  # 30 min
MAX_AGENT_STEPS = int(os.getenv("AGENTICORG_MAX_AGENT_STEPS", "200"))


def _limit_stop_errors() -> tuple[type[BaseException], ...]:
    """The exceptions the runner reports as a limit stop: the step ceiling, only while execution limits are on.

    Off, the tuple is empty, so the platform ceiling fails through the generic handler as it always has.
    """
    return (GraphRecursionError,) if execution_limits.enabled() else ()


# Blended per-token estimate (Gemini 2.5 Flash list price, $0.15/1M input +
# $0.60/1M output averaged). Not per-provider pricing — an estimate only.
_BLENDED_COST_PER_1K_TOKENS_USD = 0.000375


def _message_token_total(msg: Any) -> int:
    """Token total for one AI message from LangChain or Gemini metadata."""
    # LangChain standard: usage_metadata (works for OpenAI, Anthropic)
    usage = getattr(msg, "usage_metadata", None)
    if usage:
        # usage_metadata can be a dict or object depending on provider
        if isinstance(usage, dict):
            return usage.get("total_tokens", 0) or (
                (usage.get("input_tokens", 0) or 0) + (usage.get("output_tokens", 0) or 0)
            )
        return getattr(usage, "total_tokens", 0) or (
            (getattr(usage, "input_tokens", 0) or 0) + (getattr(usage, "output_tokens", 0) or 0)
        )
    # Gemini/Google GenAI: response_metadata carries token counts
    resp_meta = getattr(msg, "response_metadata", None) or {}
    if not isinstance(resp_meta, dict):
        return 0
    usage_meta = resp_meta.get("usage_metadata") or resp_meta.get("token_usage") or {}
    if not isinstance(usage_meta, dict):
        return 0
    return (
        usage_meta.get("total_token_count", 0)
        or usage_meta.get("total_tokens", 0)
        or (
            (usage_meta.get("prompt_token_count", 0) or usage_meta.get("input_tokens", 0) or 0)
            + (usage_meta.get("candidates_token_count", 0) or usage_meta.get("output_tokens", 0) or 0)
        )
    )


def _message_cost(msg: Any, model: str) -> float:
    from core.ai_providers.defaults import DEFAULT_REASONING_MODEL
    from core.config import settings

    total = int(_message_token_total(msg) or 0)
    if getattr(settings, "live_cost_circuit_breaker_enabled", False):
        from core.langgraph.cost_breaker import compute_exact_model_cost_usd

        usage = getattr(msg, "usage_metadata", None) or {}
        if not isinstance(usage, dict):
            usage = {}
        in_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        rem = max(0, total - in_tok - out_tok)
        return compute_exact_model_cost_usd(model, input_tokens=in_tok, output_tokens=out_tok + rem)
    if model != DEFAULT_REASONING_MODEL:
        return total * _BLENDED_COST_PER_1K_TOKENS_USD / 1000
    from core.llm.router import GEMINI_PRICE_PER_1M

    rates = GEMINI_PRICE_PER_1M[DEFAULT_REASONING_MODEL]
    input_rate, output_rate = rates["input"], rates["output"]
    usage = getattr(msg, "usage_metadata", None) or {}
    if not isinstance(usage, dict):
        usage = {}
    inputs = int(usage.get("input_tokens") or 0)
    outputs = int(usage.get("output_tokens") or 0)
    # Unknown token direction is billed conservatively at the output rate;
    # reasoning tokens are included in output usage, not charged twice.
    unknown = max(0, total - inputs - outputs)
    return (inputs * input_rate + (outputs + unknown) * output_rate) / 1_000_000


def _sum_usage(messages: Any, model: str = "") -> tuple[int, float]:
    """Return ``(llm_tokens_used, llm_cost_usd)`` summed over AI messages.

    Bug sheet #36 (2026-09-14): shared by the completed, HITL-interrupted
    and resumed paths so an interrupted run reports the tokens its
    ``reason`` node already spent instead of a hardcoded 0.
    """
    tokens_used = 0
    cost = 0.0
    for msg in messages or []:
        if isinstance(msg, AIMessage):
            tokens_used += int(_message_token_total(msg) or 0)
            cost += _message_cost(msg, model)
    return tokens_used, round(cost, 6)


def _usage_since(before_tokens: int, messages: Any, model: str = "") -> tuple[int, float]:
    """Return ``(llm_tokens_used, llm_cost_usd)`` spent since a checkpoint that had used ``before_tokens``.

    A debug step resumes a thread whose messages carry every earlier model
    call; only the tokens the step itself spent are its usage.
    """
    total, _cost = _sum_usage(messages, model)
    tokens_used = max(0, total - max(0, int(before_tokens or 0)))
    remaining = max(0, int(before_tokens or 0))
    cost = 0.0
    for msg in messages or []:
        if isinstance(msg, AIMessage):
            count = int(_message_token_total(msg) or 0)
            skipped = min(remaining, count)
            remaining -= skipped
            if count:
                cost += _message_cost(msg, model) * (count - skipped) / count
    return tokens_used, round(cost, 6)


def _run_thread_id(tenant_id: str, thread_id: str | None, agent_id: str) -> str:
    """Checkpoint thread for a run, always under the run's tenant prefix.

    Only the memory backend keeps the legacy unscoped id, and only for callers
    without a tenant; the Postgres backend refuses them (core/langgraph/thread_ids.py).
    """
    if canonical_tenant_id(tenant_id) is not None:
        return scoped_thread_id(tenant_id, thread_id)
    if configured_backend() == BACKEND_POSTGRES:
        raise CheckpointThreadError("checkpoint_thread_tenant_invalid")
    return thread_id or f"{agent_id}:{uuid.uuid4().hex[:8]}"


def _pseudonymisation_failed(exc: pseudonymisation.PseudonymisationError) -> dict[str, Any]:
    """Run result when pre-model pseudonymisation is on but cannot be applied: no model call is made."""
    logger.warning("pseudonymisation_refused_run", reason=exc.reason)
    return {
        "status": "failed",
        "output": {},
        "confidence": 0.0,
        "reasoning_trace": [f"Pseudonymisation unavailable: {exc.reason}"],
        "tool_calls_log": [],
        "tool_calls": [],  # BUG-11 dual-emit
        "hitl_trigger": "",
        "error": f"pseudonymisation_unavailable: {exc.reason}",
        "explanation": {},
        "performance": {"total_latency_ms": 0, "llm_tokens_used": 0, "llm_cost_usd": 0},
    }


async def _checkpoint_pseudonym_state(checkpointer: Any, config: dict[str, Any]) -> tuple[str | None, list[Any]]:
    """The pseudonym case recorded in a thread's checkpoint (if the run was pseudonymised) and its messages."""
    saved = await checkpointer.aget_tuple(config)
    if saved is None:
        return None, []
    values = saved.checkpoint.get("channel_values") or {}
    case_id = values.get("pseudonym_case_id")
    messages = values.get("messages") or []
    return (case_id if isinstance(case_id, str) and case_id else None), list(messages)


def _hitl_trigger_from_interrupts(interrupts: Any) -> str:
    """Extract ``hitl_trigger`` from LangGraph interrupt payloads.

    Accepts the ``__interrupt__`` list (``Interrupt`` objects), raw dict
    payloads, and ``GraphInterrupt.args`` (which nests the sequence).
    """
    pending = list(interrupts or [])
    while pending:
        item = pending.pop(0)
        if isinstance(item, list | tuple):
            pending.extend(item)
            continue
        payload = getattr(item, "value", item)
        if isinstance(payload, dict):
            trigger = payload.get("hitl_trigger") or payload.get("trigger", "")
            if trigger:
                return str(trigger)
    return ""


REFERENCE_RESOLUTION_GUIDANCE = """

<tool_reference_resolution>
Users often provide business-visible references, not internal API IDs.
Never assume a user-provided value is an internal ID just because a tool
argument is named id, bill_id, invoice_id, customer_id, deal_id, ticket_id,
or similar. First classify whether the value looks like a provider internal
ID or a reference number/name visible to the user.

If a get_*_by_id tool needs an internal ID and the user supplied a reference
number/name such as BILL-2025-789, INV-445, invoice no, bill no, ticket key,
customer name, or Hinglish phrasing like "BILL-2025-789 ka details dikhao",
use the matching search_* or list_* tool first. Extract the real internal ID
from that result, then call the get_*_by_id tool with that internal ID.

Preserve user context exactly when mapping fields: bill numbers stay bill
references, invoice numbers stay invoice references, and names/search text
stay search text. If search returns zero or multiple exact candidates, return
that ambiguity instead of guessing.
</tool_reference_resolution>
""".strip()


def _redacted_memory_block(block: str, pii_mode: str, redactor: PIIRedactor, token_map: dict[str, str]) -> str:
    """Recalled long-term memory as model input: redacted like the task under ``before_llm``/``before_log``.

    The tokens join the run's map, so tool arguments that carry them are restored as for the task's own.
    """
    if not block or pii_mode not in ("before_llm", "before_log"):
        return block
    redacted, tokens = redactor.redact(block)
    token_map.update(tokens)
    return redacted


def _with_reference_resolution_guidance(system_prompt: str) -> str:
    prompt = system_prompt or ""
    if "<tool_reference_resolution>" in prompt:
        return prompt
    return f"{prompt.rstrip()}\n\n{REFERENCE_RESOLUTION_GUIDANCE}".strip()


def _output_schema_errors(values: Any, pseudonymiser: Any) -> list[str]:
    """What was wrong with an answer escalated for failing its output schema, for the reviewer."""
    errors = [str(error) for error in ((values or {}).get("output_errors") or [])]
    if pseudonymiser is not None:
        # A schema message can quote a short value from the answer.
        errors = [pseudonymiser.restore_text(error) for error in errors]
    return errors


async def _aget_graph_state(compiled: Any, config: dict[str, Any]) -> Any:
    """Read checkpoint state asynchronously without breaking sync-only test stubs.

    Real LangGraph compiled graphs expose coroutine ``aget_state`` (required for
    ``AsyncPostgresSaver``, whose sync ``get_state`` raises ``InvalidStateError``
    on a running event loop). Legacy unit tests sometimes stub only sync
    ``get_state`` on a ``MagicMock`` or simple object.
    """
    aget = getattr(compiled, "aget_state", None)
    if callable(aget) and inspect.iscoroutinefunction(aget):
        return await aget(config)
    if callable(aget) and not hasattr(compiled, "_mock_return_value"):
        res = aget(config)
        if inspect.isawaitable(res):
            return await res
    return await asyncio.to_thread(compiled.get_state, config)


async def run_agent(
    agent_id: str,
    agent_type: str,
    domain: str,
    tenant_id: str,
    system_prompt: str,
    authorized_tools: list[str],
    task_input: dict[str, Any],
    llm_model: str = "",
    confidence_floor: float = 0.88,
    hitl_condition: str = "",
    grant_token: str = "",
    connector_config: dict[str, Any] | None = None,
    connector_names: list[str] | None = None,
    thread_id: str | None = None,
    company_id: str | None = None,
    llm_provider: str | None = None,
    run_grant: RunGrant | None = None,
    output_schema: str | None = None,
    output_schema_json: dict[str, Any] | None = None,
    limits: dict[str, Any] | None = None,
    breakpoints: list[str] | None = None,
    thinking_level: str | None = None,
) -> dict[str, Any]:
    """Run a LangGraph agent and return the result.

    This is the main entry point called by the API endpoint.
    It replaces the old BaseAgent.execute() method.

    Args:
        agent_id: Platform agent UUID.
        agent_type: Agent type key (e.g., "ap_processor").
        domain: Business domain.
        tenant_id: Tenant UUID for multi-tenant isolation.
        system_prompt: The agent's full system prompt.
        authorized_tools: List of tool names the agent can call.
        task_input: The task payload (action, inputs, context).
        llm_model: LLM model override.
        confidence_floor: Minimum confidence before HITL.
        hitl_condition: Additional HITL condition expression.
        grant_token: Grantex grant JWT for authorization.
        run_grant: The run's resolved grant and ``grants.enforce_closed``
            mode, when the caller already resolved it. Otherwise it is
            resolved here from ``tenant_id``/``agent_id`` with
            ``grant_token`` as the supplied token (``auth/run_grants.py``).
        connector_config: Config for connectors (auth, secrets).
        thread_id: Checkpoint thread. The API passes a server-generated,
            tenant-prefixed id (``thread_ids.new_thread_id``); any other id is
            namespaced under ``tenant_id``, and one scoped to another tenant
            is refused.
        llm_provider: Explicit catalog provider id (``agent.llm_provider``,
            else ``llm_config["provider"]``). ``None`` keeps the legacy
            model-name inference.

    Returns:
        Dict with: status, output, confidence, reasoning_trace,
        tool_calls_log, hitl_trigger, error.
    """
    # Insights: the run's fact, recorded once when it ends (core/insights/run_facts.py). It never fails the run.
    fact = RunRecorder(
        tenant_id=tenant_id,
        agent_id=agent_id,
        entrypoint=get_entrypoint(),
        agent_type=agent_type,
        domain=domain,
        company_id=company_id,
        confidence_floor=confidence_floor,
        provider=llm_provider,
        model=llm_model,
        task_input=task_input,
        use_case="agent_run",
    )

    try:
        # --- Step 0: Billing entitlement gate (core.billing.metering, never raises) ---
        from core.billing.metering import gate_agent_run, meter_agent_run

        limit_block = await gate_agent_run(tenant_id)
        if limit_block is not None:
            return await fact.finish(limit_block)

        # --- Step 0b: operator override (halt or throttle on this agent or every agent) ---
        from core.governance.operator_override import blocked_run_result
        from core.governance.operator_override import check as check_operator_override

        override = await check_operator_override(tenant_id, agent_id=agent_id, throttle_unit="agent")
        if override.blocked:
            logger.warning("agent_run_refused_operator_override", agent_id=agent_id, reason=override.reason)
            return await fact.finish(blocked_run_result(override))

        run_thread_id = _run_thread_id(tenant_id, thread_id, agent_id)

        # PRD F-1: resolve the grant the run's tool calls are checked against.
        # In ``off`` this passes ``grant_token`` through untouched.
        if run_grant is None:
            run_grant = await resolve_run_grant(
                tenant_id=tenant_id,
                agent_id=agent_id,
                supplied_token=grant_token,
                runtime="langgraph",
            )

        # --- Step 1: Load prompt amendments (self-improving agents) ---
        prompt_amendments: list[str] = []
        try:
            import uuid as _uuid_mod

            from core.database import get_tenant_session as _get_session

            if tenant_id:
                _tid = _uuid_mod.UUID(tenant_id) if isinstance(tenant_id, str) else tenant_id
                async with _get_session(_tid) as _sess:
                    from sqlalchemy import text as _sql_text

                    _row = await _sess.execute(
                        _sql_text("SELECT prompt_amendments FROM agents WHERE id = :aid AND tenant_id = :tid"),
                        {"aid": agent_id, "tid": str(_tid)},
                    )
                    _result = _row.fetchone()
                    if _result and _result[0]:
                        import json as _json_mod

                        raw = _result[0]
                        if isinstance(raw, str):
                            raw = _json_mod.loads(raw)
                        if isinstance(raw, list):
                            prompt_amendments = [str(a) for a in raw]
        # enterprise-gate: broad-except-ok reason=prompt-amendments-read-model-is-optional
        except Exception:
            logger.debug("prompt_amendments_load_skipped", agent_id=agent_id)

        # Prepend learned rules to system prompt
        amended_prompt = system_prompt
        if prompt_amendments:
            amendments_block = format_amendments_for_prompt(prompt_amendments)
            amended_prompt = amendments_block + system_prompt
            logger.info("prompt_amendments_applied", agent_id=agent_id, count=len(prompt_amendments))
        amended_prompt = _with_reference_resolution_guidance(amended_prompt)
        # Long-term memory: what is remembered about the subject the run names, as context. It joins
        # the prompt only after the PII step below, which treats it as model input like the task.
        memory_subject = long_term_memory.subject_of(task_input) if long_term_memory.enabled() else ""
        memory_block = ""
        if memory_subject:
            try:
                from core.database import get_tenant_session as _memory_session

                async with _memory_session(uuid.UUID(str(tenant_id))) as memory_db:
                    remembered = await long_term_memory.recall(
                        memory_db, uuid.UUID(str(tenant_id)), subject=memory_subject, agent_id=agent_id
                    )
                    memory_block = long_term_memory.prompt_block(remembered)
            except long_term_memory.SIDECAR_ERRORS as exc:
                memory_block = ""
                logger.warning("memory_recall_failed", error=type(exc).__name__)

        # P1.2: PII redaction MUST happen before any LLM input. Raise loud error
        # if a strict runtime (production, staging, etc.) has redaction disabled —
        # never silently send PII to LLMs.
        from core.config import is_strict_runtime_env

        pii_redactor = PIIRedactor()
        pii_mode = pii_redactor.mode
        env = os.getenv("AGENTICORG_ENV", "production").lower()
        if pii_mode == "disabled" and is_strict_runtime_env(env):
            raise RuntimeError(
                "PII redaction is disabled in strict runtime. Set "
                "AGENTICORG_PII_REDACTION_MODE=before_llm. Refusing to send "
                "user data to LLM without sanitization."
            )

        # F-5: with ``pseudonymisation.pre_model`` on for the tenant, a persistent
        # pseudonym map replaces the per-run redaction below. It covers the system
        # prompt, and every later model turn is pseudonymised again inside the
        # graph. The map is keyed by the server-generated thread id, never by
        # anything in the request: whoever names a case can read its values back.
        pseudonymiser: pseudonymisation.PseudonymSession | None = None
        try:
            if await pseudonymisation.pseudonymisation_enabled(tenant_id):
                pseudonymiser = await pseudonymisation.open_session(tenant_id, pseudonymisation.case_key(run_thread_id))
        except pseudonymisation.PseudonymisationError as exc:
            return await fact.finish(_pseudonymisation_failed(exc))

        # Build user message FROM ALREADY-REDACTED task_input
        # Apply redaction at the source (each task_input field) so no concatenation
        # ever sees raw PII.
        pii_token_map: dict[str, str] = {}
        trusted_shadow_fixture_prompt = (
            isinstance(task_input, dict)
            and task_input.get("action") == "shadow_sample"
            and isinstance(task_input.get("inputs"), dict)
            and task_input["inputs"].get("shadow_fixture_origin") is True
            and isinstance(task_input["inputs"].get("shadow_prompt"), str)
        )
        if pseudonymiser is not None:
            try:
                masked_input = await pseudonymiser.pseudonymise_value(task_input)
                user_message, amended_prompt = await pseudonymiser.pseudonymise_texts(
                    [
                        _build_user_message(masked_input),
                        pseudonymisation.with_model_guidance(memory_block + amended_prompt),
                    ]
                )
            except pseudonymisation.PseudonymisationError as exc:
                return await fact.finish(_pseudonymisation_failed(exc))
        elif pii_mode in ("before_llm", "before_log") and not trusted_shadow_fixture_prompt:
            # Recursively redact all string values in task_input
            from copy import deepcopy

            redacted_input = deepcopy(task_input) if isinstance(task_input, dict) else task_input
            if isinstance(redacted_input, dict):
                for k, v in list(redacted_input.items()):
                    if isinstance(v, str):
                        new_v, tokens = pii_redactor.redact(v)
                        redacted_input[k] = new_v
                        pii_token_map.update(tokens)
            user_message = _build_user_message(redacted_input)
            # Defense in depth: redact the assembled message too
            user_message, extra_tokens = pii_redactor.redact(user_message)
            pii_token_map.update(extra_tokens)
            if pii_token_map:
                logger.info("pii_redacted_before_llm", entities=len(pii_token_map), agent_id=agent_id)
        else:
            if trusted_shadow_fixture_prompt and pii_mode in ("before_llm", "before_log"):
                logger.info("pii_redaction_skipped_for_shadow_fixture", agent_id=agent_id)
            user_message = _build_user_message(task_input)
        if memory_block and pseudonymiser is None:
            # Recalled memory is never a trusted fixture: redacted under the mode whatever the task.
            amended_prompt = (
                _redacted_memory_block(memory_block, pii_mode, pii_redactor, pii_token_map) + amended_prompt
            )

        # The model gateway applies the tenant's routing policy to the agent's
        # model before the credential is resolved; a refusal ends the run here.
        try:
            route = await route_for_agent(
                tenant_id,
                use_case="agent_run",
                agent_id=agent_id,
                business_unit=domain,
                requested_provider=llm_provider,
                requested_model=llm_model,
            )
        except ModelGatewayRefused as exc:
            logger.warning("agent_run_refused_model_gateway", agent_id=agent_id, reason=exc.reason)
            return await fact.finish(refused_run_result(exc))
        llm_provider, llm_model = route.provider if route.applied else llm_provider, route.model
        fact.routed(route, provider=llm_provider, model=llm_model, thread_id=run_thread_id)

        from core.config import settings

        human_content: str | list[dict[str, Any]] = user_message
        if getattr(settings, "multimodal_inputs_enabled", False) and isinstance(task_input, dict):
            from core.llm.blocks import build_multimodal_human_content, extract_attachment_asset_ids
            from core.media.vault import MediaAssetNotFoundError, MediaQuarantinedError

            attachment_ids = extract_attachment_asset_ids(task_input)
            if attachment_ids:
                try:
                    human_content = await build_multimodal_human_content(
                        base_text=user_message,
                        asset_ids=attachment_ids,
                        tenant_id=tenant_id,
                        company_id=company_id,
                        model=llm_model,
                        provider=llm_provider,
                        pii_mode=pii_mode,
                        redactor=pii_redactor,
                        token_map=pii_token_map,
                        pseudonymiser=pseudonymiser,
                    )
                except (MediaAssetNotFoundError, MediaQuarantinedError) as exc:
                    raise ValueError(f"Media attachment rejected or not found in tenant scope: {exc}") from exc

        from core.langgraph.streaming import current_stream_sink

        active_sink = current_stream_sink()
        if active_sink is not None:
            active_sink.thread_id = run_thread_id
            if pseudonymiser is not None:
                active_sink.configure_restorer(pseudonymiser.restore_text)
            elif pii_mode in ("before_llm", "before_log"):
                active_sink.configure_restorer(
                    lambda fragment: pii_redactor.deanonymize(fragment, pii_token_map) if pii_token_map else fragment
                )

        # Build the graph. The tool wrappers share ``pii_token_map`` so the
        # model's tokenized tool arguments are restored before the connector
        # call and connector results are re-masked before returning to the LLM.
        credential_token = await prefetch_llm_credential(llm_model, llm_provider, tenant_id)
        try:
            graph = build_agent_graph(
                system_prompt=amended_prompt,
                authorized_tools=authorized_tools,
                llm_model=llm_model,
                confidence_floor=confidence_floor,
                hitl_condition=hitl_condition,
                connector_config=connector_config,
                connector_names=connector_names,
                tenant_id=tenant_id,
                company_id=company_id,
                domain=domain,
                pii_token_map=pii_token_map if pii_mode == "before_llm" and pseudonymiser is None else None,
                llm_provider=llm_provider,
                agent_id=agent_id,
                run_grant=run_grant,
                output_schema=output_schema,
                output_schema_json=output_schema_json,
                pseudonymiser=pseudonymiser,
                limits=limits,
                **({"thinking_level": thinking_level} if thinking_level is not None else {}),
            )
        finally:
            reset_prefetched_llm_credential(credential_token)
        # The agent's own limits, bounded by the platform's (core/langgraph/limits.py).
        run_limits = execution_limits.effective(limits)

        # Compile with checkpointer
        # The configured store (core/langgraph/checkpointer.py); raises rather
        # than falling back to memory when a Postgres store is unavailable.
        checkpointer = await get_checkpointer()
        if breakpoints:
            # Breakpoints (core/langgraph/debugger.py): the run pauses before these nodes.
            compiled = graph.compile(checkpointer=checkpointer, interrupt_before=list(breakpoints))
        else:
            compiled = graph.compile(checkpointer=checkpointer)

        initial_state: AgentState = {
            "messages": [
                SystemMessage(content=amended_prompt),
                HumanMessage(content=human_content),
            ],
            "agent_id": agent_id,
            "agent_type": agent_type,
            "domain": domain,
            "tenant_id": tenant_id,
            "grant_token": run_grant.token,
            # A reused thread (voice ``voice:{call_sid}``) must not inherit a
            # denial from an earlier turn.
            "grant_denial": {},
            # Nor an earlier turn's limit stop.
            "limit_stop": {},
            # Nor an earlier turn's output-schema corrections.
            "output_repairs": 0,
            "output_repair": False,
            "output_invalid": "",
            "output_errors": [],
            "confidence": 0.0,
            "status": "running",
            "output": {},
            "reasoning_trace": [],
            "tool_calls_log": [],
            "hitl_trigger": "",
            "error": "",
        }
        if pseudonymiser is not None:
            initial_state["pseudonym_case_id"] = pseudonymiser.case_id

        # Config for checkpointing
        config = {
            "configurable": {
                "thread_id": run_thread_id,
            }
        }

        # Execute the graph — bounded by MAX_AGENT_DURATION_SEC so a runaway
        # agent can't burn through the tenant's budget. LangGraph's recursion
        # limit caps the step count.
        # The routing decision stays bound for the run: the graph's reasoning
        # node admits each model call under the per-model limits against it.
        route_token = bind_route(route, use_case="agent_run", agent_id=agent_id)
        run_span = tracing.start(
            "agenticorg.agent.run",
            tenant=tenant_id,
            root=True,
            **_run_span_attributes(route, agent_id, agent_type, domain),
        )
        if debugger.enabled():
            # The console links a recorded run to its checkpoint thread.
            run_span.set(**{"agent.thread_id": run_thread_id})
    # enterprise-gate: broad-except-ok reason=insights-records-failed-run-then-reraises
    except (Exception, asyncio.CancelledError) as exc:
        # Insights: a failure here (the credential prefetch, building the graph, the checkpointer) never
        # reaches the main block's ``finally``: record the run failed with the exception class, then
        # re-raise the same exception unchanged. A run already recorded is not recorded again.
        await fact.fail(exc)
        raise
    t0 = time.perf_counter()
    try:
        invoke_config = {**config, "recursion_limit": MAX_AGENT_STEPS}
        result = await asyncio.wait_for(
            compiled.ainvoke(initial_state, config=invoke_config),  # type: ignore[call-overload]
            timeout=run_limits.max_duration_seconds,
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)
        await meter_agent_run(tenant_id)  # billing usage counter; best-effort

        # Extract token usage from AI messages (blended cost estimate)
        tokens_used, cost_usd = _sum_usage(result.get("messages", []), llm_model)
        fact.usage(result.get("messages", []))

        # Bug sheet #36 (2026-09-14): on LangGraph >= 1.x a top-level
        # ``ainvoke`` does NOT raise GraphInterrupt for ``interrupt()`` — it
        # returns the checkpointed state with an ``__interrupt__`` entry.
        # Without this check a HITL-paused run was reported as
        # ``completed`` with an empty ``hitl_trigger`` and no thread_id.
        interrupts = result.get("__interrupt__") or []
        if interrupts:
            logger.info("langgraph_hitl_interrupted", agent_id=agent_id)
        if breakpoints and not interrupts:
            # Paused before a breakpoint: the state so far goes back; the console steps the thread.
            waiting = await debugger.waiting_nodes(compiled, config)
            if waiting:
                logger.info("langgraph_run_paused_at_breakpoint", agent_id=agent_id, before=waiting)
                values = dict(result)
                if pseudonymiser is not None:
                    values["output"] = pseudonymiser.restore_value(values.get("output", {}))
                    values["reasoning_trace"] = pseudonymiser.restore_value(values.get("reasoning_trace", []))
                return fact.capture(
                    _traced_result(
                        run_span,
                        debugger.paused_result(
                            values,
                            waiting,
                            thread_id=config["configurable"]["thread_id"],
                            latency_ms=latency_ms,
                            tokens_used=tokens_used,
                            cost_usd=cost_usd,
                        ),
                    )
                )

        # --- Step 6: PII de-anonymization (after LLM) ---
        # The explanation below is written by a model, so it gets the
        # pseudonymised output and trace; its bullets are restored after.
        masked_output = result.get("output", {})
        masked_trace = result.get("reasoning_trace", [])
        if pseudonymiser is not None:
            result["output"] = pseudonymiser.restore_value(masked_output)
            result["reasoning_trace"] = pseudonymiser.restore_value(masked_trace)
            if result.get("hitl_trigger"):
                result["hitl_trigger"] = pseudonymiser.restore_text(result["hitl_trigger"])
        elif pii_token_map:
            output = result.get("output", {})
            if isinstance(output, dict):
                import json as _json

                raw = _json.dumps(output, default=str)
                restored = pii_redactor.deanonymize(raw, pii_token_map)
                try:
                    output = _json.loads(restored)
                # enterprise-gate: broad-except-ok reason=pii-deanonymized-output-json-falls-back-to-raw-string-wrapper
                except Exception:
                    output = {"raw": restored}
                result["output"] = output
            elif isinstance(output, str):
                result["output"] = pii_redactor.deanonymize(output, pii_token_map)

            # Also deanonymize reasoning trace
            trace = result.get("reasoning_trace", [])
            if trace:
                result["reasoning_trace"] = [
                    pii_redactor.deanonymize(t, pii_token_map) if isinstance(t, str) else t for t in trace
                ]
            logger.info("pii_deanonymized_after_llm", entities=len(pii_token_map), agent_id=agent_id)

        # --- Step 7: Content safety check (if enabled in connector_config) ---
        content_safety_result: dict[str, Any] = {}
        _cs_config = (connector_config or {}).get("content_safety")
        if _cs_config and isinstance(_cs_config, dict):
            try:
                from core.content_safety.checker import check_content_safety

                # Build text to check from output
                _cs_output = result.get("output", {})
                if isinstance(_cs_output, dict):
                    import json as _cs_json

                    _cs_text = _cs_json.dumps(_cs_output, default=str)
                else:
                    _cs_text = str(_cs_output)

                content_safety_result = await check_content_safety(_cs_text, _cs_config)

                if not content_safety_result.get("safe", True):
                    logger.warning(
                        "content_safety_flagged",
                        agent_id=agent_id,
                        issues=len(content_safety_result.get("issues", [])),
                        scores=content_safety_result.get("scores", {}),
                    )
            # enterprise-gate: broad-except-ok reason=content-safety-sidecar-failure-does-not-mark-agent-success
            except Exception as _cs_exc:
                logger.debug("content_safety_check_skipped", error=str(_cs_exc))

        # --- Step 8: Generate explanation (skip for hitl_triggered) ---
        run_status = "hitl_triggered" if interrupts else result.get("status", "completed")
        explanation: dict[str, Any] = {}
        if run_status in ("completed", "failed"):
            try:
                trace = result.get("reasoning_trace", [])
                out = result.get("output", {})
                tools = [
                    tc.get("tool", "")
                    for tc in result.get("tool_calls_log", [])
                    if isinstance(tc, dict) and tc.get("tool")
                ]
                if pseudonymiser is not None:
                    explanation = pseudonymiser.restore_value(
                        await generate_explanation(masked_trace, masked_output, tools, tenant_id=tenant_id)
                    )
                else:
                    explanation = await generate_explanation(trace, out, tools, tenant_id=tenant_id)
            # enterprise-gate: broad-except-ok reason=explanation-sidecar-failure-does-not-change-run-status
            except Exception as exc:
                logger.warning("explanation_generation_failed", error=str(exc))

        # BUG-11 (RU-May01 verification, 2026-05-02): the api response
        # serializer at api/v1/agents.py:run_agent reads
        # ``lg_result.get("tool_calls", [])`` while we emit the
        # log under the key ``tool_calls_log``. Result: every agent
        # run response showed ``tool_calls: []`` even when tools
        # actually executed (verified live against Zoho Books on
        # 2026-05-02 — the run wrote a ``list_invoices_response`` to
        # output but the response field was empty). Dual-emit both
        # keys so the api serializer stays accurate without a
        # cross-module rename. ``tool_calls_log`` stays the canonical
        # internal name.
        tool_log = result.get("tool_calls_log", [])
        response: dict[str, Any] = {
            "status": run_status,
            "output": result.get("output", {}),
            "confidence": result.get("confidence", 0.0),
            "reasoning_trace": result.get("reasoning_trace", []),
            "tool_calls_log": tool_log,
            "tool_calls": tool_log,
            "hitl_trigger": result.get("hitl_trigger", "")
            or (
                pseudonymiser.restore_text(_hitl_trigger_from_interrupts(interrupts))
                if pseudonymiser is not None
                else _hitl_trigger_from_interrupts(interrupts)
            ),
            "output_schema_errors": _output_schema_errors(result, pseudonymiser),
            "error": result.get("error", ""),
            "explanation": explanation,
            "content_safety": content_safety_result,
            "performance": {
                "total_latency_ms": latency_ms,
                "llm_tokens_used": tokens_used,
                "llm_cost_usd": cost_usd,
            },
        }
        if interrupts:
            # The resume endpoint needs the checkpoint thread to continue.
            response["thread_id"] = config["configurable"]["thread_id"]
        if result.get("grant_denial"):
            response["grant_denial"] = result["grant_denial"]
        if result.get("limit_stop"):
            response["limit"] = result["limit_stop"]
        # Long-term memory: what the run asked to keep about its subject.
        if memory_subject and isinstance(response.get("output"), dict) and response["output"].get("remember"):
            try:
                from core.database import get_tenant_session as _memory_session

                async with _memory_session(uuid.UUID(str(tenant_id))) as memory_db:
                    response["remembered"] = await long_term_memory.remember_from_output(
                        memory_db,
                        uuid.UUID(str(tenant_id)),
                        subject=memory_subject,
                        agent_id=agent_id,
                        output=response["output"],
                        run_id=str(response.get("correlation_id") or response.get("task_id") or "") or None,
                    )
            except long_term_memory.SIDECAR_ERRORS as exc:
                logger.warning("memory_store_failed", error=type(exc).__name__)
        return fact.capture(_traced_result(run_span, response))

    except GraphInterrupt as gi:
        run_span.set(**{"agent.run.status": "hitl_triggered"})
        # Older LangGraph / subgraph invocation raises GraphInterrupt when
        # HITL pauses the graph. Retrieve the latest checkpoint state so we
        # can extract hitl_trigger, confidence, output, etc. that were set
        # before the interrupt.
        latency_ms = int((time.perf_counter() - t0) * 1000)
        logger.info("langgraph_hitl_interrupted", agent_id=agent_id)

        # Get the interrupted state from the checkpoint.
        # AsyncPostgresSaver rejects synchronous get_state() on a running event
        # loop with asyncio.InvalidStateError; always prefer aget_state() when
        # available, falling back to sync get_state() only for sync-only stubs.
        try:
            snapshot = await _aget_graph_state(compiled, config)
            state_values = snapshot.values if snapshot else {}
        # enterprise-gate: broad-except-ok reason=hitl-interrupt-state-read-falls-back-to-interrupt-payload
        except Exception:
            state_values = {}

        hitl_trigger = state_values.get("hitl_trigger", "")
        # If we still don't have hitl_trigger, extract from the interrupt payload
        if not hitl_trigger and gi.args:
            hitl_trigger = _hitl_trigger_from_interrupts(gi.args)

        # Bug sheet #36: the ``reason`` node already spent tokens before the
        # gate paused the run — report them instead of a hardcoded 0.
        tokens_used, cost_usd = _sum_usage(state_values.get("messages", []), llm_model)
        fact.usage(state_values.get("messages", []))

        # BUG-11 dual-emit (see comment above): keep both keys.
        hitl_tool_log = state_values.get("tool_calls_log", [])
        if pseudonymiser is not None:
            state_values = {
                **state_values,
                "output": pseudonymiser.restore_value(state_values.get("output", {})),
                "reasoning_trace": pseudonymiser.restore_value(state_values.get("reasoning_trace", [])),
            }
            hitl_trigger = pseudonymiser.restore_text(hitl_trigger)
        return fact.capture(
            {
                "status": "hitl_triggered",
                "output": state_values.get("output", {}),
                "confidence": state_values.get("confidence", 0.0),
                "reasoning_trace": state_values.get("reasoning_trace", []),
                "tool_calls_log": hitl_tool_log,
                "tool_calls": hitl_tool_log,
                "hitl_trigger": hitl_trigger,
                "output_schema_errors": _output_schema_errors(state_values, pseudonymiser),
                "error": "",
                "thread_id": config["configurable"]["thread_id"],
                "performance": {
                    "total_latency_ms": latency_ms,
                    "llm_tokens_used": tokens_used,
                    "llm_cost_usd": cost_usd,
                },
            },
        )

    except ModelGatewayRefused as exc:
        # A model call of the run was refused by a per-model limit.
        logger.warning("agent_run_refused_model_gateway_limit", agent_id=agent_id, reason=exc.reason)
        return fact.capture(_traced_result(run_span, refused_run_result(exc)))
    except GuardrailBlocked as exc:
        logger.warning("agent_run_blocked_guardrail", agent_id=agent_id, rule=exc.rule_name, stage=exc.stage)
        return fact.capture(_traced_result(run_span, guardrail_blocked_result(exc)))
    except _limit_stop_errors():
        # The platform's step ceiling while execution limits are on: the graph ran
        # MAX_AGENT_STEPS nodes without finishing. Off, it fails as any other error.
        run_span.set(**{"agent.run.status": "stopped"})
        latency_ms = int((time.perf_counter() - t0) * 1000)
        execution_limits.meter("step_limit")
        logger.warning("langgraph_agent_step_limit", agent_id=agent_id, max_steps=MAX_AGENT_STEPS)
        return fact.capture(
            {
                "status": "failed",
                "output": {},
                "confidence": 0.0,
                "reasoning_trace": [
                    f"STOPPED (step_limit): the run reached the platform ceiling of {MAX_AGENT_STEPS} graph steps"
                ],
                "tool_calls_log": [],
                "tool_calls": [],
                "hitl_trigger": "",
                "error": f"stopped: the run reached the platform ceiling of {MAX_AGENT_STEPS} graph steps",
                "limit": {"reason": "step_limit", "detail": f"platform ceiling of {MAX_AGENT_STEPS} graph steps"},
                "explanation": {},
                "performance": {"total_latency_ms": latency_ms, "llm_tokens_used": 0, "llm_cost_usd": 0},
            },
        )
    except TimeoutError:
        run_span.set(**{"agent.run.status": "timeout"})
        latency_ms = int((time.perf_counter() - t0) * 1000)
        limits_on = execution_limits.enabled()
        if limits_on:
            execution_limits.meter("duration_limit")
        logger.warning(
            "langgraph_agent_timeout",
            agent_id=agent_id,
            max_duration_sec=run_limits.max_duration_seconds,
        )
        return fact.capture(
            {
                "status": "failed",
                "output": {},
                "confidence": 0.0,
                "reasoning_trace": ["Agent exceeded maximum allowed duration"],
                "tool_calls_log": [],
                "tool_calls": [],  # BUG-11 dual-emit
                "hitl_trigger": "",
                "error": f"timeout: agent exceeded {run_limits.max_duration_seconds}s",
                **(
                    {
                        "limit": {
                            "reason": "duration_limit",
                            "detail": f"the run exceeded its limit of {run_limits.max_duration_seconds} seconds",
                        }
                    }
                    if limits_on
                    else {}
                ),
                "explanation": {},
                "performance": {
                    "total_latency_ms": latency_ms,
                    "llm_tokens_used": 0,
                    "llm_cost_usd": 0,
                },
            },
            error_class="TimeoutError",
        )

    # enterprise-gate: broad-except-ok reason=langgraph-agent-boundary-returns-explicit-failed-status
    except Exception as e:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        logger.error("langgraph_agent_failed", agent_id=agent_id, error=str(e))
        run_span.error(e)

        # Generate explanation for failed runs too
        fail_trace = [f"Agent execution failed: {type(e).__name__}"]
        fail_explanation: dict[str, Any] = {}
        try:
            fail_explanation = await generate_explanation(fail_trace, {}, [], tenant_id=tenant_id)
        # enterprise-gate: broad-except-ok reason=failed-run-explanation-sidecar-remains-failed
        except Exception:
            logger.debug("fail_explanation_skipped", agent_id=agent_id)

        return fact.capture(
            {
                "status": "failed",
                "output": {},
                "confidence": 0.0,
                "reasoning_trace": fail_trace,
                "tool_calls_log": [],
                "tool_calls": [],  # BUG-11 dual-emit
                "hitl_trigger": "",
                "error": str(e),
                "explanation": fail_explanation,
                "performance": {
                    "total_latency_ms": latency_ms,
                    "llm_tokens_used": 0,
                    "llm_cost_usd": 0,
                },
            },
            error_class=type(e).__name__,
        )
    finally:
        reset_route(route_token)
        run_span.end()
        await timeline.persist(run_span.span, tenant_id)
        await fact.finish(span=run_span)


async def resume_agent(
    agent_id: str,
    thread_id: str,
    decision: dict[str, Any],
    system_prompt: str,
    authorized_tools: list[str],
    llm_model: str = "",
    confidence_floor: float = 0.88,
    hitl_condition: str = "",
    connector_config: dict[str, Any] | None = None,
    connector_names: list[str] | None = None,
    tenant_id: str | None = None,
    company_id: str | None = None,
    domain: str | None = None,
    llm_provider: str | None = None,
    grant_token: str = "",
    run_grant: RunGrant | None = None,
    require_paused: bool = False,
    debug: dict[str, Any] | None = None,
    output_schema: str | None = None,
    output_schema_json: dict[str, Any] | None = None,
    limits: dict[str, Any] | None = None,
    thinking_level: str | None = None,
) -> dict[str, Any]:
    """Resume a paused agent after HITL decision.

    Uses LangGraph's Command(resume=...) to continue from the
    interrupt point with the human's decision.

    ``thread_id`` must be scoped to ``tenant_id``; otherwise the resume is
    refused before any checkpoint is read. Without a tenant only the memory
    backend proceeds (legacy callers).

    ``require_paused``: refuse unless the thread has a checkpoint waiting at
    the approval gate (``checkpoint_not_found`` / ``checkpoint_not_paused``).
    Resuming a thread with no checkpoint would otherwise start a new, empty run.
    Refusals and failures carry a ``reason`` code.

    PRD F-1: the grant is resolved again for the resumed run (the tenant's
    mode may have changed and the checkpointed token may have expired); in
    ``warn``/``deny`` the fresh token replaces the checkpointed one.

    ``debug`` (the debugging console) re-enters a run paused at a breakpoint.
    The run's output schema and execution limits are rebuilt into the graph,
    the step is bounded by the run's duration limit, its usage is what the
    step spent (not the thread's total), and an approval the step reaches is
    reported as ``hitl_triggered`` so the caller opens the approval.
    """
    from langgraph.types import Command

    # Insights: the resumed run's fact (entry point ``hitl_resume``, always ``hitl_required``). Tokens and
    # cost are recorded as 0 because a resume reports the whole thread's usage, not what the resume itself
    # spent: the usage after an approval resume is therefore NOT counted in run facts (the paused run's
    # fact holds only what was spent before the pause). Spend metering (spend_usage_rollups) and the cost
    # ledger are the cost truth. A debugging step reports only what the step itself spent, so its usage is
    # kept.
    fact = RunRecorder(
        tenant_id=tenant_id,
        agent_id=agent_id,
        entrypoint=get_entrypoint(default="hitl_resume"),
        domain=domain,
        company_id=company_id,
        confidence_floor=confidence_floor,
        provider=llm_provider,
        model=llm_model,
        thread_id=thread_id,
        use_case="agent_resume",
        record_usage=bool((debug or {}).get("mode")),
    )

    try:
        if canonical_tenant_id(tenant_id) is not None or configured_backend() == BACKEND_POSTGRES:
            if not thread_belongs_to_tenant(thread_id, tenant_id):
                reason = (
                    "checkpoint_thread_tenant_mismatch"
                    if canonical_tenant_id(tenant_id) is not None
                    else "checkpoint_thread_tenant_invalid"
                )
                logger.warning("langgraph_resume_refused", agent_id=agent_id, reason=reason)
                return await fact.finish({"status": "failed", "error": reason, "reason": reason})

        from core.governance.operator_override import blocked_run_result
        from core.governance.operator_override import check as check_operator_override

        override = await check_operator_override(tenant_id, agent_id=agent_id, throttle_unit="agent")
        if override.blocked:
            logger.warning("agent_resume_refused_operator_override", agent_id=agent_id, reason=override.reason)
            return await fact.finish(blocked_run_result(override))

        config = {"configurable": {"thread_id": thread_id}}
        # The configured store (core/langgraph/checkpointer.py); raises rather
        # than falling back to memory when a Postgres store is unavailable.
        checkpointer = await get_checkpointer()

        # A run started with pseudonymisation holds tokens in its checkpoint: its
        # map is required to resume, whatever the flag says now, and only the
        # tokens in that conversation may be restored.
        pseudonymiser: pseudonymisation.PseudonymSession | None = None
        try:
            case_id, checkpoint_messages = await _checkpoint_pseudonym_state(checkpointer, config)
            if case_id is not None:
                pseudonymiser = await pseudonymisation.open_session(tenant_id, case_id, require_existing=True)
                pseudonymiser.note_issued(checkpoint_messages)
        except pseudonymisation.PseudonymisationError as exc:
            logger.warning("langgraph_resume_pseudonymisation_unavailable", agent_id=agent_id, reason=exc.reason)
            return await fact.finish(
                {
                    "status": "failed",
                    "error": f"pseudonymisation_unavailable: {exc.reason}",
                    "reason": "pseudonymisation_unavailable",
                }
            )
        # enterprise-gate: broad-except-ok reason=checkpoint-read-failure-returns-explicit-failed-status
        except Exception as e:
            logger.error("langgraph_resume_failed", agent_id=agent_id, error=str(e))
            reason = e.reason if isinstance(e, CheckpointIntegrityError) else "resume_failed"
            return await fact.finish({"status": "failed", "error": str(e), "reason": reason})

        if run_grant is None:
            run_grant = await resolve_run_grant(
                tenant_id=tenant_id,
                agent_id=agent_id,
                supplied_token=grant_token,
                runtime="langgraph_resume",
            )

        try:
            route = await route_for_agent(
                tenant_id,
                use_case="agent_resume",
                agent_id=agent_id,
                business_unit=domain,
                requested_provider=llm_provider,
                requested_model=llm_model,
            )
        except ModelGatewayRefused as exc:
            logger.warning("agent_resume_refused_model_gateway", agent_id=agent_id, reason=exc.reason)
            return await fact.finish(refused_run_result(exc))
        llm_provider, llm_model = route.provider if route.applied else llm_provider, route.model
        fact.routed(route, provider=llm_provider, model=llm_model)

        credential_token = await prefetch_llm_credential(llm_model, llm_provider, tenant_id)
        try:
            graph = build_agent_graph(
                system_prompt=system_prompt,
                agent_id=agent_id,
                authorized_tools=authorized_tools,
                llm_model=llm_model,
                confidence_floor=confidence_floor,
                hitl_condition=hitl_condition,
                connector_config=connector_config,
                connector_names=connector_names,
                tenant_id=tenant_id,
                company_id=company_id,
                domain=domain,
                llm_provider=llm_provider,
                pseudonymiser=pseudonymiser,
                run_grant=run_grant,
                output_schema=output_schema,
                output_schema_json=output_schema_json,
                limits=limits,
                **({"thinking_level": thinking_level} if thinking_level is not None else {}),
            )
        finally:
            reset_prefetched_llm_credential(credential_token)
        debug_mode = str((debug or {}).get("mode") or "")
        if debug_mode:
            # The console re-enters a run paused at a breakpoint: one node (step) or on to the next breakpoint.
            pause_before = (
                list(debugger.NODES) if debug_mode == "step" else list((debug or {}).get("breakpoints") or [])
            )
            compiled = graph.compile(checkpointer=checkpointer, interrupt_before=pause_before)
        else:
            compiled = graph.compile(checkpointer=checkpointer)

        resume_command: Command[Any] | None
        if debug_mode:
            # A static breakpoint continues on a bare invoke; the fresh grant still replaces the checkpointed one.
            resume_command = (
                None
                if run_grant.mode is EnforcementMode.OFF
                else Command(update={"grant_token": run_grant.token, "grant_denial": {}})
            )
        else:
            resume_command = (
                Command(resume=decision)
                if run_grant.mode is EnforcementMode.OFF
                else Command(resume=decision, update={"grant_token": run_grant.token, "grant_denial": {}})
            )

        route_token = bind_route(route, use_case="agent_resume", agent_id=agent_id)
        run_span = tracing.start(
            "agenticorg.agent.resume", tenant=tenant_id, root=True, **_run_span_attributes(route, agent_id)
        )
    # enterprise-gate: broad-except-ok reason=insights-records-failed-run-then-reraises
    except (Exception, asyncio.CancelledError) as exc:
        # Insights: a failure here (the credential prefetch, building the graph, the checkpointer) never
        # reaches the main block's ``finally``: record the run failed with the exception class, then
        # re-raise the same exception unchanged. A run already recorded is not recorded again.
        await fact.fail(exc)
        raise
    t0 = time.perf_counter()
    try:
        # A debug step reports what it spent: the thread's usage at the pause is subtracted.
        tokens_before = 0
        if require_paused or debug_mode:
            snapshot = await compiled.aget_state(config)  # type: ignore[arg-type]
            if debug_mode and snapshot is not None and isinstance(snapshot.values, dict):
                tokens_before, _ = _sum_usage(snapshot.values.get("messages", []), llm_model)
        if require_paused:
            refusal = ""
            if snapshot is None or not snapshot.values:
                refusal = "checkpoint_not_found"
            elif debug_mode and not (snapshot.next or ()):
                refusal = "checkpoint_not_paused"
            elif not debug_mode and "hitl_gate" not in (snapshot.next or ()):
                refusal = "checkpoint_not_paused"
            if refusal:
                logger.warning("langgraph_resume_refused", agent_id=agent_id, reason=refusal)
                return fact.capture(_traced_result(run_span, {"status": "failed", "error": refusal, "reason": refusal}))
        step_limits = execution_limits.effective(limits)
        try:
            result = await asyncio.wait_for(
                compiled.ainvoke(  # type: ignore[call-overload]
                    resume_command,
                    config={**config, "recursion_limit": MAX_AGENT_STEPS},
                ),
                timeout=step_limits.max_duration_seconds,
            )
        except TimeoutError:
            execution_limits.meter("duration_limit")
            label = "step" if debug_mode else "resumed run"
            detail = f"the {label} exceeded the run limit of {step_limits.max_duration_seconds} seconds"
            logger.warning(
                "langgraph_debug_step_timeout" if debug_mode else "langgraph_resume_timeout",
                agent_id=agent_id,
            )
            return fact.capture(
                _traced_result(
                    run_span,
                    {
                        "status": "failed",
                        "error": f"timeout: {detail}",
                        "reason": "duration_limit",
                        "limit": {"reason": "duration_limit", "detail": detail},
                    },
                ),
                error_class="TimeoutError",
            )
        latency_ms = int((time.perf_counter() - t0) * 1000)
        interrupts = result.get("__interrupt__") or []
        if interrupts:
            # The resumed run reached another approval gate: surface hitl_triggered instead of completed.
            trigger = _hitl_trigger_from_interrupts(interrupts)
            if pseudonymiser is not None:
                trigger = pseudonymiser.restore_text(trigger)
            log = list(result.get("tool_calls_log") or [])
            if debug_mode:
                step_tokens, step_cost = _usage_since(tokens_before, result.get("messages", []), llm_model)
                logger.info("langgraph_debug_step_hitl_interrupted", agent_id=agent_id)
            else:
                step_tokens, step_cost = _sum_usage(result.get("messages", []), llm_model)
                logger.info("langgraph_resume_hitl_interrupted", agent_id=agent_id)
            return fact.capture(
                _traced_result(
                    run_span,
                    {
                        "status": "hitl_triggered",
                        "thread_id": thread_id,
                        "hitl_trigger": result.get("hitl_trigger", "") or trigger,
                        "output": (
                            pseudonymiser.restore_value(result.get("output", {}))
                            if pseudonymiser is not None
                            else result.get("output", {})
                        ),
                        "confidence": result.get("confidence", 0.0),
                        "reasoning_trace": (
                            pseudonymiser.restore_value(result.get("reasoning_trace", []))
                            if pseudonymiser is not None
                            else result.get("reasoning_trace", [])
                        ),
                        "tool_calls_log": log,
                        "tool_calls": log,
                        "output_schema_errors": _output_schema_errors(result, pseudonymiser),
                        **({"paused_before": []} if debug_mode else {}),
                        "performance": {
                            "total_latency_ms": latency_ms,
                            "llm_tokens_used": step_tokens,
                            "llm_cost_usd": step_cost,
                        },
                    },
                )
            )
        if debug_mode:
            step_tokens, step_cost = _usage_since(tokens_before, result.get("messages", []), llm_model)
            waiting = await debugger.waiting_nodes(compiled, config)
            if waiting:
                values = dict(result)
                if pseudonymiser is not None:
                    values["output"] = pseudonymiser.restore_value(values.get("output", {}))
                    values["reasoning_trace"] = pseudonymiser.restore_value(values.get("reasoning_trace", []))
                return fact.capture(
                    _traced_result(
                        run_span,
                        debugger.paused_result(
                            values,
                            waiting,
                            thread_id=thread_id,
                            latency_ms=latency_ms,
                            tokens_used=step_tokens,
                            cost_usd=step_cost,
                        ),
                    )
                )
        # Bug sheet #36: the resumed state carries every AI message on the
        # thread, so this is the whole-thread usage (pre-interrupt reasoning
        # included), not just the post-resume delta. A debug step reports its own.
        if debug_mode:
            tokens_used, cost_usd = _usage_since(tokens_before, result.get("messages", []), llm_model)
        else:
            tokens_used, cost_usd = _sum_usage(result.get("messages", []), llm_model)
        if pseudonymiser is not None:
            result["output"] = pseudonymiser.restore_value(result.get("output", {}))
            result["reasoning_trace"] = pseudonymiser.restore_value(result.get("reasoning_trace", []))
        return fact.capture(
            _traced_result(
                run_span,
                {
                    "status": result.get("status", "completed"),
                    "output": result.get("output", {}),
                    "confidence": result.get("confidence", 0.0),
                    "reasoning_trace": result.get("reasoning_trace", []),
                    "performance": {
                        "total_latency_ms": latency_ms,
                        "llm_tokens_used": tokens_used,
                        "llm_cost_usd": cost_usd,
                    },
                },
            )
        )
    except ModelGatewayRefused as exc:
        logger.warning("agent_resume_refused_model_gateway_limit", agent_id=agent_id, reason=exc.reason)
        return fact.capture(_traced_result(run_span, refused_run_result(exc)))
    except GuardrailBlocked as exc:
        logger.warning("agent_resume_blocked_guardrail", agent_id=agent_id, rule=exc.rule_name, stage=exc.stage)
        return fact.capture(_traced_result(run_span, guardrail_blocked_result(exc)))
    # enterprise-gate: broad-except-ok reason=langgraph-resume-boundary-returns-explicit-failed-status
    except Exception as e:
        logger.error("langgraph_resume_failed", agent_id=agent_id, error=str(e))
        run_span.error(e)
        reason = e.reason if isinstance(e, CheckpointIntegrityError) else "resume_failed"
        return fact.capture(
            _traced_result(run_span, {"status": "failed", "error": str(e), "reason": reason}),
            error_class=type(e).__name__,
        )
    finally:
        reset_route(route_token)
        run_span.end()
        await timeline.persist(run_span.span, tenant_id)
        await fact.finish(span=run_span)


def _run_span_attributes(route: Any, agent_id: str, agent_type: str = "", domain: str = "") -> dict[str, Any]:
    """What an agent run's span records: who runs, under which routing decision (the tenant travels as a reference)."""
    return {
        "agent.id": agent_id,
        "agent.type": agent_type,
        "domain": domain,
        "gateway.correlation_id": getattr(route, "correlation_id", ""),
        "gateway.gated": getattr(route, "gated", None),
        "llm.provider": getattr(route, "provider", ""),
        "llm.model": getattr(route, "model", ""),
    }


def _traced_result(run_span: tracing.SpanHandle, result: dict[str, Any]) -> dict[str, Any]:
    """Record a run's outcome on its span and hand the result back unchanged."""
    performance = result.get("performance")
    run_span.set(
        **{
            "agent.run.status": str(result.get("status", "")),
            "agent.run.error_code": str(result.get("error_code", "")),
            "llm.tokens": performance.get("llm_tokens_used") if isinstance(performance, dict) else None,
        }
    )
    return result


def _build_user_message(task_input: dict[str, Any]) -> str:
    """Build the user message from task input.

    BUG-08 (Uday CA Firms 2026-05-02): the dashboard "Generate Test
    Sample" button posts ``action="shadow_sample"`` as a UI-internal
    sentinel — it does NOT correspond to a registered tool. Before this
    fix the runner concatenated the raw action verbatim into the user
    message ("Action: shadow_sample"), which the LLM faithfully
    interpreted as an unknown function and refused, dropping confidence
    to 0.40 with empty tool_calls. The fix translates the sentinel into
    an exploratory instruction so the LLM picks ONE of the agent's
    registered tools and invokes it with safe defaults, producing a
    real shadow sample run with confidence > 0.70.
    """
    import json

    action = task_input.get("action", "process")
    inputs = task_input.get("inputs", {})
    context = task_input.get("context", {})

    if action == "shadow_sample":
        # Issue #447 / BUG-11 closure: per-agent shadow fixtures. When
        # the API caller (api/v1/agents.py:run_agent) finds a
        # ``shadow_fixture`` in agent.config, it injects the fixture's
        # structured prompt into ``inputs.shadow_prompt``. That prompt
        # names a real, safe tool the agent is authorized to call —
        # much higher LLM tool-call hit rate than the generic hint.
        # Fall through to the generic exploratory hint when no fixture
        # was supplied (covers non-CA agents and any future agent type
        # without a registered fixture).
        shadow_prompt = inputs.get("shadow_prompt")
        if isinstance(shadow_prompt, str) and shadow_prompt.strip():
            expected_tool = inputs.get("shadow_expected_tool")
            tail = ""
            if isinstance(expected_tool, str) and expected_tool.strip():
                tail = (
                    f"\n\n(Shadow sample — invoke the {expected_tool} tool "
                    "with the parameters extracted above. Return the "
                    "structured tool result as JSON.)"
                )
            return shadow_prompt.strip() + tail

        # Generic exploratory hint — the original BUG-08 sentinel
        # translation. Kept so non-CA agents continue to work.
        return (
            "This is a shadow-mode test sample run. Exercise ONE of the "
            "tools available to you with conservative read-only "
            "arguments (e.g. list operations, page=1, no filters, "
            "default date ranges). Return the structured tool result "
            "as JSON. Do NOT fabricate data — if the tool fails, "
            "return the error verbatim with status='error' so shadow "
            "scoring can record an honest signal."
        )

    parts = [f"Action: {action}"]
    if inputs:
        parts.append(f"Inputs: {json.dumps(inputs, default=str, ensure_ascii=False)}")
    if context:
        parts.append(f"Context: {json.dumps(context, default=str, ensure_ascii=False)}")

    return "\n".join(parts)
