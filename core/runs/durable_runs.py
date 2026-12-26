# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Durable hybrid sync-to-async run ledger, Redis Streams event bus, and cancellation."""

from __future__ import annotations

import asyncio
import inspect
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import select

from core.config import settings
from core.database import get_tenant_session
from core.models.agent_run import AgentRun

logger = structlog.get_logger()

TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled", "timed_out"})
_STREAM_MAXLEN = 1000
_DEFAULT_HEARTBEAT_SECONDS = 15.0
_DEFAULT_POLL_INTERVAL_SECONDS = 0.5
# enterprise-gate: process-local-ok reason=python-asyncio-strong-task-ref-registry-prevents-premature-gc
_ACTIVE_RUN_TASKS: set[asyncio.Task[Any]] = set()
_IN_HYBRID_RUNNER: ContextVar[bool] = ContextVar("_IN_HYBRID_RUNNER", default=False)


def track_background_task(task: asyncio.Task[Any], *, run_id: str | uuid.UUID) -> asyncio.Task[Any]:
    """Retain a strong reference to a decoupled asyncio.Task until completion and drain exceptions."""
    _ACTIVE_RUN_TASKS.add(task)

    def _on_done(done_task: asyncio.Task[Any]) -> None:
        _ACTIVE_RUN_TASKS.discard(done_task)
        if done_task.cancelled():
            return
        exc = done_task.exception()
        if exc is not None:
            logger.warning("hybrid_async_run_failed", run_id=str(run_id), error=str(exc))

    task.add_done_callback(_on_done)
    return task


def run_events_stream_key(tenant_id: str | uuid.UUID, run_id: str | uuid.UUID) -> str:
    return f"run:events:{tenant_id}:{run_id}"


def run_cancel_flag_key(tenant_id: str | uuid.UUID, run_id: str | uuid.UUID) -> str:
    return f"run:cancel:{tenant_id}:{run_id}"


def build_accepted_payload(run_id: str | uuid.UUID, *, status: str = "queued") -> dict[str, Any]:
    rid = str(run_id)
    return {
        "run_id": rid,
        "status": status,
        "status_url": f"/api/v1/runs/{rid}",
        "stream_url": f"/api/v1/runs/{rid}/stream",
        "cancel_url": f"/api/v1/runs/{rid}/cancel",
    }


def serialize_agent_run(row: AgentRun) -> dict[str, Any]:
    rid = str(row.id)
    return {
        "run_id": rid,
        "run_kind": row.run_kind,
        "target_id": row.target_id,
        "status": row.status,
        "queue_name": row.queue_name,
        "cancel_requested": bool(row.cancel_requested),
        "result": row.result_payload,
        "error": row.error_message,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "cancelled_at": row.cancelled_at.isoformat() if row.cancelled_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "status_url": f"/api/v1/runs/{rid}",
        "stream_url": f"/api/v1/runs/{rid}/stream",
        "cancel_url": f"/api/v1/runs/{rid}/cancel",
    }


def should_prefer_async(request: Request | None) -> bool:
    """Return True when the caller opted into asynchronous 202 handoff."""
    if request is None:
        return False
    prefer = (request.headers.get("prefer") or "").lower()
    if "respond-async" in prefer:
        return True
    async_qp = (request.query_params.get("async") or "").strip().lower()
    return async_qp in {"1", "true", "yes"}


def hybrid_runs_active(request: Request | None) -> bool:
    """Return True only when the Wave 4 hybrid-async feature flag is enabled."""
    if _IN_HYBRID_RUNNER.get():
        return False
    if not getattr(settings, "hybrid_async_runs_enabled", False):
        return False
    return request is not None


async def publish_run_event(
    tenant_id: str | uuid.UUID,
    run_id: str | uuid.UUID,
    event_type: str,
    data: dict[str, Any],
) -> str | None:
    """Append an event to Redis Stream ``run:events:{tenant_id}:{run_id}`` with bounded MAXLEN/TTL."""
    ttl = int(getattr(settings, "hybrid_async_stream_ttl_seconds", 3600) or 3600)
    try:
        from core.auth_state import get_auth_redis

        redis_client = await get_auth_redis()
        if redis_client is None:
            return None
        xadd = getattr(redis_client, "xadd", None)
        if not callable(xadd):
            return None
        key = run_events_stream_key(tenant_id, run_id)
        payload = json.dumps(jsonable_encoder(data), ensure_ascii=False, default=str)
        entry_id = await xadd(
            key,
            {"event": event_type, "data": payload, "run_id": str(run_id)},
            maxlen=_STREAM_MAXLEN,
            approximate=True,
        )
        expire = getattr(redis_client, "expire", None)
        if callable(expire) and ttl > 0:
            res = expire(key, ttl)
            if inspect.isawaitable(res):
                await res
        if isinstance(entry_id, (bytes, bytearray)):
            return entry_id.decode("utf-8")
        return str(entry_id)
    # enterprise-gate: broad-except-ok reason=redis-stream-publish-failure-degrades-to-postgres-status-polling
    except Exception:
        return None


