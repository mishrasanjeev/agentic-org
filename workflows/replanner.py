"""Dynamic workflow re-planning — sends failure context to LLM for alternative steps."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import structlog

from core import spend
from workflows.parser import WorkflowParser

logger = structlog.get_logger()

MAX_REPLAN_ATTEMPTS = 3


class ReplanError(Exception):
    """Raised when re-planning fails (invalid LLM output, validation error, etc.)."""


_REPLAN_PROMPT_TEMPLATE = """\
You are a workflow re-planner for an enterprise automation platform.

A workflow step has failed. Your job is to generate replacement steps for the
remaining portion of the workflow so it can still achieve its goal.

## Original Workflow Definition
{original_definition}

## Steps Completed Successfully
{completed_steps}

## Failed Step
{failed_step}

## Remaining Steps (not yet executed)
{remaining_steps}

## Instructions
- Return ONLY a JSON array of replacement steps for the remaining portion.
- Each step MUST have at minimum: "id" (string), "type" (one of: {valid_types}).
- Agent steps should include "agent" or "agent_type" specifying the agent.
- You may skip steps that are no longer needed, replace the failed step with an
  alternative approach, or add new steps.
- Step IDs must be unique and must NOT reuse IDs from completed steps.
- Do NOT include any explanation — return raw JSON only.
"""


async def replan_workflow(
    original_definition: dict,
    completed_steps: list[dict],
    failed_step: dict,
    remaining_steps: list[dict],
    *,
    tenant_id: str | None = None,
) -> list[dict]:
    """Ask the LLM to re-plan remaining workflow steps after a failure.

    Parameters
    ----------
    original_definition:
        The full original workflow definition dict.
    completed_steps:
        List of dicts with step id, output, and status for each completed step.
    failed_step:
        Dict describing the step that failed (id, error, config).
    remaining_steps:
        List of step definitions that have not yet been executed.
    tenant_id:
        Optional tenant UUID for tenant-scoped AI credentials, PII policy, and guardrails.

    Returns
    -------
    list[dict]
        Validated list of replacement steps.

    Raises
    ------
    ReplanError
        If the LLM call fails or the returned steps are invalid.
    """
    parser = WorkflowParser()
    valid_types = ", ".join(sorted(parser.VALID_STEP_TYPES))

    prompt = _REPLAN_PROMPT_TEMPLATE.format(
        original_definition=json.dumps(original_definition, indent=2, default=str),
        completed_steps=json.dumps(completed_steps, indent=2, default=str),
        failed_step=json.dumps(failed_step, indent=2, default=str),
        remaining_steps=json.dumps(remaining_steps, indent=2, default=str),
        valid_types=valid_types,
    )

    # ----- pre-LLM PII redaction -----
    from core.pii.redactor import PIIRedactor

    pii_redactor = PIIRedactor()
    token_map: dict[str, str] = {}
    llm_prompt = prompt
    if pii_redactor.mode in ("before_llm", "before_log"):
        llm_prompt, token_map = pii_redactor.redact(prompt)

    # ----- call LLM -----
    raw_response = (
        await _call_llm(llm_prompt, tenant_id=tenant_id)
        if tenant_id is not None
        else await _call_llm(llm_prompt)
    )
    if token_map:
        raw_response = pii_redactor.deanonymize(raw_response, token_map)

    # ----- parse JSON from response -----
    try:
        new_steps = _parse_json_array(raw_response)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ReplanError(f"LLM returned invalid JSON: {exc}") from exc

    if not isinstance(new_steps, list):
        raise ReplanError(f"Expected JSON array from LLM, got {type(new_steps).__name__}")

    if len(new_steps) == 0:
        raise ReplanError("LLM returned empty step list")

    # ----- validate each step -----
    completed_ids = {s.get("id") for s in completed_steps if s.get("id")}
    seen_ids: set[str] = set()
    for step in new_steps:
        if not isinstance(step, dict):
            raise ReplanError(f"Step must be a dict, got {type(step).__name__}")
        if "id" not in step:
            raise ReplanError("Every replanned step must have an 'id'")
        step_id = step["id"]
        if step_id in completed_ids:
            raise ReplanError(f"Replanned step id '{step_id}' conflicts with an already-completed step")
        if step_id in seen_ids:
            raise ReplanError(f"Duplicate replanned step id: {step_id}")
        seen_ids.add(step_id)

        step_type = step.get("type", "agent")
        if step_type not in parser.VALID_STEP_TYPES:
            raise ReplanError(f"Invalid step type '{step_type}' in replanned step '{step_id}'")

    logger.info(
        "workflow_replanned",
        original_remaining=len(remaining_steps),
        new_steps=len(new_steps),
    )

    return new_steps


async def _call_llm(prompt: str, *, tenant_id: str | None = None) -> str:
    """Call the tenant-scoped async chat model with guardrail screening and spend metering."""
    from langchain_core.messages import HumanMessage

    from core.governance.guardrails.hooks import guard_input_messages, guard_output_message
    from core.governance.guardrails.schema import GuardrailBlocked
    from core.langgraph.llm_factory import (
        create_chat_model,
        prefetch_llm_credential,
        reset_prefetched_llm_credential,
    )
    from core.llm.content import model_answer

    messages = [HumanMessage(content=prompt)]
    try:
        messages = await guard_input_messages(messages, tenant_id=tenant_id, agent_id=None)
    except GuardrailBlocked as exc:
        raise ReplanError(f"Re-planning prompt blocked by guardrail: {exc.reason}") from exc

    cred_token = None
    try:
        if tenant_id:
            cred_token = await prefetch_llm_credential("", None, tenant_id)
        try:
            llm = create_chat_model(model="", temperature=0.2, tenant_id=tenant_id)
        finally:
            if cred_token is not None:
                reset_prefetched_llm_credential(cred_token)
        response = await llm.ainvoke(messages)
        if spend.enabled():
            spend.note("message", tenant_id, message=response, llm=llm, default_use_case="workflow.replan")
        response = await guard_output_message(response, tenant_id=tenant_id, agent_id=None, messages=messages)
        content = model_answer(response.content) if hasattr(response, "content") else str(response)
        if content and content.strip():
            return content
    except GuardrailBlocked as exc:
        raise ReplanError(f"Re-planned output blocked by guardrail: {exc.reason}") from exc
    # enterprise-gate: broad-except-ok reason=provider-fallback-ends-in-explicit-replan-error
    except Exception as exc:
        logger.debug("replan_chat_model_unavailable", error=str(exc))
        raise ReplanError(f"No LLM backend available for re-planning: {type(exc).__name__}") from exc

    raise ReplanError("No LLM backend available for re-planning")


def _parse_json_array(raw: str) -> list[dict]:
    """Extract a JSON array from an LLM response that may contain markdown fences."""
    text = raw.strip()
    # Strip markdown code fences
    if text.startswith("```"):
        lines = text.split("\n")
        # Remove first and last fence lines
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    result = json.loads(text)
    if not isinstance(result, list):
        raise ValueError(f"Expected list, got {type(result).__name__}")
    return result


def build_replan_event(
    replan_count: int,
    failed_step_id: str,
    error: str,
    new_steps: list[dict],
) -> dict[str, Any]:
    """Build a replan history event record."""
    return {
        "replan_number": replan_count,
        "timestamp": datetime.now(UTC).isoformat(),
        "failed_step_id": failed_step_id,
        "error": error,
        "replacement_steps": [s.get("id", "unknown") for s in new_steps],
        "replacement_count": len(new_steps),
    }
