# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Multi-Agent Swarms & Attenuated Grantex Sub-Agent Delegation (``core/langgraph/swarms.py``).

Activates ``AgentTeam`` supervisor/handoff execution and the
``delegate_to_specialist_agent`` tool while enforcing strict privilege
attenuation:
1. ``scopes = parent_scopes ∩ child_requested_scopes`` (zero scope escalation).
2. ``budget = min(parent_remaining_budget, requested_budget)`` (carved-out cap).
3. ``delegation_depth = parent_depth + 1 <= max_delegation_depth``.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from langchain_core.tools import StructuredTool

from core.config import settings

MAX_DELEGATION_DEPTH = 3


class SwarmDelegationError(PermissionError):
    """Raised when a sub-agent delegation violates attenuation, depth, or budget invariants."""


@dataclass(frozen=True)
class AttenuatedSubGrant:
    grant_id: str
    tenant_id: str
    parent_agent_id: str
    child_agent_id: str
    scopes: tuple[str, ...]
    budget_usd: Decimal
    delegation_depth: int
    max_delegation_depth: int = MAX_DELEGATION_DEPTH

    def to_claims(self) -> dict[str, Any]:
        return {
            "jti": self.grant_id,
            "agenticorg:tenant_id": self.tenant_id,
            "grantex:parent_agent_id": self.parent_agent_id,
            "grantex:agent_id": self.child_agent_id,
            "grantex:scopes": list(self.scopes),
            "grantex:budget_usd": str(self.budget_usd),
            "grantex:delegation_depth": self.delegation_depth,
            "grantex:max_delegation_depth": self.max_delegation_depth,
        }


def attenuate_subagent_grant(
    *,
    tenant_id: str,
    parent_agent_id: str,
    child_agent_id: str,
    parent_scopes: list[str] | set[str],
    child_requested_scopes: list[str] | set[str],
    parent_remaining_budget_usd: Decimal | float | str = Decimal("1.00"),
    requested_budget_usd: Decimal | float | str | None = None,
    parent_delegation_depth: int = 0,
    max_delegation_depth: int = MAX_DELEGATION_DEPTH,
) -> AttenuatedSubGrant:
    """Compute a strictly attenuated Grantex child sub-grant; fails closed on empty scope or depth overflow."""
    if not tenant_id or not parent_agent_id or not child_agent_id:
        raise SwarmDelegationError("Authenticated tenant_id, parent_agent_id, and child_agent_id are required")
    if parent_agent_id == child_agent_id:
        raise SwarmDelegationError("Self-delegation cycle is forbidden")

    next_depth = int(parent_delegation_depth) + 1
    if next_depth > int(max_delegation_depth):
        raise SwarmDelegationError(f"Maximum delegation depth ({max_delegation_depth}) exceeded at depth {next_depth}")

    p_scopes = {str(s).strip() for s in parent_scopes if str(s).strip()}
    c_scopes = {str(s).strip() for s in child_requested_scopes if str(s).strip()}
    effective_scopes = tuple(sorted(p_scopes & c_scopes))
    if not effective_scopes:
        raise SwarmDelegationError("Attenuated sub-grant has zero overlapping scopes with parent grant")

    parent_budget = Decimal(str(parent_remaining_budget_usd))
    if parent_budget <= Decimal("0"):
        raise SwarmDelegationError("Parent grant has zero remaining budget for delegation")
    req_budget = Decimal(str(requested_budget_usd)) if requested_budget_usd is not None else parent_budget
    if req_budget <= Decimal("0"):
        raise SwarmDelegationError("Requested sub-agent budget must be positive")
    carved_budget = min(parent_budget, req_budget)

    return AttenuatedSubGrant(
        grant_id=f"subgrant_{uuid.uuid4().hex[:20]}",
        tenant_id=str(tenant_id),
        parent_agent_id=str(parent_agent_id),
        child_agent_id=str(child_agent_id),
        scopes=effective_scopes,
        budget_usd=carved_budget,
        delegation_depth=next_depth,
        max_delegation_depth=int(max_delegation_depth),
    )


def select_team_specialist(
    *,
    task_query: str,
    routing_rules: list[dict[str, Any]],
    members: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Deterministically route a task to the highest-matching active ``AgentTeam`` member."""
    if not members:
        return None
    lowered = (task_query or "").lower()
    member_by_id = {str(m["agent_id"]): m for m in members if m.get("agent_id")}
    member_by_role = {str(m.get("role", "")).lower(): m for m in members if m.get("role")}

    for rule in routing_rules or []:
        if not isinstance(rule, dict):
            continue
        keywords = [str(k).lower() for k in (rule.get("keywords") or []) if str(k).strip()]
        if keywords and any(kw in lowered for kw in keywords):
            target_id = str(rule.get("agent_id") or "")
            target_role = str(rule.get("role") or "").lower()
            if target_id in member_by_id:
                return member_by_id[target_id]
            if target_role in member_by_role:
                return member_by_role[target_role]

    # Fallback: highest-weight specialist member
    return max(members, key=lambda m: float(m.get("weight") or 1.0))


SpecialistExecutor = Callable[[str, str, AttenuatedSubGrant], Awaitable[dict[str, Any]]]


def build_delegate_to_specialist_tool(
    *,
    tenant_id: str,
    parent_agent_id: str,
    parent_scopes: list[str],
    parent_budget_usd: Decimal,
    parent_delegation_depth: int,
    allowed_specialists: dict[str, list[str]],
    executor: SpecialistExecutor,
) -> StructuredTool:
    """Build the ``delegate_to_specialist_agent`` LangChain tool bounded strictly to ``allowed_specialists``."""

    async def _delegate(
        specialist_agent_id: str,
        subtask: str,
        requested_scopes: list[str] | None = None,
        max_budget_usd: float | None = None,
    ) -> dict[str, Any]:
        """Delegate a bounded subtask to an authorized specialist agent under an attenuated Grantex sub-grant."""
        if not getattr(settings, "agent_swarm_delegation_enabled", False):
            return {"ok": False, "error": "swarm_delegation_disabled"}
        target = str(specialist_agent_id or "").strip()
        if target not in allowed_specialists:
            return {"ok": False, "error": "specialist_not_in_team"}
        specialist_scopes = allowed_specialists[target]
        wanted_scopes = requested_scopes if requested_scopes else specialist_scopes
        try:
            subgrant = attenuate_subagent_grant(
                tenant_id=tenant_id,
                parent_agent_id=parent_agent_id,
                child_agent_id=target,
                parent_scopes=parent_scopes,
                child_requested_scopes=set(wanted_scopes) & set(specialist_scopes),
                parent_remaining_budget_usd=parent_budget_usd,
                requested_budget_usd=max_budget_usd,
                parent_delegation_depth=parent_delegation_depth,
            )
        except SwarmDelegationError as exc:
            return {"ok": False, "error": "delegation_attenuation_refused", "message": str(exc)}

        output = await executor(target, subtask, subgrant)
        return {
            "ok": True,
            "specialist_agent_id": target,
            "subgrant_id": subgrant.grant_id,
            "attenuated_scopes": list(subgrant.scopes),
            "delegation_depth": subgrant.delegation_depth,
            "result": output,
        }

    return StructuredTool.from_function(
        coroutine=_delegate,
        name="delegate_to_specialist_agent",
        description=(
            "Delegate a domain subtask to an authorized team specialist agent using an attenuated "
            "Grantex child grant that never exceeds parent scopes or budget."
        ),
    )
