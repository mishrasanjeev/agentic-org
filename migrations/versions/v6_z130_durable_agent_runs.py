# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Create Force-RLS agent_runs durable execution ledger for hybrid async runs.

Revision ID: v6z130_durable_agent_runs
Revises: v6z129_memory_trace_vault
Create Date: 2026-12-25
"""

from __future__ import annotations

from alembic import op

revision = "v6z130_durable_agent_runs"
down_revision = "v6z129_memory_trace_vault"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id::text = current_setting('agenticorg.tenant_id', true)"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_runs (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL,
            run_kind VARCHAR(32) NOT NULL,
            target_id VARCHAR(128) NULL,
            status VARCHAR(24) NOT NULL DEFAULT 'queued',
            queue_name VARCHAR(48) NOT NULL DEFAULT 'agents-interactive',
            idempotency_key VARCHAR(128) NULL,
            created_by UUID NULL,
            request_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            result_payload JSONB NULL,
            error_message TEXT NULL,
            cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
            cancelled_at TIMESTAMPTZ NULL,
            started_at TIMESTAMPTZ NULL,
            completed_at TIMESTAMPTZ NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        """
    )
    op.execute(
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_agent_runs_status') THEN "
        "ALTER TABLE agent_runs ADD CONSTRAINT ck_agent_runs_status "
        "CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled', 'timed_out')); "
        "END IF; "
        "END $$;"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_runs_tenant_id "
        "ON agent_runs(tenant_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_runs_tenant_status_created "
        "ON agent_runs(tenant_id, status, created_at DESC);"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_runs_tenant_kind_idempotency "
        "ON agent_runs(tenant_id, run_kind, idempotency_key) "
        "WHERE idempotency_key IS NOT NULL;"
    )
    op.execute("ALTER TABLE agent_runs ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE agent_runs FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS agent_runs_tenant_isolation ON agent_runs;")
    op.execute(
        f"CREATE POLICY agent_runs_tenant_isolation ON agent_runs "
        f"USING ({TENANT_PREDICATE}) WITH CHECK ({TENANT_PREDICATE});"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS agent_runs CASCADE;")
