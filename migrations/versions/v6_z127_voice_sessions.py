# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Create tenant-isolated voice_sessions table with forced RLS.

Revision ID: v6z127_voice_sessions
Revises: v6z126b_ai_credential_voice
Create Date: 2026-12-17

Stores durable, tenant-KEK encrypted full-duplex voice sessions across WebRTC,
WebSocket, Twilio Media Streams, and SIP trunks under PostgreSQL forced RLS.
"""

from __future__ import annotations

from alembic import op

revision = "v6z127_voice_sessions"
down_revision = "v6z126b_ai_credential_voice"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id::text = current_setting('agenticorg.tenant_id', true)"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS voice_sessions (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL,
            company_id UUID NULL,
            owner_user_id UUID NULL,
            agent_id UUID NULL,
            thread_id UUID NULL,
            provider_call_id VARCHAR(128) NULL,
            engine_mode VARCHAR(32) NOT NULL DEFAULT 'cascaded_governed',
            realtime_provider VARCHAR(32) NULL,
            transport VARCHAR(32) NOT NULL DEFAULT 'websocket',
            language VARCHAR(32) NOT NULL DEFAULT 'en-IN',
            status VARCHAR(32) NOT NULL DEFAULT 'open',
            grant_status VARCHAR(32) NOT NULL DEFAULT 'unverified',
            transcript_ciphertext TEXT NOT NULL DEFAULT '',
            media_asset_id UUID NULL,
            turn_count INTEGER NOT NULL DEFAULT 0,
            barge_in_count INTEGER NOT NULL DEFAULT 0,
            ttfa_ms INTEGER NULL,
            duration_seconds DOUBLE PRECISION NULL,
            started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            ended_at TIMESTAMPTZ NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_voice_sessions_engine_mode CHECK (
                engine_mode IN ('cascaded_governed', 's2s_realtime')
            ),
            CONSTRAINT ck_voice_sessions_transport CHECK (
                transport IN ('webrtc', 'websocket', 'twilio_stream', 'sip')
            ),
            CONSTRAINT ck_voice_sessions_status CHECK (
                status IN ('open', 'active', 'step_up_pending', 'transferred', 'closed', 'failed')
            ),
            CONSTRAINT ck_voice_sessions_grant_status CHECK (
                grant_status IN ('unverified', 'verified', 'step_up_pending', 'attenuated')
            )
        );
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_voice_sessions_tenant_created ON voice_sessions (tenant_id, created_at DESC);"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_voice_sessions_tenant_agent ON voice_sessions (tenant_id, agent_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_voice_sessions_tenant_thread ON voice_sessions (tenant_id, thread_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_voice_sessions_tenant_company ON voice_sessions (tenant_id, company_id);")
    op.execute("ALTER TABLE voice_sessions ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE voice_sessions FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS voice_sessions_tenant_isolation ON voice_sessions;")
    op.execute(
        f"CREATE POLICY voice_sessions_tenant_isolation ON voice_sessions "
        f"USING ({TENANT_PREDICATE}) WITH CHECK ({TENANT_PREDICATE});"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS voice_sessions;")
