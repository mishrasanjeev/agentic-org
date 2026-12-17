# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Add cognitive memory vector/temporal/provenance columns and Force-RLS trace_payload_vault.

Revision ID: v6z129_memory_trace_vault
Revises: v6z128_custom_http_tools
Create Date: 2026-12-17
"""

from __future__ import annotations

from alembic import op

revision = "v6z129_memory_trace_vault"
down_revision = "v6z128_custom_http_tools"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id::text = current_setting('agenticorg.tenant_id', true)"


def upgrade() -> None:
    op.execute(
        "ALTER TABLE agent_memories ADD COLUMN IF NOT EXISTS provenance VARCHAR(24) NOT NULL DEFAULT 'user_direct';"
    )
    op.execute("ALTER TABLE agent_memories ADD COLUMN IF NOT EXISTS embedding_json JSONB NULL;")
    op.execute(
        "ALTER TABLE agent_memories "
        "ADD COLUMN IF NOT EXISTS supersedes_id UUID NULL REFERENCES agent_memories(id) ON DELETE SET NULL;"
    )
    op.execute("ALTER TABLE agent_memories ADD COLUMN IF NOT EXISTS valid_from TIMESTAMPTZ NOT NULL DEFAULT now();")
    op.execute("ALTER TABLE agent_memories ADD COLUMN IF NOT EXISTS invalidated_at TIMESTAMPTZ NULL;")
    op.execute("CREATE INDEX IF NOT EXISTS ix_agent_memories_supersedes_id ON agent_memories(supersedes_id);")
    op.execute(
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_agent_memories_provenance') THEN "
        "ALTER TABLE agent_memories ADD CONSTRAINT ck_agent_memories_provenance "
        "CHECK (provenance IN ('user_direct', 'hitl_verified', 'agent_inferred', 'untrusted_external')); "
        "END IF; "
        "END $$;"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS trace_payload_vault (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL,
            run_id VARCHAR(64) NOT NULL,
            agent_id UUID NULL REFERENCES agents(id) ON DELETE SET NULL,
            failure_code VARCHAR(64) NOT NULL DEFAULT 'diagnostic',
            payload_ciphertext TEXT NOT NULL,
            created_by UUID NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at TIMESTAMPTZ NOT NULL
        );
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_trace_payload_vault_tenant_run ON trace_payload_vault(tenant_id, run_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_trace_payload_vault_tenant_created "
        "ON trace_payload_vault(tenant_id, created_at DESC);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_trace_payload_vault_tenant_expires "
        "ON trace_payload_vault(tenant_id, expires_at);"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_trace_payload_vault_agent_id ON trace_payload_vault(agent_id);")
    op.execute("ALTER TABLE trace_payload_vault ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE trace_payload_vault FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS trace_payload_vault_tenant_isolation ON trace_payload_vault;")
    op.execute(
        f"CREATE POLICY trace_payload_vault_tenant_isolation ON trace_payload_vault "
        f"USING ({TENANT_PREDICATE}) WITH CHECK ({TENANT_PREDICATE});"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS trace_payload_vault CASCADE;")
    op.execute("DROP INDEX IF EXISTS ix_agent_memories_supersedes_id;")
    op.execute("ALTER TABLE agent_memories DROP CONSTRAINT IF EXISTS ck_agent_memories_provenance;")
    op.execute("ALTER TABLE agent_memories DROP COLUMN IF EXISTS invalidated_at;")
    op.execute("ALTER TABLE agent_memories DROP COLUMN IF EXISTS valid_from;")
    op.execute("ALTER TABLE agent_memories DROP COLUMN IF EXISTS supersedes_id;")
    op.execute("ALTER TABLE agent_memories DROP COLUMN IF EXISTS embedding_json;")
    op.execute("ALTER TABLE agent_memories DROP COLUMN IF EXISTS provenance;")
