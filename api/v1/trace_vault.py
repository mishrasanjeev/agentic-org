# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""RBAC-Gated Tenant-KEK Encrypted Trace Payload Vault API (``api/v1/trace_vault.py``).

Provides failed-run diagnostic trace capture and root-cause retrieval under
forced row-level security and tenant-KEK encryption behind
``AGENTICORG_TRACE_PAYLOAD_VAULT_ENABLED``:
- ``POST   /api/v1/traces/vault``
- ``GET    /api/v1/traces/vault/{run_id}``
- ``DELETE /api/v1/traces/vault/{run_id}``
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from api.deps import get_current_tenant, get_current_user, require_tenant_admin
from api.route_metadata import route_meta
from api.v1.agents import _user_uuid_from_claims
from core.config import settings
from core.crypto.tenant_secrets import decrypt_for_tenant, encrypt_for_tenant
from core.database import get_tenant_session
from core.models.trace_payload import TracePayloadVaultRecord

router = APIRouter()


class TraceVaultStoreIn(BaseModel):
    model_config = {"extra": "forbid"}

    run_id: str = Field(..., min_length=1, max_length=64)
    agent_id: str | None = Field(default=None, max_length=64)
    failure_code: str = Field(default="diagnostic", min_length=1, max_length=64)
    payload: dict[str, Any]
    retention_days: int = Field(default=14, ge=1, le=90)


def _ensure_enabled() -> None:
    if not getattr(settings, "trace_payload_vault_enabled", False):
        raise HTTPException(
            404,
            detail={
                "error": "trace_payload_vault_disabled",
                "message": "Trace Payload Vault is off (AGENTICORG_TRACE_PAYLOAD_VAULT_ENABLED=false).",
            },
        )


@router.post("/traces/vault", status_code=201, dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="audit.trace_vault.sensitive.write",
    rate_limit="standard",
    idempotency="append-diagnostic-snapshot",
    audit_event="traces.vault.store",
)
async def store_encrypted_trace_payload(
    body: TraceVaultStoreIn,
    tenant_id: str = Depends(get_current_tenant),
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Encrypt and store a diagnostic failed-run payload under the authenticated tenant's KEK."""
    _ensure_enabled()
    tid = uuid.UUID(tenant_id)
    agent_uuid = uuid.UUID(body.agent_id) if body.agent_id else None
    serialized = json.dumps({"tenant_id": str(tid), "payload": body.payload}, separators=(",", ":"), default=str)
    if len(serialized) > 256_000:
        raise HTTPException(413, detail={"error": "payload_too_large", "message": "Trace payload exceeds 256 KB"})

    ciphertext = await encrypt_for_tenant(serialized, tid)
    now = datetime.now(UTC)
    expires_at = now + timedelta(days=int(body.retention_days))

    async with get_tenant_session(tid) as session:
        row = TracePayloadVaultRecord(
            tenant_id=tid,
            run_id=body.run_id.strip(),
            agent_id=agent_uuid,
            failure_code=body.failure_code.strip(),
            payload_ciphertext=ciphertext,
            created_by=_user_uuid_from_claims(user),
            created_at=now,
            expires_at=expires_at,
        )
        session.add(row)
        await session.flush()
        rec_id = str(row.id)

    return {
        "id": rec_id,
        "run_id": body.run_id.strip(),
        "failure_code": body.failure_code.strip(),
        "expires_at": expires_at.isoformat(),
    }


@router.get("/traces/vault/{run_id}", dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="audit.trace_vault.sensitive.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="traces.vault.read",
)
async def get_encrypted_trace_payload(
    run_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Decrypt and return a stored diagnostic trace payload strictly for tenant admins."""
    _ensure_enabled()
    tid = uuid.UUID(tenant_id)
    now = datetime.now(UTC)
    async with get_tenant_session(tid) as session:
        row = (
            await session.execute(
                select(TracePayloadVaultRecord)
                .where(
                    TracePayloadVaultRecord.tenant_id == tid,
                    TracePayloadVaultRecord.run_id == run_id.strip()[:64],
                    TracePayloadVaultRecord.expires_at > now,
                )
                .order_by(TracePayloadVaultRecord.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    if row is None:
        raise HTTPException(404, detail={"error": "not_found", "message": "No unexpired trace payload found"})

    unsealed = json.loads(decrypt_for_tenant(row.payload_ciphertext))
    if not isinstance(unsealed, dict) or unsealed.get("tenant_id") != str(tid):
        raise HTTPException(403, detail={"error": "tenant_mismatch", "message": "Trace payload tenant mismatch"})

    return {
        "id": str(row.id),
        "run_id": row.run_id,
        "agent_id": str(row.agent_id) if row.agent_id else None,
        "failure_code": row.failure_code,
        "payload": unsealed.get("payload") or {},
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
    }


@router.delete("/traces/vault/{run_id}", dependencies=[require_tenant_admin])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="audit.trace_vault.sensitive.write",
    rate_limit="standard",
    idempotency="idempotent-erasure",
    audit_event="traces.vault.delete",
)
async def delete_encrypted_trace_payload(
    run_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Permanently purge encrypted trace snapshots for ``run_id`` within the authenticated tenant."""
    _ensure_enabled()
    tid = uuid.UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        res = await session.execute(
            delete(TracePayloadVaultRecord).where(
                TracePayloadVaultRecord.tenant_id == tid,
                TracePayloadVaultRecord.run_id == run_id.strip()[:64],
            )
        )
        deleted = int(getattr(res, "rowcount", 0) or 0)
    return {"run_id": run_id.strip()[:64], "deleted": deleted}
