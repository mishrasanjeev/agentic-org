# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Authenticated Tenant-Isolated MediaVault API (``/api/v1/media``)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from sqlalchemy import select

from api.deps import get_current_tenant
from api.route_metadata import route_meta
from core.config import settings
from core.database import get_tenant_session
from core.media.sniff import UnsupportedMediaError
from core.media.vault import (
    MediaAssetNotFoundError,
    MediaQuarantinedError,
    MediaTooLargeError,
    get_media_vault,
)
from core.models.company import Company
from core.models.media_asset import MEDIA_SOURCES
from core.ownership import caller_from_request

router = APIRouter()

_INLINE_SAFE_PREFIXES = ("image/png", "image/jpeg", "image/webp", "image/gif", "audio/", "video/")


def _require_enabled() -> None:
    if not settings.media_vault_enabled:
        raise HTTPException(status_code=404, detail="MediaVault is disabled")


async def _validate_company_scope(tid: uuid.UUID, raw_company_id: str | None) -> uuid.UUID | None:
    if not raw_company_id or not raw_company_id.strip():
        return None
    try:
        cid = uuid.UUID(raw_company_id.strip())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid company_id UUID") from exc
    async with get_tenant_session(tid) as session:
        exists = (
            await session.execute(select(Company.id).where(Company.id == cid, Company.tenant_id == tid))
        ).scalar_one_or_none()
    if exists is None:
        raise HTTPException(status_code=404, detail="Company not found in tenant")
    return cid


@router.post("/media/uploads", status_code=201)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="media.upload",
    rate_limit="media-upload",
    idempotency="none",
    audit_event="media.upload",
)
async def upload_media_asset(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    source: Annotated[str, Form()] = "chat_upload",
    company_id: Annotated[str | None, Form()] = None,
    thread_id: Annotated[str | None, Form()] = None,
    normalize_audio: Annotated[bool, Form()] = False,
    tenant_id: str = Depends(get_current_tenant),
) -> dict:
    """Upload, magic-byte verify, sanitize, encrypt, and store a tenant media asset."""
    _require_enabled()
    tid = uuid.UUID(tenant_id)
    if source not in MEDIA_SOURCES:
        raise HTTPException(status_code=422, detail=f"Unsupported source: {source}")
    cid = await _validate_company_scope(tid, company_id)

    max_bytes = int(settings.media_max_upload_bytes)
    payload = await file.read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds maximum upload size of {max_bytes} bytes",
        )

    caller = caller_from_request(request)
    vault = get_media_vault()
    try:
        stored = await vault.store_bytes(
            tenant_id=tid,
            data=payload,
            filename=file.filename,
            declared_mime=file.content_type,
            source=source,
            company_id=cid,
            uploaded_by_user_id=caller.user_id if caller.is_human else None,
            thread_id=(thread_id.strip()[:128] if isinstance(thread_id, str) and thread_id.strip() else None),
            normalize_audio=normalize_audio,
        )
    except MediaTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except UnsupportedMediaError as exc:
        raise HTTPException(status_code=415, detail=exc.reason) from exc
    except MediaQuarantinedError as exc:
        raise HTTPException(status_code=422, detail={"error": "media_quarantined", "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return stored.to_dict()


@router.get("/media/{asset_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="media.read",
    rate_limit="media-read",
    idempotency="read-only",
    audit_event="media.metadata.read",
)
async def get_media_asset_metadata(
    asset_id: uuid.UUID,
    company_id: str | None = Query(default=None),
    tenant_id: str = Depends(get_current_tenant),
) -> dict:
    """Return metadata for a stored media asset in the caller's tenant."""
    _require_enabled()
    tid = uuid.UUID(tenant_id)
    cid = await _validate_company_scope(tid, company_id)
    vault = get_media_vault()
    try:
        stored = await vault.get_metadata(tenant_id=tid, asset_id=asset_id, company_id=cid)
    except MediaAssetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Media asset not found") from exc
    return stored.to_dict()


@router.get("/media/{asset_id}/content")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="media.read",
    rate_limit="media-read",
    idempotency="read-only",
    audit_event="media.content.read",
)
async def download_media_asset_content(
    asset_id: uuid.UUID,
    disposition: str = Query(default="attachment", pattern="^(attachment|inline)$"),
    company_id: str | None = Query(default=None),
    tenant_id: str = Depends(get_current_tenant),
) -> Response:
    """Decrypt and return raw bytes of a tenant media asset with strict anti-XSS headers."""
    _require_enabled()
    tid = uuid.UUID(tenant_id)
    cid = await _validate_company_scope(tid, company_id)
    vault = get_media_vault()
    try:
        stored, plaintext, _extracted = await vault.read_bytes(
            tenant_id=tid,
            asset_id=asset_id,
            company_id=cid,
        )
    except MediaAssetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Media asset not found") from exc
    except MediaQuarantinedError as exc:
        raise HTTPException(status_code=423, detail=str(exc)) from exc

    allow_inline = disposition == "inline" and any(
        stored.mime_type.startswith(prefix) for prefix in _INLINE_SAFE_PREFIXES
    )
    disp_mode = "inline" if allow_inline else "attachment"
    headers = {
        "Content-Disposition": f'{disp_mode}; filename="{stored.filename}"',
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "ETag": f'"{stored.sha256}"',
    }
    return Response(content=plaintext, media_type=stored.mime_type, headers=headers)


@router.delete("/media/{asset_id}", status_code=204)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="media.delete",
    rate_limit="media-upload",
    idempotency="idempotent",
    audit_event="media.delete",
)
async def delete_media_asset(
    asset_id: uuid.UUID,
    company_id: str | None = Query(default=None),
    tenant_id: str = Depends(get_current_tenant),
) -> Response:
    """Soft-delete metadata and purge ciphertext for a tenant media asset."""
    _require_enabled()
    tid = uuid.UUID(tenant_id)
    cid = await _validate_company_scope(tid, company_id)
    vault = get_media_vault()
    try:
        await vault.delete_asset(tenant_id=tid, asset_id=asset_id, company_id=cid)
    except MediaAssetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Media asset not found") from exc
    return Response(status_code=204)
