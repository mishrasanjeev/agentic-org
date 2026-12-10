"""RPA Schedule API — CRUD + run-now + list available scripts.

Exposes tenant-scheduled RPA runs on top of the generic registry in
``rpa/scripts/_registry.py``. Mirrors the shape of /report-schedules
(validators, tenant isolation, cron discipline) so operators can use
it the same way.

Contract:
- Only tenant admins can create / update / delete schedules because
  some RPA scripts are ``admin_only`` (SSRF-capable) and admin-gating
  at the router level is the simpler control.
- ``cron_expression`` supports presets (daily/weekly/monthly/...) and
  full 5-field crons, mirroring the report-schedules validator.
- ``next_run_at`` is computed at write time using croniter when
  available, falling back to a coarse "now + 1 day" so the UI has a
  value to display.
"""

from __future__ import annotations

import asyncio
import re
import uuid as _uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from api.deps import get_current_tenant, require_tenant_admin
from api.route_metadata import route_meta
from core.database import get_tenant_session
from core.models.rpa_schedule import RPASchedule

logger = structlog.get_logger()

# Admin gate at the router level — all endpoints below require admin.
# The generic RPA executor has an ``admin_only`` flag per-script too,
# but schedule creation is a privileged configuration op regardless.
router = APIRouter(prefix="/rpa-schedules", tags=["RPA"], dependencies=[require_tenant_admin])

_CRON_PRESETS = {
    "every_5_minutes",
    "every_15_minutes",
    "hourly",
    "daily",
    "weekly",
    "monthly",
}
_CRON_FIELD_RE = re.compile(r"^[\d*/,\-]+$")
_SENSITIVE_PARAM_NAMES = frozenset(
    {
        "password",
        "passcode",
        "secret",
        "token",
        "api_key",
        "auth_token",
        "credential",
        "credentials",
    }
)


def _is_sensitive_param_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    return normalized in _SENSITIVE_PARAM_NAMES or any(
        normalized.endswith(f"_{suffix}")
        for suffix in _SENSITIVE_PARAM_NAMES
    )


def _find_inline_secret(value: Any, path: str = "") -> str | None:
    """Return the first plaintext-secret path in a schedule payload."""
    if isinstance(value, dict):
        for key, child in value.items():
            key_text = str(key)
            child_path = f"{path}.{key_text}" if path else key_text
            is_reference = key_text.lower().endswith(("_ref", "_reference"))
            if (
                not is_reference
                and _is_sensitive_param_key(key_text)
                and child not in (None, "", {}, [])
            ):
                return child_path
            nested = _find_inline_secret(child, child_path)
            if nested:
                return nested
    elif isinstance(value, list):
        for index, child in enumerate(value):
            nested = _find_inline_secret(child, f"{path}[{index}]")
            if nested:
                return nested
    return None


def _reject_inline_schedule_secrets(params: dict[str, Any], config: dict[str, Any]) -> None:
    secret_path = _find_inline_secret({"params": params, "config": config})
    if secret_path:
        raise ValueError(
            f"plaintext secret-like value at {secret_path}; scheduled secret inputs "
            "are disabled until a vault-backed credential resolver is configured"
        )


def _redact_sensitive_values(value: Any) -> Any:
    """Redact legacy secret-like fields before returning schedule data."""
    if isinstance(value, dict):
        output: dict[str, Any] = {}
        for key, child in value.items():
            key_text = str(key)
            if _is_sensitive_param_key(key_text) and not key_text.lower().endswith(
                ("_ref", "_reference")
            ):
                output[key_text] = "***" if child not in (None, "", {}, []) else child
            else:
                output[key_text] = _redact_sensitive_values(child)
        return output
    if isinstance(value, list):
        return [_redact_sensitive_values(child) for child in value]
    return value


def _is_valid_cron(expr: str) -> bool:
    expr = expr.strip()
    if expr in _CRON_PRESETS:
        return True
    try:
        from croniter import croniter  # type: ignore[import-untyped]

        return croniter.is_valid(expr)
    except ImportError:
        pass
    parts = expr.split()
    if len(parts) != 5:
        return False
    return all(_CRON_FIELD_RE.match(p) for p in parts)


