# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Post-Run Cognitive Memory Reflector & Subject Derivation (``core/memory/reflector.py``).

Automatically extracts bounded user preferences, counterparty facts, and
episodic outcomes after a completed agent run even when ``context.subject`` is
omitted, supersedes conflicting stale facts via ``supersedes_id``, and
quarantines untrusted external tool outputs from mutating preference memories.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import structlog

from core.config import settings
from core.memory import long_term

logger = structlog.get_logger()

_KEY_VALUE_FACT_RE = re.compile(r"^([a-zA-Z0-9_ -]{3,40}):\s*(.+)$")


def derive_subject_from_context(
    task_input: Any,
    *,
    user_id: str | None = None,
    company_id: str | None = None,
) -> str:
    """Resolve an explicit ``context.subject`` or derive a bounded subject identifier from verified context."""
    explicit = long_term.subject_of(task_input)
    if explicit:
        return explicit
    if isinstance(task_input, dict):
        ctx = task_input.get("context") if isinstance(task_input.get("context"), dict) else {}
        for key in ("counterparty_id", "customer_id", "vendor_id", "case_ref", "account_id"):
            val = ctx.get(key) or task_input.get(key)
            if val:
                norm = long_term.normalise_subject(f"{key}:{val}")
                if norm:
                    return norm
    if user_id:
        return long_term.normalise_subject(f"user:{user_id}")
    if company_id:
        return long_term.normalise_subject(f"company:{company_id}")
    return ""


def _fact_prefix_key(content: str) -> str:
    match = _KEY_VALUE_FACT_RE.match((content or "").strip())
    if not match:
        return ""
    return " ".join(match.group(1).lower().split())


async def reflect_run_memories(
    session: Any,
    tenant_id: uuid.UUID,
    *,
    task_input: Any,
    output: Any,
    agent_id: uuid.UUID | str | None = None,
    user_id: str | None = None,
    company_id: str | None = None,
    run_id: str | None = None,
    had_untrusted_tool_output: bool = False,
) -> dict[str, int]:
    """Persist post-run memories with automatic subject derivation, conflict superseding, and quarantine."""
    if not (long_term.enabled() and getattr(settings, "memory_reflector_enabled", False)):
        return {"stored": 0, "superseded": 0, "quarantined": 0}

    subject = derive_subject_from_context(task_input, user_id=user_id, company_id=company_id)
    if not subject:
        return {"stored": 0, "superseded": 0, "quarantined": 0}

    existing_rows = await long_term.recall(session, tenant_id, subject=subject, agent_id=agent_id, limit=25)
    existing_by_prefix: dict[str, Any] = {}
    for row in existing_rows:
        prefix = _fact_prefix_key(getattr(row, "content", ""))
        if prefix and prefix not in existing_by_prefix:
            existing_by_prefix[prefix] = row

    proposals = long_term.memories_in_output(output)
    default_provenance = "untrusted_external" if had_untrusted_tool_output else "agent_inferred"

    stored = 0
    superseded = 0
    quarantined = 0
    for item in proposals:
        prefix = _fact_prefix_key(item["content"])
        prior = existing_by_prefix.get(prefix) if prefix else None
        supersedes_id = getattr(prior, "id", None) if prior and prior.content != item["content"] else None
        try:
            await long_term.remember(
                session,
                tenant_id,
                subject=subject,
                content=item["content"],
                kind=item["kind"],
                agent_id=agent_id,
                importance=item["importance"],
                source="run",
                provenance=default_provenance,
                supersedes_id=supersedes_id,
                run_id=run_id,
            )
            stored += 1
            if supersedes_id is not None:
                superseded += 1
        except long_term.MemoryStoreError as exc:
            if "quarantined" in exc.code:
                quarantined += 1
                logger.warning("memory_reflection_quarantined", code=exc.code, run_id=run_id)
            else:
                raise
    return {"stored": stored, "superseded": superseded, "quarantined": quarantined}
