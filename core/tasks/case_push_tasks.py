# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Celery entry points that deliver the governed case push outbox (``core.cases.push``).

``dispatch_case_pushes(tenant_id)`` is queued right after a case change commits, so a completed
memo normally reaches the receiver within seconds. The periodic sweep (every 30 s) covers a
missed kick, retries and lease expiry; it runs only when ``AGENTICORG_CASE_PUSH_SWEEP_ENABLED`` is
true, so deployments that do not use case push do no extra work.
"""

from __future__ import annotations

import uuid
from typing import Any

import structlog

from core.tasks.async_runner import run_async
from core.tasks.celery_app import app

logger = structlog.get_logger()


async def _dispatch(tenant_id: str | None) -> dict[str, Any]:
    from core.cases.push import CasePushDispatcher

    dispatcher = CasePushDispatcher()
    if tenant_id:
        report = await dispatcher.dispatch_tenant(uuid.UUID(tenant_id))
    else:
        report = await dispatcher.dispatch_all()
    return {"delivered": report.delivered, "retried": report.retried, "dead_lettered": report.dead_lettered}


@app.task(name="core.tasks.case_push_tasks.dispatch_case_pushes")
def dispatch_case_pushes(tenant_id: str | None = None) -> dict[str, Any]:
    return run_async(_dispatch(tenant_id))


@app.task(name="core.tasks.case_push_tasks.sweep_case_pushes")
def sweep_case_pushes() -> dict[str, Any]:
    from core.config import settings

    if not settings.case_push_sweep_enabled:
        return {"skipped": "case_push_sweep_disabled"}
    return run_async(_dispatch(None))


@app.task(
    name="core.tasks.case_push_tasks.requery_provider_event",
    soft_time_limit=60,
    time_limit=90,
)
def requery_provider_event(
    tenant_id: str,
    case_ref: str,
    actor: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Durably execute a provider-webhook triggered case re-query in Celery."""
    from core.cases.grant_authorizer import case_authorizer
    from core.cases.runtime import CaseRuntime, investigate_case
    from core.cases.states import CaseError

    async def _run() -> dict[str, Any]:
        try:
            await investigate_case(
                uuid.UUID(tenant_id),
                case_ref,
                runtime=CaseRuntime(authorizer_factory=case_authorizer),
                actor=actor,
                reason=reason,
                keep_state_on_failure=True,
            )
            return {"status": "completed", "case_ref": case_ref}
        except CaseError as exc:
            logger.warning("provider_event_requery_refused", case_ref=case_ref, reason=exc.reason)
            return {"status": "refused", "case_ref": case_ref, "reason": exc.reason}

    return run_async(_run())

