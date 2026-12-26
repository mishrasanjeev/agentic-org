# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Tenant-scoped durable run status, replayable SSE stream, and cancellation API."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from api.deps import get_current_tenant
from api.route_metadata import route_meta
from core.runs.durable_runs import (
    get_durable_run,
    request_run_cancel,
    serialize_agent_run,
    stream_run_sse,
)

router = APIRouter()


def _parse_run_id(run_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Run not found") from exc


@router.get("/runs/{run_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.read",
    rate_limit="standard",
)
async def get_run_status(
    run_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Return the current status and payload for a tenant-owned durable run."""
    rid = _parse_run_id(run_id)
    row = await get_durable_run(tenant_id, rid)
    if row is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return serialize_agent_run(row)


@router.get("/runs/{run_id}/stream")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.read",
    rate_limit="standard",
)
async def stream_run_events(
    run_id: str,
    request: Request,
    after: str | None = Query(default=None, description="Optional Redis Stream event ID cursor"),
    tenant_id: str = Depends(get_current_tenant),
) -> StreamingResponse:
    """Replay and tail SSE events for a tenant-owned durable run.

    Supports ``Last-Event-ID`` header or ``?after=<id>`` query cursor, emits
    ``: keepalive`` comments every 15s, and never cancels the underlying run
    when the client disconnects.
    """
    rid = _parse_run_id(run_id)
    row = await get_durable_run(tenant_id, rid)
    if row is None:
        raise HTTPException(status_code=404, detail="Run not found")

    cursor = (request.headers.get("last-event-id") or after or "0-0").strip() or "0-0"
    return StreamingResponse(
        stream_run_sse(tenant_id, rid, last_event_id=cursor),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/runs/{run_id}/cancel")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="agents.write",
    rate_limit="standard",
    idempotency="run-cancel-idempotent",
    audit_event="runs.cancel_requested",
)
async def cancel_run(
    run_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Request explicit cancellation of a tenant-owned durable run."""
    rid = _parse_run_id(run_id)
    row = await request_run_cancel(tenant_id, rid)
    if row is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return serialize_agent_run(row)
