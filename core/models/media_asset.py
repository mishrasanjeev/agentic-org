# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Tenant-isolated media asset metadata for MediaVault (``v6z125_media_vault``).

Every binary upload, voice note, call recording, or sandbox-generated artifact
is encrypted with a unique per-asset AES-256-GCM DEK wrapped under the tenant's
KEK (``dek_ciphertext``) before landing in object storage. Optional extracted
text / OCR / transcript text is encrypted under ``extracted_text_ciphertext``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import TIMESTAMP, BigInteger, CheckConstraint, Index, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from core.models.base import BaseModel

MEDIA_SOURCES = (
    "chat_upload",
    "voice_note",
    "call_recording",
    "sandbox_artifact",
    "kb_source",
    "channel_inbound",
    "api_upload",
)

MEDIA_MODALITIES = (
    "image",
    "audio",
    "video",
    "document",
    "spreadsheet",
    "code",
    "chart",
)

MEDIA_SCAN_STATUSES = ("pending", "clean", "quarantined")


class MediaAsset(BaseModel):
    """Metadata and wrapped DEK for a single tenant-isolated media blob."""

    __tablename__ = "media_assets"
    __table_args__ = (
        Index("ix_media_assets_tenant_created", "tenant_id", text("created_at DESC")),
        Index("ix_media_assets_tenant_company", "tenant_id", "company_id"),
        Index(
            "ix_media_assets_tenant_thread",
            "tenant_id",
            "thread_id",
            postgresql_where=text("thread_id IS NOT NULL"),
        ),
        Index("ix_media_assets_tenant_sha256", "tenant_id", "sha256"),
        CheckConstraint(
            "source IN ('chat_upload','voice_note','call_recording','sandbox_artifact',"
            "'kb_source','channel_inbound','api_upload')",
            name="ck_media_assets_source",
        ),
        CheckConstraint(
            "modality IN ('image','audio','video','document','spreadsheet','code','chart')",
            name="ck_media_assets_modality",
        ),
        CheckConstraint(
            "scan_status IN ('pending','clean','quarantined')",
            name="ck_media_assets_scan_status",
        ),
        CheckConstraint("size_bytes >= 0", name="ck_media_assets_size_nonneg"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    company_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    uploaded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    thread_id: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    run_id: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="chat_upload")
    modality: Mapped[str] = mapped_column(String(24), nullable=False, default="document")
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False, default="application/octet-stream")
    filename: Mapped[str] = mapped_column(String(255), nullable=False, default="upload.bin")
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    storage_backend: Mapped[str] = mapped_column(String(24), nullable=False, default="local")
    storage_uri: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    dek_ciphertext: Mapped[str] = mapped_column(Text, nullable=False, default="")
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    scan_status: Mapped[str] = mapped_column(String(20), nullable=False, default="clean")
    extracted_text_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    expires_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True, default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
