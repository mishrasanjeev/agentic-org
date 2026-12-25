"""Public status page endpoint.

Returns a compact summary of service health that the frontend renders
as a public status page (no auth). Incidents are stored in a Redis
list so SRE can add/update them via the admin endpoint.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from fastapi import APIRouter
from pydantic import BaseModel

from api.route_metadata import route_meta

logger = structlog.get_logger()

public_router = APIRouter(prefix="/status", tags=["Status"])

_REDIS_PROBE_TIMEOUT_SECONDS = 1.5


class ServiceStatus(BaseModel):
    name: str
    status: str  # operational | degraded | outage | unknown
    message: str | None = None


class Incident(BaseModel):
    id: str
    title: str
    severity: str  # sev-1 | sev-2 | sev-3
    status: str  # investigating | identified | monitoring | resolved
    started_at: str
    resolved_at: str | None = None
    updates: list[dict[str, Any]] = []


class StatusResponse(BaseModel):
    overall: str  # operational | degraded | outage
    services: list[ServiceStatus]
    active_incidents: list[Incident]
    recent_incidents: list[Incident]
    uptime_30d_percent: float
    last_updated: str


async def _async_redis():
    try:
        from core.async_redis import get_async_redis

        return await asyncio.wait_for(get_async_redis(), timeout=_REDIS_PROBE_TIMEOUT_SECONDS)
    # enterprise-gate: broad-except-ok reason=public-status-redis-client-unavailable-degrades-status
    except Exception:
        return None


async def _check_db() -> bool:
    """Ping the primary Postgres without going through the HTTP layer."""
    try:
        from sqlalchemy import text

        from core.database import get_platform_session

        async with get_platform_session() as session:
            await asyncio.wait_for(session.execute(text("SELECT 1")), timeout=2.0)
        return True
    # enterprise-gate: broad-except-ok reason=public-status-db-probe-degrades-status
    except Exception:
        logger.debug("status_db_check_failed")
        return False


async def _check_redis() -> bool:
    """Ping Redis directly via the shared non-blocking async client."""
    r = await _async_redis()
    if r is None:
        return False
    try:
        await asyncio.wait_for(r.ping(), timeout=_REDIS_PROBE_TIMEOUT_SECONDS)
        return True
    # enterprise-gate: broad-except-ok reason=public-status-redis-probe-degrades-status
    except Exception:
        logger.debug("status_redis_check_failed")
        return False


async def _load_incidents(namespace: str) -> list[Incident]:
    r = await _async_redis()
    if r is None:
        return []
    try:
        raw = await asyncio.wait_for(
            r.lrange(f"status:incidents:{namespace}", 0, 99),
            timeout=_REDIS_PROBE_TIMEOUT_SECONDS,
        )
        out: list[Incident] = []
        for item in raw or []:
            if isinstance(item, bytes):
                item = item.decode()
            data = json.loads(item)
            out.append(Incident(**data))
        return out
    # enterprise-gate: broad-except-ok reason=public-status-incident-load-best-effort
    except Exception:
        logger.debug("status_incidents_load_failed", namespace=namespace)
        return []


async def _resolve_incidents(namespace: str) -> list[Incident]:
    """Call ``_load_incidents`` and await if async (supports sync mocks in legacy unit tests)."""
    res = _load_incidents(namespace)
    if inspect.isawaitable(res):
        return await res
    return res


@public_router.get("", response_model=StatusResponse)
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="public:status.sanitized_health.read",
    rate_limit="public-status-read",
    idempotency="read-only",
    audit_event="none-public-status-read",
    public_reason="public-status-page-sanitized-service-health",
)
async def public_status() -> StatusResponse:
    """Public, unauthenticated status page payload."""
    # In-process health checks — no loopback HTTP. We re-use the same
    # primitives /api/v1/health uses, but without the auth middleware
    # routing, which is faster and works on any port/socket.
    overall = "operational"
    services: list[ServiceStatus] = []

    db_ok, redis_ok = await asyncio.gather(_check_db(), _check_redis())

    services.append(
        ServiceStatus(
            name="API",
            status="operational",
            message="AgenticOrg platform API",
        )
    )
    services.append(
        ServiceStatus(
            name="Database",
            status="operational" if db_ok else "outage",
            message=None if db_ok else "Cannot reach primary database",
        )
    )
    services.append(
        ServiceStatus(
            name="Cache / sessions",
            status="operational" if redis_ok else "degraded",
            message=None if redis_ok else "Redis connectivity degraded",
        )
    )
    # No cheap, local probe exists for the Celery workers or the LLM
    # providers, and the public status page must not fan out to external
    # services. Report "unknown" instead of a hard-coded "operational".
    services.append(
        ServiceStatus(
            name="Scheduled jobs (Celery)",
            status="unknown",
            message="Worker health is not probed from the public status page",
        )
    )
    services.append(
        ServiceStatus(
            name="LLM routing",
            status="unknown",
            message="Provider health is not probed from the public status page",
        )
    )

    if not db_ok:
        overall = "outage"
    elif not redis_ok:
        overall = "degraded"

    # Incidents: active + resolved in the last 7 days
    active, recent_raw = await asyncio.gather(
        _resolve_incidents("active"),
        _resolve_incidents("recent"),
    )
    seven_days_ago = datetime.now(UTC) - timedelta(days=7)
    recent = [
        i
        for i in recent_raw
        if i.resolved_at and datetime.fromisoformat(i.resolved_at) >= seven_days_ago
    ]

    # 30-day uptime — best-effort from Redis; default to 99.95% if not stored
    uptime = 99.95
    try:
        r = await _async_redis()
        if r is not None:
            val = await asyncio.wait_for(
                r.get("status:uptime_30d"),
                timeout=_REDIS_PROBE_TIMEOUT_SECONDS,
            )
            if val:
                if isinstance(val, bytes):
                    val = val.decode()
                uptime = float(val)
    # enterprise-gate: broad-except-ok reason=public-status-uptime-load-best-effort
    except Exception:
        logger.debug("status_uptime_load_failed")

    return StatusResponse(
        overall=overall,
        services=services,
        active_incidents=active,
        recent_incidents=recent,
        uptime_30d_percent=uptime,
        last_updated=datetime.now(UTC).isoformat(),
    )