def _decode_stream_field(val: Any) -> str:
    if isinstance(val, (bytes, bytearray)):
        return val.decode("utf-8")
    return str(val)


async def read_run_events(
    tenant_id: str | uuid.UUID,
    run_id: str | uuid.UUID,
    *,
    last_event_id: str = "0-0",
    count: int = 200,
) -> list[tuple[str, str, dict[str, Any]]]:
    """Read events strictly after ``last_event_id`` from ``run:events:{tenant_id}:{run_id}``."""
    try:
        from core.auth_state import get_auth_redis

        redis_client = await get_auth_redis()
        if redis_client is None:
            return []
        xrange = getattr(redis_client, "xrange", None)
        if not callable(xrange):
            return []
        key = run_events_stream_key(tenant_id, run_id)
        min_id = "-" if last_event_id in ("", "0", "0-0") else f"({last_event_id}"
        rows = await xrange(key, min=min_id, max="+", count=count)
        out: list[tuple[str, str, dict[str, Any]]] = []
        for raw_id, fields in rows or []:
            eid = _decode_stream_field(raw_id)
            decoded_fields = {_decode_stream_field(k): _decode_stream_field(v) for k, v in (fields or {}).items()}
            ev_name = decoded_fields.get("event") or "message"
            raw_data = decoded_fields.get("data") or "{}"
            try:
                parsed = json.loads(raw_data)
                data_dict = parsed if isinstance(parsed, dict) else {"value": parsed}
            except ValueError:
                data_dict = {"raw": raw_data}
            out.append((eid, ev_name, data_dict))
        return out
    # enterprise-gate: broad-except-ok reason=redis-stream-read-failure-falls-back-to-postgres-run-state
    except Exception:
        return []


async def is_run_cancelled(tenant_id: str | uuid.UUID, run_id: str | uuid.UUID) -> bool:
    """Check fast Redis cancellation flag, falling back to the Postgres run ledger."""
    try:
        from core.auth_state import get_auth_redis

        redis_client = await get_auth_redis()
        if redis_client is not None:
            val = await redis_client.get(run_cancel_flag_key(tenant_id, run_id))
            if val:
                return True
    # enterprise-gate: broad-except-ok reason=redis-cancel-check-failure-falls-back-to-postgres-ledger
    except Exception:  # noqa: S110
        pass

    tid = uuid.UUID(str(tenant_id))
    rid = uuid.UUID(str(run_id))
    async with get_tenant_session(tid) as session:
        row = await session.scalar(
            select(AgentRun).where(AgentRun.tenant_id == tid, AgentRun.id == rid)
        )
        return bool(row and (row.cancel_requested or row.status == "cancelled"))


async def create_durable_run(
    *,
    tenant_id: str | uuid.UUID,
    run_kind: str,
    target_id: str | None = None,
    queue_name: str = "agents-interactive",
    request_payload: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    created_by: str | uuid.UUID | None = None,
) -> tuple[AgentRun, bool]:
    """Insert a durable AgentRun or return the existing row for the same idempotency key."""
    tid = uuid.UUID(str(tenant_id))
    actor_uuid = uuid.UUID(str(created_by)) if created_by else None
    clean_idem = idempotency_key.strip()[:128] if idempotency_key and idempotency_key.strip() else None

    async with get_tenant_session(tid) as session:
        if clean_idem:
            existing = await session.scalar(
                select(AgentRun).where(
                    AgentRun.tenant_id == tid,
                    AgentRun.run_kind == run_kind,
                    AgentRun.idempotency_key == clean_idem,
                )
            )
            if existing is not None:
                return existing, False

        row = AgentRun(
            id=uuid.uuid4(),
            tenant_id=tid,
            run_kind=run_kind,
            target_id=str(target_id) if target_id is not None else None,
            status="queued",
            queue_name=queue_name,
            idempotency_key=clean_idem,
            created_by=actor_uuid,
            request_payload=jsonable_encoder(request_payload or {}),
        )
        session.add(row)
        await session.flush()
        return row, True


