# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Tenant-KEK encrypted Trace Payload Vault model (``core/models/trace_payload.py``).

Stores encrypted failed-run or sampled diagnostic payloads under forced
row-level security so authorized tenant administrators can inspect root-cause
traces without exposing raw prompts or PII to unencrypted telemetry sinks.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import TIMESTAMP, ForeignKey, Index, String, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from core.models.base import BaseModel


class TracePayloadVaultRecord(BaseModel):
    __tablename__ = "trace_payload_vault"
    __table_args__ = (
        Index("ix_trace_payload_vault_tenant_run", "tenant_id", "run_id"),
        Index("ix_trace_payload_vault_tenant_created", "tenant_id", text("created_at DESC")),
        Index("ix_trace_payload_vault_tenant_expires", "tenant_id", "expires_at"),
        Index("ix_trace_payload_vault_agent_id", "agent_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="SET NULL"), nullable=True
    )
    failure_code: Mapped[str] = mapped_column(String(64), nullable=False, default="diagnostic")
    payload_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
