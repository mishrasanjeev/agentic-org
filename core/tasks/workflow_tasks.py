"""Celery tasks for workflow wait, event and HITL deadline handling.

Workflow run state is durable in PostgreSQL via ``WorkflowStateStore``.
Redis is still used for best-effort event-listener cache cleanup, but these
tasks must not mutate ``wfstate:{run_id}`` directly or treat Redis listener
keys as authoritative.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from core.tasks.async_runner import run_async
from core.tasks.celery_app import app
from workflows.event_waits import WorkflowEventWaitStore
from workflows.state_store import WorkflowStateStore

logger = structlog.get_logger()


# Resume/timeout tasks used to swallow every exception into a return dict,
# which permanently stranded the run. They now re-raise so Celery retries
# with backoff; structured returns are reserved for terminal not-found/noop.
def _task_retry_options() -> dict[str, Any]:
    # Fresh dicts per task: Celery's autoretry mutates ``retry_kwargs`` in
    # place (countdown/max_retries), so sharing one would leak state across tasks.
    return {
        "bind": True,
        "autoretry_for": (Exception,),
        "retry_backoff": True,
        "retry_kwargs": {"max_retries": 5},
    }


# A wait/event step schedules its resume/timeout *before* the engine persists
# ``waiting_*``. If the task lands in that gap the run is still ``running``
# with no ``waiting_step_id``; retry shortly instead of a permanent noop.
_CHECKPOINT_RETRY_COUNTDOWN_SECONDS = 2
_CHECKPOINT_RETRY_MAX = 10


def _state_store() -> WorkflowStateStore:
    return WorkflowStateStore()


def _event_wait_store() -> WorkflowEventWaitStore:
    return WorkflowEventWaitStore()


def _get_redis():
    """Return a synchronous Redis client for event-listener cleanup."""
    import os

    import redis

    url = os.getenv("AGENTICORG_REDIS_URL", "redis://localhost:6379/1")
    return redis.from_url(url, decode_responses=True)


def _clean_event_wait_keys(r: Any, run_id: str, step_id: str) -> None:
    """Delete any wait-for-event keys for this (run, step)."""
    event_pattern = f"wfwait_event:*:{run_id}:{step_id}"
    cursor = 0
    while True:
        cursor, keys = r.scan(cursor=cursor, match=event_pattern, count=100)
        if keys:
            r.delete(*keys)
        if cursor == 0:
            break


def _best_effort_clean_event_wait_keys(run_id: str, step_id: str) -> None:
    try:
        r = _get_redis()
        try:
            _clean_event_wait_keys(r, run_id, step_id)
        finally:
            close = getattr(r, "close", None)
            if close is not None:
                close()
    # enterprise-gate: broad-except-ok reason=best-effort-redis-cleanup-after-durable-state-change
    except Exception as exc:  # noqa: BLE001 - cleanup cache must not block state progress.
        logger.warning(
            "workflow_event_wait_cleanup_failed",
            run_id=run_id,
            step_id=step_id,
            error=str(exc),
        )


async def _drive_engine_and_sync(store: WorkflowStateStore, run_id: str, step_id: str, log: Any) -> dict:
    """Re-drive the engine after a durable state flip and sync the DB run.

    Without this the run is left at ``status=running`` with nobody executing
    the remaining steps (stranded run).
    """
    from auth.caller_grant_envelope import load_workflow_caller_grant
    from auth.run_grants import CALLER_GRANT_KEY, NO_CALLER, bind_caller_grant
    from workflows.engine import WorkflowEngine
    from workflows.run_sync import sync_engine_state_to_workflow_run

    pre_state = await store.load(run_id) or {}
    pre_tid = pre_state.get("tenant_id")
    pre_wf_run_id = pre_state.get("workflow_run_id")
    pre_marker = pre_state.get(CALLER_GRANT_KEY)
    restored_caller = NO_CALLER
    if isinstance(pre_marker, dict) and pre_tid and pre_wf_run_id:
        try:
            restored_caller = await load_workflow_caller_grant(
                uuid.UUID(str(pre_tid)),
                uuid.UUID(str(pre_wf_run_id)),
                pre_marker,
            )
        except ValueError:
            restored_caller = NO_CALLER

    engine = WorkflowEngine(store)
    with bind_caller_grant(restored_caller):
        engine_result = await engine.execute(run_id)
    state = await store.load(run_id) or {}
    tenant_id = state.get("tenant_id")
    workflow_run_id = state.get("workflow_run_id")
    if tenant_id and workflow_run_id:
        await sync_engine_state_to_workflow_run(
            tenant_id=uuid.UUID(str(tenant_id)),
            workflow_run_id=uuid.UUID(str(workflow_run_id)),
            engine_run_id=run_id,
            state=state,
        )
    else:
        log.warning("workflow_run_sync_skipped_missing_context", step_id=step_id)
    return engine_result if isinstance(engine_result, dict) else {}


async def _load_matched_event_payload(
    run_id: str, step_id: str, tenant_id: str | None, log: Any
) -> dict[str, Any] | None:
    """Read the durable matched webhook event payload for a waiting_event step."""
    event_store = _event_wait_store()
    parsed_tid: uuid.UUID | None = None
    if tenant_id:
        try:
            parsed_tid = uuid.UUID(str(tenant_id))
        except ValueError:
            parsed_tid = None
    try:
        try:
            await event_store.init(tenant_id=parsed_tid)
        except TypeError:
            await event_store.init()
        get_matched = getattr(event_store, "get_matched", None)
        if not callable(get_matched):
            return None
        record = await get_matched(engine_run_id=run_id, step_id=step_id, tenant_id=parsed_tid)
        if record is not None and isinstance(record.matched_event, dict):
            return record.matched_event
        return None
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
        log.warning("workflow_matched_event_load_failed", error=str(exc))
        return None
    finally:
        close_fn = getattr(event_store, "close", None)
        if callable(close_fn):
            try:
                await close_fn()
            except (OSError, RuntimeError):
                pass


async def _resume_workflow_wait_async(
    run_id: str,
    step_id: str,
    event_data: dict[str, Any] | None = None,
) -> dict:
    log = logger.bind(run_id=run_id, step_id=step_id)
    store = _state_store()
    await store.init()
    try:
        state = await store.load(run_id)
        if not state:
            log.warning("workflow_state_not_found")
            return {"status": "error", "reason": "workflow_state_not_found"}

        current_status = state.get("status")
        if (
            current_status == "running"
            and not state.get("waiting_step_id")
            and step_id not in (state.get("step_results") or {})
        ):
            log.info("workflow_wait_checkpoint_pending")
            return {"status": "retry", "reason": "waiting checkpoint not yet persisted"}
        if current_status not in ("waiting_delay", "waiting_event"):
            log.info("workflow_not_waiting", status=current_status)
            return {"status": "noop", "reason": f"current status is {current_status}"}

        waiting_step_id = state.get("waiting_step_id")
        if waiting_step_id and waiting_step_id != step_id:
            log.warning(
                "waiting_step_mismatch",
                expected=waiting_step_id,
                received=step_id,
            )
            return {
                "status": "error",
                "reason": "waiting_step_id does not match",
            }

        resolved_event = event_data
        if current_status == "waiting_event" and resolved_event is None:
            resolved_event = await _load_matched_event_payload(
                run_id, step_id, state.get("tenant_id"), log
            )

        output: dict[str, Any] = {"resumed": True, "completed_by": "resume_workflow_wait"}
        if resolved_event is not None:
            output["event"] = resolved_event
            output["status"] = "event_received"

        step_results = state.setdefault("step_results", {})
        step_results[step_id] = {
            "output": output,
            "status": "completed",
            "completed_by": "resume_workflow_wait",
        }
        state["steps_completed"] = len(step_results)
        state["status"] = "running"
        state.pop("waiting_step_id", None)

        await store.save(
            state,
            actor="celery.resume_workflow_wait",
            step_id=step_id,
            idempotency_key=f"resume_workflow_wait:{run_id}:{step_id}",
            metadata={"task": "resume_workflow_wait"},
        )

        log.info("workflow_wait_resumed")
        engine_result = await _drive_engine_and_sync(store, run_id, step_id, log)
        return {
            "status": "resumed",
            "run_id": run_id,
            "step_id": step_id,
            "engine_status": engine_result.get("status"),
        }
    finally:
        await store.close()


@app.task(name="resume_workflow_wait", **_task_retry_options())
def resume_workflow_wait(
    self,
    run_id: str,
    step_id: str,
    event_data: dict[str, Any] | None = None,
) -> dict:
    """Resume a workflow paused at a wait_delay or wait_for_event step."""
    try:
        result = run_async(_resume_workflow_wait_async(run_id, step_id, event_data=event_data))
    # enterprise-gate: broad-except-ok reason=celery-boundary-logs-then-reraises-for-autoretry
    except Exception as exc:  # noqa: BLE001 - re-raised so Celery autoretry runs.
        logger.error(
            "resume_workflow_wait_failed",
            run_id=run_id,
            step_id=step_id,
            error=str(exc),
        )
        raise
    if result.get("status") == "retry":
        raise self.retry(countdown=_CHECKPOINT_RETRY_COUNTDOWN_SECONDS, max_retries=_CHECKPOINT_RETRY_MAX)
    if result.get("status") in {"resumed", "noop"}:
        _best_effort_clean_event_wait_keys(run_id, step_id)
    return result


async def _timeout_workflow_event_async(run_id: str, step_id: str) -> dict:
    log = logger.bind(run_id=run_id, step_id=step_id)
    event_wait_store = _event_wait_store()
    await event_wait_store.init()
    event_wait_record = None
    try:
        event_wait_record = await event_wait_store.mark_timed_out(
            engine_run_id=run_id,
            step_id=step_id,
        )
    finally:
        await event_wait_store.close()

    if event_wait_record and event_wait_record.status in {"matched", "cancelled", "expired"}:
        log.info("event_wait_no_longer_waiting", listener_status=event_wait_record.status)
        return {"status": "noop", "reason": f"listener is {event_wait_record.status}"}

    state_store = _state_store()
    await state_store.init()
    try:
        state = await state_store.load(run_id)
        if not state:
            log.warning("workflow_state_not_found")
            return {"status": "error", "reason": "workflow_state_not_found"}

        step_results = state.get("step_results", {})
        if step_id in step_results:
            log.info("event_already_received_before_timeout")
            return {"status": "already_completed"}

        if state.get("status") == "running" and not state.get("waiting_step_id"):
            log.info("workflow_event_checkpoint_pending")
            return {"status": "retry", "reason": "waiting checkpoint not yet persisted"}

        if state.get("waiting_step_id") != step_id:
            log.info("step_no_longer_waiting")
            return {"status": "noop"}

        step_results[step_id] = {
            "status": "timed_out",
            "output": {},
            "completed_by": "timeout_workflow_event",
        }
        state["step_results"] = step_results
        state["steps_completed"] = len(step_results)
        state["status"] = "running"
        state.pop("waiting_step_id", None)

        await state_store.save(
            state,
            actor="celery.timeout_workflow_event",
            step_id=step_id,
            idempotency_key=f"timeout_workflow_event:{run_id}:{step_id}",
            metadata={"task": "timeout_workflow_event"},
        )

        log.info("workflow_event_timed_out")
        engine_result = await _drive_engine_and_sync(state_store, run_id, step_id, log)
        return {
            "status": "timed_out",
            "run_id": run_id,
            "step_id": step_id,
            "engine_status": engine_result.get("status"),
        }
    finally:
        await state_store.close()


async def _resume_halted_workflow_async(run_id: str) -> dict:
    log = logger.bind(run_id=run_id)
    store = _state_store()
    await store.init()
    try:
        state = await store.load(run_id)
        if not state:
            log.warning("workflow_state_not_found")
            return {"status": "error", "reason": "workflow_state_not_found"}
        if state.get("status") != "running":
            return {"status": "noop", "reason": f"run_status_{state.get('status')}"}
        result = await _drive_engine_and_sync(store, run_id, "operator_halt", log)
        tenant_id, workflow_run_id = _run_identity(state)
        if result.get("halted"):
            log.info("workflow_still_halted_by_operator_override")
            if tenant_id is not None and workflow_run_id is not None:
                await _record_halt_retry_best_effort(tenant_id, workflow_run_id, run_id, log)
            return {"status": "halted"}
        if tenant_id is not None and workflow_run_id is not None:
            await _clear_halt_retry_best_effort(tenant_id, workflow_run_id, log)
        return {"status": "resumed", "run_status": result.get("status")}
    finally:
        await store.close()


def _run_identity(state: dict) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    try:
        tenant_id = uuid.UUID(str(state.get("tenant_id"))) if state.get("tenant_id") else None
        workflow_run_id = uuid.UUID(str(state.get("workflow_run_id"))) if state.get("workflow_run_id") else None
    except ValueError:
        return None, None
    return tenant_id, workflow_run_id


async def _record_halt_retry_best_effort(
    tenant_id: uuid.UUID, workflow_run_id: uuid.UUID, run_id: str, log: Any
) -> None:
    from workflows.run_sync import record_halt_retry

    try:
        await record_halt_retry(tenant_id, workflow_run_id, run_id, owner="queue")
    # enterprise-gate: broad-except-ok reason=heartbeat-write-failure-degrades-to-a-stale-record-the-sweep-requeues
    except Exception as exc:
        log.warning("workflow_halt_retry_heartbeat_failed", error_type=type(exc).__name__)


async def _clear_halt_retry_best_effort(tenant_id: uuid.UUID, workflow_run_id: uuid.UUID, log: Any) -> None:
    from workflows.run_sync import clear_halt_retry

    try:
        await clear_halt_retry(tenant_id, workflow_run_id)
    # enterprise-gate: broad-except-ok reason=cleanup-failure-degrades-to-a-stale-record-ignored-once-the-run-moved-on
    except Exception as exc:
        log.warning("workflow_halt_retry_clear_failed", error_type=type(exc).__name__)


def _parse_heartbeat(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


async def _recover_halted_workflows_async() -> dict:
    """Re-queue every running run whose pending halt retry nobody is heartbeating for."""
    from sqlalchemy import select, text

    from core.config import settings
    from core.database import async_session_factory, get_tenant_session
    from core.models.tenant import Tenant
    from core.models.workflow import WorkflowRun
    from workflows.run_sync import HALT_RETRY_KEY, record_halt_retry

    stale_after = timedelta(seconds=3 * max(1, int(settings.operator_halt_retry_seconds)))
    now = datetime.now(UTC)
    # workflow_runs is tenant-scoped under row-level security: enumerate the
    # tenant catalogue, then read each tenant through its own session.
    async with async_session_factory() as session:
        await session.execute(text("SET LOCAL row_security = off"))
        tenant_ids = list((await session.scalars(select(Tenant.id).where(Tenant.deleted_at.is_(None)))).all())
    recovered: list[str] = []
    for tenant_id in tenant_ids:
        async with get_tenant_session(tenant_id) as session:
            runs = (
                await session.scalars(
                    select(WorkflowRun).where(WorkflowRun.tenant_id == tenant_id, WorkflowRun.status == "running")
                )
            ).all()
            candidates = [(run.id, (run.context or {}).get(HALT_RETRY_KEY)) for run in runs]
        for run_id, marker in candidates:
            if not isinstance(marker, dict) or not marker.get("engine_run_id"):
                continue
            heartbeat = _parse_heartbeat(marker.get("heartbeat"))
            if heartbeat is not None and now - heartbeat < stale_after:
                continue  # whoever holds the retry is alive
            resume_halted_workflow.delay(str(marker["engine_run_id"]))
            await record_halt_retry(tenant_id, run_id, str(marker["engine_run_id"]), owner="queue")
            recovered.append(str(run_id))
    if recovered:
        logger.warning("workflow_halt_retries_recovered", runs=recovered)
    return {"status": "ok", "recovered": recovered}


@app.task(name="core.tasks.workflow_tasks.recover_halted_workflows")
def recover_halted_workflows() -> dict:
    """Beat sweep: re-queue halted runs whose retrying process went away (broker outage, then a restart).

    A no-op unless ``AGENTICORG_OPERATOR_HALT_RECOVERY_SWEEP_ENABLED`` is true.
    """
    from core.config import settings

    if not settings.operator_halt_recovery_sweep_enabled:
        return {"status": "disabled"}
    return run_async(_recover_halted_workflows_async())


def _halt_retry_countdown() -> int:
    from core.config import settings

    return max(1, int(settings.operator_halt_retry_seconds))


@app.task(name="resume_halted_workflow", max_retries=None, **_task_retry_options())
def resume_halted_workflow(self, run_id: str) -> dict:
    """Re-drive a workflow halted by an operator override until it is released or the run is cancelled.

    The hold lives in the queue, not in the API process: the run's durable
    status stays ``running`` and this task retries on a fixed countdown
    (``operator_halt_retry_seconds``) for as long as the override is active,
    so a restart of the API process cannot strand the run.
    """
    try:
        result = run_async(_resume_halted_workflow_async(run_id))
    # enterprise-gate: broad-except-ok reason=celery-boundary-logs-then-reraises-for-autoretry
    except Exception as exc:  # noqa: BLE001 - re-raised so Celery autoretry runs.
        logger.error("resume_halted_workflow_failed", run_id=run_id, error=str(exc))
        raise
    if result.get("status") == "halted":
        if self.request.is_eager:
            # Eager (test) mode would re-run this body synchronously forever.
            return {**result, "retry": "skipped_eager"}
        raise self.retry(countdown=_halt_retry_countdown(), max_retries=None)
    return result


@app.task(name="timeout_workflow_event", **_task_retry_options())
def timeout_workflow_event(self, run_id: str, step_id: str) -> dict:
    """Mark an event wait as timed_out and let the engine continue later."""
    try:
        result = run_async(_timeout_workflow_event_async(run_id, step_id))
    # enterprise-gate: broad-except-ok reason=celery-boundary-logs-then-reraises-for-autoretry
    except Exception as exc:  # noqa: BLE001 - re-raised so Celery autoretry runs.
        logger.error(
            "timeout_workflow_event_failed",
            run_id=run_id,
            step_id=step_id,
            error=str(exc),
        )
        raise
    if result.get("status") == "retry":
        raise self.retry(countdown=_CHECKPOINT_RETRY_COUNTDOWN_SECONDS, max_retries=_CHECKPOINT_RETRY_MAX)
    if result.get("status") in {"timed_out", "already_completed", "noop"}:
        _best_effort_clean_event_wait_keys(run_id, step_id)
    return result


async def _timeout_workflow_hitl_async(run_id: str, step_id: str) -> dict:
    """Enforce the HITL deadline for ``step_id`` of engine run ``run_id``.

    If the run is still waiting on this step:

    * with an ``approval_timeout_policy`` whose outcome is ``auto_escalate``
      (see ``core.marketing.approval_timeouts``) the step is escalated once —
      the pending HITL rows are reassigned to ``escalation_role``, the
      deadline is extended by the policy SLA and a new timeout is queued;
    * otherwise the step becomes ``timed_out``, the run fails with
      ``error.code=hitl_timeout``, the HITL rows flip to ``expired`` and the
      DB run is synced.
    """
    from datetime import UTC, datetime, timedelta

    from workflows.run_sync import (
        expire_pending_hitl_items,
        schedule_hitl_timeout,
        sync_engine_state_to_workflow_run,
    )

    log = logger.bind(run_id=run_id, step_id=step_id)
    store = _state_store()
    await store.init()
    try:
        state = await store.load(run_id)
        if not state:
            log.warning("workflow_state_not_found")
            return {"status": "error", "reason": "workflow_state_not_found"}
        if state.get("status") != "waiting_hitl" or state.get("waiting_step_id") != step_id:
            log.info("hitl_step_no_longer_waiting", status=state.get("status"))
            return {"status": "noop", "reason": f"current status is {state.get('status')}"}

        step_results = state.setdefault("step_results", {})
        step_result = step_results.get(step_id) or {}
        output = dict(step_result.get("output") or {}) if isinstance(step_result.get("output"), dict) else {}
        now = datetime.now(UTC)

        tenant_id = state.get("tenant_id")
        workflow_run_id = state.get("workflow_run_id")
        tenant_uuid = workflow_run_uuid = None
        if tenant_id and workflow_run_id:
            import uuid

            tenant_uuid = uuid.UUID(str(tenant_id))
            workflow_run_uuid = uuid.UUID(str(workflow_run_id))

        policy = output.get("approval_timeout_policy")
        escalation_role = str(policy.get("escalation_role") or "") if isinstance(policy, dict) else ""
        if (
            isinstance(policy, dict)
            and policy.get("timeout_outcome") == "auto_escalate"
            and escalation_role
            and not output.get("hitl_escalated")
        ):
            sla_hours = float(policy.get("default_sla_hours") or output.get("timeout_hours") or 4)
            new_expires_at = now + timedelta(hours=sla_hours)
            output.update(
                {
                    "hitl_escalated": True,
                    "hitl_escalated_at": now.isoformat(),
                    "assignee_role": escalation_role,
                    "escalated_from_role": step_result.get("output", {}).get("assignee_role"),
                }
            )
            step_results[step_id] = {**step_result, "output": output}
            await store.save(
                state,
                actor="celery.timeout_workflow_hitl",
                step_id=step_id,
                idempotency_key=f"timeout_workflow_hitl:escalate:{run_id}:{step_id}",
                metadata={"task": "timeout_workflow_hitl", "event": "hitl_escalated"},
            )
            if tenant_uuid and workflow_run_uuid:
                await expire_pending_hitl_items(
                    tenant_id=tenant_uuid,
                    workflow_run_id=workflow_run_uuid,
                    step_id=step_id,
                    new_status="pending",
                    assignee_role=escalation_role,
                    expires_at=new_expires_at,
                )
            schedule_hitl_timeout(run_id, step_id, new_expires_at)
            log.info("workflow_hitl_escalated", escalation_role=escalation_role)
            return {
                "status": "escalated",
                "run_id": run_id,
                "step_id": step_id,
                "escalation_role": escalation_role,
                "expires_at": new_expires_at.isoformat(),
            }

        error = {
            "code": "hitl_timeout",
            "message": f"Step '{step_id}' timed out waiting for a human decision",
        }
        step_results[step_id] = {
            **step_result,
            "status": "timed_out",
            "error": error,
            "completed_by": "timeout_workflow_hitl",
        }
        state["steps_completed"] = len(step_results)
        state["status"] = "failed"
        state["error"] = error
        state["completed_at"] = now.isoformat()
        state.pop("waiting_step_id", None)
        await store.save(
            state,
            actor="celery.timeout_workflow_hitl",
            step_id=step_id,
            idempotency_key=f"timeout_workflow_hitl:{run_id}:{step_id}",
            metadata={"task": "timeout_workflow_hitl", "event": "hitl_timed_out"},
        )
        log.info("workflow_hitl_timed_out")

        if tenant_uuid and workflow_run_uuid:
            await expire_pending_hitl_items(
                tenant_id=tenant_uuid,
                workflow_run_id=workflow_run_uuid,
                step_id=step_id,
            )
            await sync_engine_state_to_workflow_run(
                tenant_id=tenant_uuid,
                workflow_run_id=workflow_run_uuid,
                engine_run_id=run_id,
                state=state,
            )
        else:
            log.warning("workflow_run_sync_skipped_missing_context")
        return {"status": "timed_out", "run_id": run_id, "step_id": step_id}
    finally:
        await store.close()


@app.task(name="timeout_workflow_hitl", **_task_retry_options())
def timeout_workflow_hitl(self, run_id: str, step_id: str) -> dict:
    """Fail (or escalate) a workflow whose HITL step passed its deadline."""
    try:
        return run_async(_timeout_workflow_hitl_async(run_id, step_id))
    # enterprise-gate: broad-except-ok reason=celery-boundary-logs-then-reraises-for-autoretry
    except Exception as exc:  # noqa: BLE001 - re-raised so Celery autoretry runs.
        logger.error(
            "timeout_workflow_hitl_failed",
            run_id=run_id,
            step_id=step_id,
            error=str(exc),
        )
        raise


@app.task(name="core.tasks.workflow_tasks.execute_workflow_run", **_task_retry_options())
def execute_workflow_run(
    self,
    tenant_id: str,
    run_id: str,
    definition: dict[str, Any],
    trigger_payload: dict[str, Any],
    caller_marker: dict[str, Any] | None = None,
    workflow_id: str | None = None,
) -> dict[str, Any]:
    """Durably drive a started workflow run inside a Celery worker."""
    from api.v1.workflows import _execute_workflow_bg
    from auth.caller_grant_envelope import load_workflow_caller_grant
    from auth.run_grants import NO_CALLER

    tid_uuid = uuid.UUID(tenant_id)
    run_uuid = uuid.UUID(run_id)

    async def _run() -> None:
        caller = (
            await load_workflow_caller_grant(tid_uuid, run_uuid, caller_marker)
            if isinstance(caller_marker, dict)
            else NO_CALLER
        )
        await _execute_workflow_bg(
            tid_uuid,
            run_uuid,
            definition,
            trigger_payload,
            caller,
            workflow_id=workflow_id,
        )

    try:
        run_async(_run())
        return {"status": "completed", "run_id": run_id}
    # enterprise-gate: broad-except-ok reason=celery-boundary-logs-then-reraises-for-autoretry
    except Exception as exc:  # noqa: BLE001 - re-raised so Celery autoretry runs.
        logger.error("execute_workflow_run_task_failed", run_id=run_id, error=str(exc))
        raise


@app.task(name="core.tasks.workflow_tasks.resume_workflow_after_hitl", **_task_retry_options())
def resume_workflow_after_hitl(
    self,
    tenant_id: str,
    workflow_run_id: str,
    decision: dict[str, Any],
    engine_run_id: str | None = None,
) -> dict[str, Any]:
    """Durably resume a workflow paused on HITL inside a Celery worker."""
    from api.v1.approvals import _resume_workflow_bg

    try:
        run_async(
            _resume_workflow_bg(
                uuid.UUID(tenant_id),
                uuid.UUID(workflow_run_id),
                decision,
                engine_run_id,
            )
        )
        return {"status": "resumed", "workflow_run_id": workflow_run_id}
    # enterprise-gate: broad-except-ok reason=celery-boundary-logs-then-reraises-for-autoretry
    except Exception as exc:  # noqa: BLE001 - re-raised so Celery autoretry runs.
        logger.error(
            "resume_workflow_after_hitl_task_failed",
            workflow_run_id=workflow_run_id,
            error=str(exc),
        )
        raise


@app.task(name="core.tasks.workflow_tasks.resume_approved_agent", **_task_retry_options())
def resume_approved_agent(self, tenant_id: str, hitl_id: str) -> dict[str, Any]:
    """Durably resume a paused standalone agent run after approval."""
    from core.approvals.agent_run_resume import resume_approved_agent_run

    try:
        run_async(resume_approved_agent_run(uuid.UUID(tenant_id), uuid.UUID(hitl_id)))
        return {"status": "resumed", "hitl_id": hitl_id}
    # enterprise-gate: broad-except-ok reason=celery-boundary-logs-then-reraises-for-autoretry
    except Exception as exc:  # noqa: BLE001 - re-raised so Celery autoretry runs.
        logger.error("resume_approved_agent_task_failed", hitl_id=hitl_id, error=str(exc))
        raise


@app.task(name="core.tasks.workflow_tasks.investigate_governed_case", **_task_retry_options())
def investigate_governed_case(
    self,
    tenant_id: str,
    case_ref: str,
    actor: str | None = None,
) -> dict[str, Any]:
    """Durably run a governed case investigation inside a Celery worker."""
    from core.cases.grant_authorizer import case_authorizer
    from core.cases.runtime import CaseRuntime, investigate_case
    from core.cases.states import CaseError

    async def _run() -> dict[str, Any]:
        try:
            await investigate_case(
                tenant_id,
                case_ref,
                runtime=CaseRuntime(authorizer_factory=case_authorizer),
                actor=actor,
            )
            return {"status": "completed", "case_ref": case_ref}
        except CaseError as exc:
            logger.warning("governed_case_investigation_refused", case_ref=case_ref, reason=exc.reason)
            return {"status": "refused", "case_ref": case_ref, "reason": exc.reason}

    try:
        return run_async(_run())
    # enterprise-gate: broad-except-ok reason=celery-boundary-logs-then-reraises-for-autoretry
    except Exception as exc:  # noqa: BLE001 - re-raised so Celery autoretry runs.
        logger.error("investigate_governed_case_task_failed", case_ref=case_ref, error=str(exc))
        raise


@app.task(
    name="core.tasks.workflow_tasks.analyze_approval_feedback",
    soft_time_limit=120,
    time_limit=180,
)
def analyze_approval_feedback(agent_id: str, tenant_id: str) -> dict[str, Any]:
    """Durably run post-approval shadow feedback analysis inside a Celery worker."""
    from core.feedback.analyzer import analyze_and_apply_feedback

    async def _run() -> dict[str, Any]:
        await analyze_and_apply_feedback(agent_id, tenant_id)
        return {"status": "completed", "agent_id": agent_id}

    return run_async(_run())


async def dispatch_durable_or_fallback(
    *,
    background_tasks: Any,
    celery_task: Any,
    celery_args: tuple[Any, ...],
    fallback_fn: Any,
    fallback_args: tuple[Any, ...],
    fallback_kwargs: dict[str, Any] | None = None,
    task_label: str,
) -> bool:
    """Enqueue onto Celery when AGENTICORG_DURABLE_WORKFLOW_DISPATCH_ENABLED is on.

    Returns True when published to Celery, False when routed to FastAPI
    BackgroundTasks (flag off or broker unavailable).
    """
    import asyncio

    from core.config import settings

    if settings.durable_workflow_dispatch_enabled:
        try:
            await asyncio.to_thread(celery_task.delay, *celery_args)
            return True
        # enterprise-gate: broad-except-ok reason=broker-outage-falls-back-to-background-task-after-db-commit
        except Exception as exc:  # noqa: BLE001 - preserve already-committed run on broker hiccup.
            logger.error(
                "durable_workflow_dispatch_broker_fallback",
                task=task_label,
                error=str(exc),
            )
    background_tasks.add_task(fallback_fn, *fallback_args, **(fallback_kwargs or {}))
    return False