def _compute_next_run(cron_expression: str) -> datetime:
    now = datetime.now(UTC)
    presets = {
        "every_5_minutes": timedelta(minutes=5),
        "every_15_minutes": timedelta(minutes=15),
        "hourly": timedelta(hours=1),
        "daily": timedelta(days=1),
        "weekly": timedelta(weeks=1),
        "monthly": timedelta(days=30),
    }
    if cron_expression in presets:
        return now + presets[cron_expression]
    try:
        from croniter import croniter  # type: ignore[import-untyped]

        return croniter(cron_expression, now).get_next(datetime)
    except (ImportError, ValueError, KeyError):
        return now + timedelta(days=1)


# ── Schemas ──────────────────────────────────────────────────────────


class RPAScheduleCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    script_key: str = Field(..., min_length=1, max_length=100)
    cron_expression: str = Field("daily", max_length=100)
    enabled: bool = True
    company_id: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("cron_expression")
    @classmethod
    def _validate_cron(cls, v: str) -> str:
        v = (v or "").strip()
        if not _is_valid_cron(v):
            raise ValueError(
                "cron_expression must be a preset "
                f"({', '.join(sorted(_CRON_PRESETS))}) or a valid "
                "5-field cron expression"
            )
        return v

    @field_validator("script_key")
    @classmethod
    def _validate_script_key(cls, v: str) -> str:
        v = v.strip()
        from rpa.scripts._registry import discover_scripts

        available = set(discover_scripts().keys())
        if v not in available:
            raise ValueError(
                f"unknown RPA script {v!r}. Available: "
                f"{sorted(available)}"
            )
        return v

    @model_validator(mode="after")
    def _reject_plaintext_secrets(self) -> RPAScheduleCreate:
        _reject_inline_schedule_secrets(self.params, self.config)
        return self


class RPAScheduleUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=255)
    cron_expression: str | None = Field(None, max_length=100)
    enabled: bool | None = None
    params: dict[str, Any] | None = None
    config: dict[str, Any] | None = None
    company_id: str | None = None

    @field_validator("cron_expression")
    @classmethod
    def _validate_cron(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not _is_valid_cron(v):
            raise ValueError(
                "cron_expression must be a preset or a valid 5-field "
                "cron expression"
            )
        return v

    @model_validator(mode="after")
    def _reject_plaintext_secrets(self) -> RPAScheduleUpdate:
        _reject_inline_schedule_secrets(self.params or {}, self.config or {})
        return self


class RPAScheduleOut(BaseModel):
    id: str
    name: str
    script_key: str
    cron_expression: str
    enabled: bool
    company_id: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    last_run_at: str | None = None
    next_run_at: str | None = None
    last_run_status: str | None = None
    last_run_chunks_published: int | None = None
    last_run_chunks_rejected: int | None = None
    last_quality_avg: float | None = None
    created_at: str | None = None
    updated_at: str | None = None


def _to_out(row: RPASchedule) -> RPAScheduleOut:
    return RPAScheduleOut(
        id=str(row.id),
        name=row.name,
        script_key=row.script_key,
        cron_expression=row.cron_expression,
        enabled=row.enabled,
        company_id=str(row.company_id) if row.company_id else None,
        params=_redact_sensitive_values(row.params or {}),
        config=_redact_sensitive_values(row.config or {}),
        last_run_at=row.last_run_at.isoformat() if row.last_run_at else None,
        next_run_at=row.next_run_at.isoformat() if row.next_run_at else None,
        last_run_status=row.last_run_status,
        last_run_chunks_published=row.last_run_chunks_published,
        last_run_chunks_rejected=row.last_run_chunks_rejected,
        last_quality_avg=float(row.last_quality_avg) if row.last_quality_avg is not None else None,
        created_at=row.created_at.isoformat() if row.created_at else None,
        updated_at=row.updated_at.isoformat() if row.updated_at else None,
    )


# ── Registry probe ───────────────────────────────────────────────────


@router.get("/registry")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="rpa_schedules.registry.sensitive.list",
    rate_limit="security-admin-read",
    idempotency="read-only",
    audit_event="rpa_schedules.registry.list",
)
async def list_registry_scripts(
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Return every RPA script the platform can schedule.

    Output shape matches the RPAScheduleCreate validator's expectations
    (same ``script_key`` strings). Lets the UI build a dropdown without
    having to hardcode a list.
    """
    del tenant_id  # admin-gated at the router level; no tenant data here
    from rpa.scripts._registry import discover_scripts

    items = [
        {
            "script_key": key,
            "name": meta.get("name"),
            "description": meta.get("description"),
            "category": meta.get("category"),
            "params_schema": meta.get("params_schema", {}),
            "estimated_duration_s": meta.get("estimated_duration_s"),
            "target_quality": meta.get("target_quality"),
            "admin_only": meta.get("admin_only", False),
            "produces_chunks": meta.get("produces_chunks", False),
        }
        for key, meta in sorted(discover_scripts().items())
    ]
    return {"items": items, "total": len(items)}


# ── CRUD ─────────────────────────────────────────────────────────────


@router.get("", response_model=list[RPAScheduleOut])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="rpa_schedules.sensitive.list",
    rate_limit="security-admin-read",
    idempotency="read-only",
    audit_event="rpa_schedules.list",
)
async def list_schedules(
    company_id: str | None = None,
    tenant_id: str = Depends(get_current_tenant),
) -> list[RPAScheduleOut]:
    tid = _uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        query = select(RPASchedule).where(RPASchedule.tenant_id == tid)
        if company_id:
            try:
                cid = _uuid.UUID(company_id)
            except ValueError as exc:
                raise HTTPException(400, "Invalid company_id format") from exc
            from sqlalchemy import or_

            query = query.where(
                or_(
                    RPASchedule.company_id == cid,
                    RPASchedule.company_id.is_(None),
                )
            )
        query = query.order_by(RPASchedule.created_at.desc())
        result = await session.execute(query)
        rows = result.scalars().all()
    return [_to_out(r) for r in rows]


@router.post("", response_model=RPAScheduleOut, status_code=status.HTTP_201_CREATED)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="rpa_schedules.write",
    rate_limit="security-admin-write",
    idempotency="not-idempotent-new-schedule-created",
    audit_event="rpa_schedules.create",
)
async def create_schedule(
    body: RPAScheduleCreate,
    tenant_id: str = Depends(get_current_tenant),
) -> RPAScheduleOut:
    tid = _uuid.UUID(tenant_id)
    company_uuid: _uuid.UUID | None = None
    if body.company_id:
        try:
            company_uuid = _uuid.UUID(body.company_id)
        except ValueError as exc:
            raise HTTPException(400, "Invalid company_id format") from exc

    try:
        next_run = _compute_next_run(body.cron_expression) if body.enabled else None
    except (TypeError, ValueError):
        next_run = None

    row = RPASchedule(
        id=_uuid.uuid4(),
        tenant_id=tid,
        company_id=company_uuid,
        name=body.name.strip(),
        script_key=body.script_key.strip(),
        cron_expression=body.cron_expression,
        enabled=body.enabled,
        params=body.params or {},
        config=body.config or {},
        next_run_at=next_run,
    )
    async with get_tenant_session(tid) as session:
        session.add(row)
        try:
            await session.flush()
        except IntegrityError as exc:
            logger.warning("rpa_schedule_create_failed", error=str(exc))
            raise HTTPException(
                409,
                f"Schedule with name {row.name!r} already exists for this tenant",
            ) from exc
        except SQLAlchemyError as exc:
            logger.warning("rpa_schedule_create_failed", error=str(exc))
            raise HTTPException(
                503,
                "Could not persist RPA schedule. Try again later.",
            ) from exc
    return _to_out(row)


@router.get("/{schedule_id}", response_model=RPAScheduleOut)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="rpa_schedules.sensitive.read",
    rate_limit="security-admin-read",
    idempotency="read-only",
    audit_event="rpa_schedules.get",
)
async def get_schedule(
    schedule_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> RPAScheduleOut:
    tid = _uuid.UUID(tenant_id)
    try:
        sid = _uuid.UUID(schedule_id)
    except ValueError as exc:
        raise HTTPException(400, "Invalid schedule_id format") from exc

    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(RPASchedule).where(
                RPASchedule.id == sid,
                RPASchedule.tenant_id == tid,
            )
        )
        row = result.scalar_one_or_none()
    if not row:
        raise HTTPException(404, "Schedule not found")
    return _to_out(row)


@router.patch("/{schedule_id}", response_model=RPAScheduleOut)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="rpa_schedules.write",
    rate_limit="security-admin-write",
    idempotency="idempotent-partial-update-by-schedule-id",
    audit_event="rpa_schedules.update",
)
async def update_schedule(
    schedule_id: str,
    body: RPAScheduleUpdate,
    tenant_id: str = Depends(get_current_tenant),
) -> RPAScheduleOut:
    tid = _uuid.UUID(tenant_id)
    try:
        sid = _uuid.UUID(schedule_id)
    except ValueError as exc:
        raise HTTPException(400, "Invalid schedule_id format") from exc

    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(RPASchedule).where(
                RPASchedule.id == sid,
                RPASchedule.tenant_id == tid,
            )
        )
        row = result.scalar_one_or_none()
        if not row:
            raise HTTPException(404, "Schedule not found")

        if body.name is not None:
            row.name = body.name.strip()
        if body.cron_expression is not None:
            row.cron_expression = body.cron_expression
            # Recompute next_run_at on cron change
            if row.enabled:
                row.next_run_at = _compute_next_run(row.cron_expression)
        if body.enabled is not None:
            row.enabled = body.enabled
            row.next_run_at = (
                _compute_next_run(row.cron_expression) if body.enabled else None
            )
        if body.params is not None:
            row.params = body.params
        if body.config is not None:
            row.config = body.config
        if body.company_id is not None:
            try:
                row.company_id = _uuid.UUID(body.company_id) if body.company_id else None
            except ValueError as exc:
                raise HTTPException(400, "Invalid company_id format") from exc
        await session.flush()
    return _to_out(row)


@router.delete("/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="rpa_schedules.write",
    rate_limit="security-admin-write",
    idempotency="idempotent-delete-by-schedule-id",
    audit_event="rpa_schedules.delete",
)
async def delete_schedule(
    schedule_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> None:
    tid = _uuid.UUID(tenant_id)
    try:
        sid = _uuid.UUID(schedule_id)
    except ValueError as exc:
        raise HTTPException(400, "Invalid schedule_id format") from exc

    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(RPASchedule).where(
                RPASchedule.id == sid,
                RPASchedule.tenant_id == tid,
            )
        )
        row = result.scalar_one_or_none()
        if not row:
            raise HTTPException(404, "Schedule not found")
        await session.delete(row)


@router.post("/{schedule_id}/run-now")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="rpa_schedules.external_action.run",
    rate_limit="manual-rpa-trigger",
    idempotency="not-idempotent-enqueues-rpa-execution",
    audit_event="rpa_schedules.run_now",
)
async def run_schedule_now(
    schedule_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Queue an immediate execution of the schedule.

    Delegates to ``core.tasks.rpa_tasks.run_rpa_schedule`` via Celery so
    the HTTP response is cheap and the run can take minutes without
    blocking the API pod.
    """
    tid = _uuid.UUID(tenant_id)
    try:
        sid = _uuid.UUID(schedule_id)
    except ValueError as exc:
        raise HTTPException(400, "Invalid schedule_id format") from exc

    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(RPASchedule).where(
                RPASchedule.id == sid,
                RPASchedule.tenant_id == tid,
            )
        )
        row = result.scalar_one_or_none()
        if not row:
            raise HTTPException(404, "Schedule not found")

    try:
        from core.tasks.rpa_tasks import run_rpa_schedule

        async_result = await asyncio.to_thread(run_rpa_schedule.delay, str(row.tenant_id), str(row.id))
        task_id = getattr(async_result, "id", None)
    # enterprise-gate: broad-except-ok reason=rpa-schedule-enqueue-failure-returns-retryable-503
    except Exception as exc:
        logger.warning("rpa_schedule_enqueue_failed", error=str(exc))
        raise HTTPException(
            503,
            "Could not enqueue RPA run — worker queue is unavailable. "
            "Try again after the Celery worker is running.",
        ) from exc

    return {
        "schedule_id": str(row.id),
        "task_id": task_id,
        "queued_at": datetime.now(UTC).isoformat(),
    }