async def get_durable_run(tenant_id: str | uuid.UUID, run_id: str | uuid.UUID) -> AgentRun | None:
    tid = uuid.UUID(str(tenant_id))
    rid = uuid.UUID(str(run_id))
    async with get_tenant_session(tid) as session:
        return await session.scalar(
            select(AgentRun).where(AgentRun.tenant_id == tid, AgentRun.id == rid)
        )


async def _update_run_state(
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    *,
    status: str,
    result_payload: Any = None,
    error_message: str | None = None,
) -> None:
    now = datetime.now(UTC)
    async with get_tenant_session(tenant_id) as session:
        row = await session.scalar(
            select(AgentRun).where(AgentRun.tenant_id == tenant_id, AgentRun.id == run_id)
        )
        if row is None:
            return
        if row.status in TERMINAL_RUN_STATUSES:
            return
        row.status = status
        row.updated_at = now
        if status == "running" and row.started_at is None:
            row.started_at = now
        if status in TERMINAL_RUN_STATUSES:
            row.completed_at = now
            if result_payload is not None:
                encoded = jsonable_encoder(result_payload)
                row.result_payload = encoded if isinstance(encoded, dict) else {"value": encoded}
            if error_message is not None:
                row.error_message = error_message[:4000]
            if status == "cancelled" and row.cancelled_at is None:
                row.cancelled_at = now


async def request_run_cancel(tenant_id: str | uuid.UUID, run_id: str | uuid.UUID) -> AgentRun | None:
    """Mark a tenant-owned run for cancellation in Postgres and Redis."""
    tid = uuid.UUID(str(tenant_id))
    rid = uuid.UUID(str(run_id))
    now = datetime.now(UTC)
    async with get_tenant_session(tid) as session:
        row = await session.scalar(
            select(AgentRun).where(AgentRun.tenant_id == tid, AgentRun.id == rid)
        )
        if row is None:
            return None
        row.cancel_requested = True
        row.cancelled_at = row.cancelled_at or now
        if row.status == "queued":
            row.status = "cancelled"
            row.completed_at = now
        row.updated_at = now
        await session.flush()

    ttl = int(getattr(settings, "hybrid_async_stream_ttl_seconds", 3600) or 3600)
    try:
        from core.auth_state import get_auth_redis

        redis_client = await get_auth_redis()
        if redis_client is not None:
            await redis_client.set(run_cancel_flag_key(tid, rid), "1", ex=max(60, ttl))
    # enterprise-gate: broad-except-ok reason=redis-cancel-flag-failure-is-backed-by-durable-postgres-cancel-column
    except Exception:  # noqa: S110
        pass

    await publish_run_event(tid, rid, "run.cancelled" if row.status == "cancelled" else "run.cancel_requested", {
        "run_id": str(rid),
        "status": row.status,
    })
    return row


def format_run_sse(event_id: str, event_type: str, data: dict[str, Any]) -> str:
    payload = json.dumps(jsonable_encoder(data), ensure_ascii=False, default=str)
    return f"id: {event_id}\nevent: {event_type}\ndata: {payload}\n\n"


async def stream_run_sse(
    tenant_id: str | uuid.UUID,
    run_id: str | uuid.UUID,
    *,
    last_event_id: str = "0-0",
    heartbeat_seconds: float = _DEFAULT_HEARTBEAT_SECONDS,
    poll_interval_seconds: float = _DEFAULT_POLL_INTERVAL_SECONDS,
) -> AsyncIterator[str]:
    """Yield replayable W3C SSE frames for a durable run without cancelling on disconnect."""
    cursor = last_event_id or "0-0"
    idle_elapsed = 0.0
    emitted_terminal = False

    while True:
        events = await read_run_events(tenant_id, run_id, last_event_id=cursor)
        if events:
            idle_elapsed = 0.0
            for eid, ev_name, data in events:
                cursor = eid
                yield format_run_sse(eid, ev_name, data)
                if ev_name in {"run.completed", "run.error", "run.cancelled"}:
                    emitted_terminal = True
            if emitted_terminal:
                break

        row = await get_durable_run(tenant_id, run_id)
        if row is None:
            break
        if row.status in TERMINAL_RUN_STATUSES:
            ev_name = {
                "completed": "run.completed",
                "cancelled": "run.cancelled",
            }.get(row.status, "run.error")
            yield format_run_sse(
                f"{cursor}-terminal" if cursor not in ("", "0", "0-0") else "terminal",
                ev_name,
                serialize_agent_run(row),
            )
            break

        await asyncio.sleep(poll_interval_seconds)
        idle_elapsed += poll_interval_seconds
        if heartbeat_seconds > 0 and idle_elapsed >= heartbeat_seconds:
            idle_elapsed = 0.0
            yield ": keepalive\n\n"


