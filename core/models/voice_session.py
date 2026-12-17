# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Tenant-isolated unified duplex voice session persistence (``v6z127_voice_sessions``).

Stores encrypted multi-turn transcripts, barge-in telemetry, Grantex caller
authority state, and optional ``MediaVault`` recording references across
LiveKit WebRTC, WebSocket binary duplex, Twilio Media Streams, and SIP trunks.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import TIMESTAMP, CheckConstraint, Float, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from core.models.base import BaseModel

VOICE_ENGINE_MODES = ("cascaded_governed", "s2s_realtime")
VOICE_TRANSPORTS = ("webrtc", "websocket", "twilio_stream", "sip")
VOICE_SESSION_STATUSES = ("open", "active", "step_up_pending", "transferred", "closed", "failed")
VOICE_GRANT_STATUSES = ("unverified", "verified", "step_up_pending", "attenuated")


class VoiceSessionRecord(BaseModel):
    """Durable, tenant-KEK encrypted record of a real-time duplex voice session."""

    __tablename__ = "voice_sessions"
    __table_args__ = (
        Index("ix_voice_sessions_tenant_created", "tenant_id", text("created_at DESC")),
        Index("ix_voice_sessions_tenant_agent", "tenant_id", "agent_id"),
        Index("ix_voice_sessions_tenant_thread", "tenant_id", "thread_id"),
        Index("ix_voice_sessions_tenant_company", "tenant_id", "company_id"),
        CheckConstraint(
            "engine_mode IN ('cascaded_governed','s2s_realtime')",
            name="ck_voice_sessions_engine_mode",
        ),
        CheckConstraint(
            "transport IN ('webrtc','websocket','twilio_stream','sip')",
            name="ck_voice_sessions_transport",
        ),
        CheckConstraint(
            "status IN ('open','active','step_up_pending','transferred','closed','failed')",
            name="ck_voice_sessions_status",
        ),
        CheckConstraint(
            "grant_status IN ('unverified','verified','step_up_pending','attenuated')",
            name="ck_voice_sessions_grant_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    company_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    thread_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    provider_call_id: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    engine_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="cascaded_governed")
    realtime_provider: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    transport: Mapped[str] = mapped_column(String(32), nullable=False, default="websocket")
    language: Mapped[str] = mapped_column(String(32), nullable=False, default="en-IN")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    grant_status: Mapped[str] = mapped_column(String(32), nullable=False, default="unverified")
    transcript_ciphertext: Mapped[str] = mapped_column(Text, nullable=False, default="")
    media_asset_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    turn_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    barge_in_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ttfa_ms: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    started_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    ended_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
