# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Tenant-isolated multi-thread chat persistence (``v6z126_chat_threads``).

Thread titles and message bodies/blocks are encrypted under the tenant's KEK
(``title_ciphertext`` and ``content_ciphertext``). Structured metadata for
attachments, tool invocations, citations, and generated artifacts is persisted
alongside each turn for rich workspace rendering and auditability.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from core.models.base import BaseModel

CHAT_MESSAGE_ROLES = ("user", "agent", "supervisor", "system")


class ChatThread(BaseModel):
    """A durable, user-scoped multimedia conversation thread."""

    __tablename__ = "chat_threads"
    __table_args__ = (
        Index(
            "ix_chat_threads_tenant_owner_last",
            "tenant_id",
            "owner_user_id",
            text("last_message_at DESC"),
        ),
        Index("ix_chat_threads_tenant_company", "tenant_id", "company_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    company_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    agent_name: Mapped[str | None] = mapped_column(String(255), nullable=True, default=None)
    domain: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    title_ciphertext: Mapped[str] = mapped_column(Text, nullable=False, default="")
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    archived_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True, default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True, default=None)
    last_message_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class ChatThreadMessage(BaseModel):
    """A single turn inside a ``ChatThread``."""

    __tablename__ = "chat_messages"
    __table_args__ = (
        # Leading column ``thread_id`` satisfies foreign-key index audit and orders thread reads.
        Index("ix_chat_messages_thread_created", "thread_id", text("created_at ASC")),
        Index("ix_chat_messages_tenant_created", "tenant_id", text("created_at DESC")),
        Index("ix_chat_messages_tenant_company", "tenant_id", "company_id"),
        CheckConstraint(
            "role IN ('user','agent','supervisor','system')",
            name="ck_chat_messages_role",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    company_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    thread_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("chat_threads.id", ondelete="RESTRICT"),
        nullable=False,
    )
    parent_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    role: Mapped[str] = mapped_column(String(24), nullable=False, default="user")
    agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    agent_name: Mapped[str | None] = mapped_column(String(255), nullable=True, default=None)
    domain: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    content_ciphertext: Mapped[str] = mapped_column(Text, nullable=False, default="")
    attachments_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    tool_calls_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    citations_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    artifacts_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    hitl_trigger: Mapped[str | None] = mapped_column(String(255), nullable=True, default=None)
    hitl_item_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    run_id: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    voice_session_id: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