async def execute_hybrid_run(
    request: Request | None,
    *,
    tenant_id: str | uuid.UUID,
    run_kind: str,
    target_id: str | None,
    queue_name: str,
    request_payload: dict[str, Any] | None,
    runner: Callable[[], Awaitable[Any]],
    created_by: str | uuid.UUID | None = None,
    sync_wait_seconds: float | None = None,
) -> Any:
    """Execute synchronously within the fast window or hand off to HTTP 202 + replayable stream.

    When ``settings.hybrid_async_runs_enabled`` is False (default), invokes ``runner()``
    directly with zero overhead or response-shape change.
    """
    if not hybrid_runs_active(request):
        return await runner()

    tid = uuid.UUID(str(tenant_id))
    idem_key = request.headers.get("idempotency-key") if request is not None else None
    row, created = await create_durable_run(
        tenant_id=tid,
        run_kind=run_kind,
        target_id=target_id,
        queue_name=queue_name,
        request_payload=request_payload,
        idempotency_key=idem_key,
        created_by=created_by,
    )
    if not created:
        if row.status == "completed" and row.result_payload is not None and not should_prefer_async(request):
            return row.result_payload
        return JSONResponse(
            status_code=202,
            content=build_accepted_payload(row.id, status=row.status),
            headers={"Location": f"/api/v1/runs/{row.id}"},
        )

    run_id = row.id
    await publish_run_event(tid, run_id, "run.queued", build_accepted_payload(run_id, status="queued"))

    async def _run_decoupled() -> Any:
        if await is_run_cancelled(tid, run_id):
            await _update_run_state(tid, run_id, status="cancelled")
            await publish_run_event(tid, run_id, "run.cancelled", {"run_id": str(run_id), "status": "cancelled"})
            return None
        await _update_run_state(tid, run_id, status="running")
        await publish_run_event(tid, run_id, "run.started", {"run_id": str(run_id), "status": "running"})
        tok = _IN_HYBRID_RUNNER.set(True)
        try:
            output = await runner()
        except asyncio.CancelledError:
            await _update_run_state(tid, run_id, status="cancelled")
            await publish_run_event(tid, run_id, "run.cancelled", {"run_id": str(run_id), "status": "cancelled"})
            raise
        # enterprise-gate: broad-except-ok reason=decoupled-run-worker-persists-failure-state-and-emits-error-event
        except Exception as exc:  # noqa: BLE001
            await _update_run_state(tid, run_id, status="failed", error_message=str(exc) or type(exc).__name__)
            await publish_run_event(
                tid,
                run_id,
                "run.error",
                {"run_id": str(run_id), "status": "failed", "error": str(exc) or type(exc).__name__},
            )
            raise
        finally:
            _IN_HYBRID_RUNNER.reset(tok)
        if await is_run_cancelled(tid, run_id):
            await _update_run_state(tid, run_id, status="cancelled")
            await publish_run_event(tid, run_id, "run.cancelled", {"run_id": str(run_id), "status": "cancelled"})
            return output
        await _update_run_state(tid, run_id, status="completed", result_payload=output)
        await publish_run_event(
            tid,
            run_id,
            "run.completed",
            {"run_id": str(run_id), "status": "completed", "result": jsonable_encoder(output)},
        )
        return output

    task = track_background_task(asyncio.create_task(_run_decoupled()), run_id=run_id)

    if should_prefer_async(request):
        return JSONResponse(
            status_code=202,
            content=build_accepted_payload(run_id, status="queued"),
            headers={"Location": f"/api/v1/runs/{run_id}"},
        )

    wait_budget = (
        float(sync_wait_seconds)
        if sync_wait_seconds is not None
        else float(getattr(settings, "hybrid_async_sync_wait_seconds", 25.0) or 25.0)
    )
    done, _pending = await asyncio.wait({task}, timeout=max(0.05, wait_budget))
    if task in done:
        return task.result()

    return JSONResponse(
        status_code=202,
        content=build_accepted_payload(run_id, status="running"),
        headers={"Location": f"/api/v1/runs/{run_id}"},
    )
