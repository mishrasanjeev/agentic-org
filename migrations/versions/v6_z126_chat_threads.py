# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Create tenant-isolated chat_threads and chat_messages tables with forced RLS.

Revision ID: v6z126_chat_threads
Revises: v6z125_media_vault
Create Date: 2026-12-17

Stores durable, encrypted multi-thread chat conversations, attachments,
citations, tool-call logs, and rich artifacts under tenant-KEK encryption and
PostgreSQL forced row-level security.
"""

from __future__ import annotations

from alembic import op

revision = "v6z126_chat_threads"
down_revision = "v6z125_media_vault"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id::text = current_setting('agenticorg.tenant_id', true)"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_threads (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL,
            company_id UUID NULL,
            owner_user_id UUID NULL,
            agent_id UUID NULL,
            agent_name VARCHAR(255) NULL,
            domain VARCHAR(64) NULL,
            title_ciphertext TEXT NOT NULL,
            pinned BOOLEAN NOT NULL DEFAULT FALSE,
            archived_at TIMESTAMPTZ NULL,
            deleted_at TIMESTAMPTZ NULL,
            last_message_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_chat_threads_tenant_owner_last "
        "ON chat_threads (tenant_id, owner_user_id, last_message_at DESC);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_chat_threads_tenant_company "
        "ON chat_threads (tenant_id, company_id);"
    )
    op.execute("ALTER TABLE chat_threads ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE chat_threads FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS chat_threads_tenant_isolation ON chat_threads;")
    op.execute(
        f"CREATE POLICY chat_threads_tenant_isolation ON chat_threads "
        f"USING ({TENANT_PREDICATE}) WITH CHECK ({TENANT_PREDICATE});"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_messages (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL,
            company_id UUID NULL,
            thread_id UUID NOT NULL REFERENCES chat_threads(id) ON DELETE RESTRICT,
            parent_message_id UUID NULL,
            role VARCHAR(24) NOT NULL DEFAULT 'user',
            agent_id UUID NULL,
            agent_name VARCHAR(255) NULL,
            domain VARCHAR(64) NULL,
            content_ciphertext TEXT NOT NULL,
            attachments_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            tool_calls_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            citations_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            artifacts_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            hitl_trigger VARCHAR(255) NULL,
            hitl_item_id UUID NULL,
            run_id VARCHAR(128) NULL,
            voice_session_id VARCHAR(128) NULL,
            confidence DOUBLE PRECISION NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_chat_messages_role CHECK (
                role IN ('user', 'agent', 'supervisor', 'system')
            )
        );
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_chat_messages_thread_created "
        "ON chat_messages (thread_id, created_at ASC);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_chat_messages_tenant_created "
        "ON chat_messages (tenant_id, created_at DESC);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_chat_messages_tenant_company "
        "ON chat_messages (tenant_id, company_id);"
    )
    op.execute("ALTER TABLE chat_messages ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE chat_messages FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS chat_messages_tenant_isolation ON chat_messages;")
    op.execute(
        f"CREATE POLICY chat_messages_tenant_isolation ON chat_messages "
        f"USING ({TENANT_PREDICATE}) WITH CHECK ({TENANT_PREDICATE});"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS chat_messages;")
    op.execute("DROP TABLE IF EXISTS chat_threads;")
