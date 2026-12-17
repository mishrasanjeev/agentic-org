# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Short-lived tenant-KEK encrypted Redis envelope for durable workflow CallerGrants.

When ``settings.durable_workflow_dispatch_enabled`` is active, Celery workers run
workflow steps, event-wait resumes, and HITL resumes out-of-process. Persisting
a raw Grantex token in ``WorkflowRun.context``, ``WorkflowEngine`` state, or
Celery broker arguments is prohibited (PRD F-1).

Instead, this module seals ``{"token": ..., "agent_id": ..., "run_id": ...}``
with ``encrypt_for_tenant(..., tenant_id)`` in Redis under a TTL strictly
bounded by the JWT's remaining ``exp`` lifetime (capped at 3600 s). If the
envelope has expired, cannot be decrypted, mismatches ``(run_id, agent_id)``,
or Redis is unreachable, ``load_workflow_caller_grant`` fails closed to
``CallerGrant(agent_id=..., required=True)`` (``caller_token_unavailable=True``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from collections.abc import Mapping
from typing import Any

import structlog

from auth.run_grants import NO_CALLER, CallerGrant
from core.crypto.tenant_secrets import decrypt_for_tenant, encrypt_for_tenant

logger = structlog.get_logger()

MAX_CALLER_GRANT_ENVELOPE_TTL_SECONDS = 3_600
DEFAULT_CALLER_GRANT_ENVELOPE_TTL_SECONDS = 900


def _redis_key(tenant_id: uuid.UUID, workflow_run_id: uuid.UUID) -> str:
    return f"workflow:caller_grant:{tenant_id}:{workflow_run_id}"


def _jwt_remaining_ttl_seconds(token: str) -> int | None:
    """Inspect JWT payload ``exp`` purely to bound cache TTL (0 means already expired).

    Cryptographic signature, audience, scope, and revocation verification still
    run on every tool call via ``auth.grant_enforcement.check_tool_grant``.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return DEFAULT_CALLER_GRANT_ENVELOPE_TTL_SECONDS
    payload_b64 = parts[1]
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return DEFAULT_CALLER_GRANT_ENVELOPE_TTL_SECONDS
    if not isinstance(payload, dict) or "exp" not in payload:
        return DEFAULT_CALLER_GRANT_ENVELOPE_TTL_SECONDS
    try:
        exp = float(payload["exp"])
    except (TypeError, ValueError):
        return 0
    remaining = int(exp - time.time())
    return max(0, min(remaining, MAX_CALLER_GRANT_ENVELOPE_TTL_SECONDS))


async def stash_workflow_caller_grant(
    tenant_id: uuid.UUID,
    workflow_run_id: uuid.UUID,
    caller: CallerGrant,
) -> bool:
    """Seal ``caller`` in Redis encrypted under ``tenant_id``'s KEK for durable worker pickup."""
    if not caller.token:
        return False
    ttl = _jwt_remaining_ttl_seconds(caller.token)
    if ttl is not None and ttl <= 0:
        logger.warning("workflow_caller_grant_already_expired_skip_stash", workflow_run_id=str(workflow_run_id))
        return False
    effective_ttl = ttl or DEFAULT_CALLER_GRANT_ENVELOPE_TTL_SECONDS

    envelope_json = json.dumps(
        {
            "tenant_id": str(tenant_id),
            "workflow_run_id": str(workflow_run_id),
            "agent_id": caller.agent_id,
            "token": caller.token,
        }
    )
    try:
        ciphertext = await encrypt_for_tenant(envelope_json, tenant_id)
        from core.auth_state import get_auth_redis

        redis_client = await get_auth_redis()
        if redis_client is None:
            return False
        await redis_client.set(_redis_key(tenant_id, workflow_run_id), ciphertext, ex=effective_ttl)
        return True
    # enterprise-gate: broad-except-ok reason=stash-failure-fails-closed-to-caller-token-unavailable-on-worker
    except Exception as exc:
        logger.warning(
            "workflow_caller_grant_stash_failed",
            workflow_run_id=str(workflow_run_id),
            error_type=type(exc).__name__,
        )
        return False


async def load_workflow_caller_grant(
    tenant_id: uuid.UUID,
    workflow_run_id: uuid.UUID,
    marker: Mapping[str, Any] | None,
) -> CallerGrant:
    """Restore a stashed ``CallerGrant`` for ``(tenant_id, workflow_run_id)``, failing closed if unavailable."""
    if not isinstance(marker, Mapping):
        return NO_CALLER
    expected_agent_id = str(marker.get("agent_id") or "")
    fail_closed = CallerGrant(agent_id=expected_agent_id, required=True)

    from core.config import settings

    if not settings.durable_workflow_dispatch_enabled:
        return fail_closed

    try:
        from core.auth_state import get_auth_redis

        redis_client = await get_auth_redis()
        if redis_client is None:
            return fail_closed
        raw_ct = await redis_client.get(_redis_key(tenant_id, workflow_run_id))
        if not raw_ct:
            return fail_closed
        ct_str = raw_ct.decode("utf-8") if isinstance(raw_ct, (bytes, bytearray)) else str(raw_ct)
        plaintext = await asyncio.to_thread(decrypt_for_tenant, ct_str)
        parsed = json.loads(plaintext)
    # enterprise-gate: broad-except-ok reason=corrupt-grant-envelope-fails-closed-to-required
    except Exception as exc:
        logger.warning(
            "workflow_caller_grant_load_failed",
            workflow_run_id=str(workflow_run_id),
            error_type=type(exc).__name__,
        )
        return fail_closed

    if not isinstance(parsed, dict):
        return fail_closed
    if (
        str(parsed.get("tenant_id") or "") != str(tenant_id)
        or str(parsed.get("workflow_run_id") or "") != str(workflow_run_id)
        or str(parsed.get("agent_id") or "") != expected_agent_id
    ):
        logger.warning("workflow_caller_grant_scope_mismatch", workflow_run_id=str(workflow_run_id))
        return fail_closed

    token = str(parsed.get("token") or "").strip()
    if not token:
        return fail_closed
    ttl = _jwt_remaining_ttl_seconds(token)
    if ttl is not None and ttl <= 0:
        return fail_closed
    return CallerGrant(token=token, agent_id=expected_agent_id)