# ── Dispatcher helper (used by the Celery beat task) ─────────────────


async def _all_tenant_ids() -> list[_uuid.UUID]:
    """Enumerate tenants for the cross-tenant beat dispatcher.

    ``rpa_schedules`` is FORCE-RLS protected (v6z16): a raw session with no
    tenant context returns zero rows under a non-BYPASSRLS role, which would
    silently stop every schedule from ever dispatching. Enumerate the
    tenant catalog, then enter each tenant's exact RLS context (same
    pattern as ``core.tasks.token_refresh``).
    """
    from sqlalchemy import text

    from core.database import async_session_factory
    from core.models.tenant import Tenant

    async with async_session_factory() as session:
        # A maintenance role that cannot bypass RLS must fail loudly here
        # rather than enumerate zero tenants.
        await session.execute(text("SET LOCAL row_security = off"))
        return list((await session.scalars(select(Tenant.id))).all())


async def due_schedule_ids(now: datetime | None = None) -> list[tuple[str, str]]:
    """Return ``[(tenant_id, schedule_id), ...]`` for schedules whose
    ``next_run_at`` is in the past and ``enabled`` is true.

    Exposed so ``core.tasks.rpa_tasks.dispatch_due_rpa_schedules`` (a
    Celery beat task) can walk the list without opening a DB session of
    its own. Runs one tenant-bound session per tenant because the table
    is RLS-enforced.
    """
    cutoff = now or datetime.now(UTC)
    pairs: list[tuple[str, str]] = []
    for tenant_id in await _all_tenant_ids():
        async with get_tenant_session(tenant_id) as session:
            result = await session.execute(
                select(RPASchedule.tenant_id, RPASchedule.id).where(
                    RPASchedule.tenant_id == tenant_id,
                    RPASchedule.enabled.is_(True),
                    RPASchedule.next_run_at.is_not(None),
                    RPASchedule.next_run_at <= cutoff,
                )
            )
            pairs.extend((str(tid), str(sid)) for tid, sid in result.all())
    return pairs


async def claim_due_schedule_ids(
    now: datetime | None = None,
    *,
    lease_minutes: int = 15,
) -> list[tuple[str, str]]:
    """Atomically lease due schedules before the dispatcher enqueues them.

    One tenant-bound session per tenant (RLS-enforced table); each
    session commits its lease on exit.
    """
    cutoff = now or datetime.now(UTC)
    lease_until = cutoff + timedelta(minutes=max(1, lease_minutes))
    pairs: list[tuple[str, str]] = []
    for tenant_id in await _all_tenant_ids():
        async with get_tenant_session(tenant_id) as session:
            result = await session.execute(
                update(RPASchedule)
                .where(
                    RPASchedule.tenant_id == tenant_id,
                    RPASchedule.enabled.is_(True),
                    RPASchedule.next_run_at.is_not(None),
                    RPASchedule.next_run_at <= cutoff,
                )
                .values(next_run_at=lease_until)
                .returning(RPASchedule.tenant_id, RPASchedule.id)
            )
            pairs.extend((str(tid), str(sid)) for tid, sid in result.all())
    return pairs
