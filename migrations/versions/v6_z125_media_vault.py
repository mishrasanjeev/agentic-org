# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Create tenant-isolated media_assets table with forced row-level security.

Revision ID: v6z125_media_vault
Revises: v6z124_feature_flag_global_uq
Create Date: 2026-12-17

Stores metadata and tenant-KEK wrapped per-asset DEKs (``dek_ciphertext``) plus
optional encrypted extracted text (``extracted_text_ciphertext``) for multimodal
uploads, voice notes, call recordings, and sandbox-generated artifacts.
"""

from __future__ import annotations

from alembic import op

revision = "v6z125_media_vault"
down_revision = "v6z124_feature_flag_global_uq"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id::text = current_setting('agenticorg.tenant_id', true)"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS media_assets (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL,
            company_id UUID NULL,
            uploaded_by_user_id UUID NULL,
            thread_id VARCHAR(128) NULL,
            run_id VARCHAR(128) NULL,
            source VARCHAR(32) NOT NULL DEFAULT 'chat_upload',
            modality VARCHAR(24) NOT NULL,
            mime_type VARCHAR(128) NOT NULL,
            filename VARCHAR(255) NOT NULL,
            size_bytes BIGINT NOT NULL,
            sha256 VARCHAR(64) NOT NULL,
            storage_backend VARCHAR(24) NOT NULL DEFAULT 'local',
            storage_uri VARCHAR(512) NOT NULL,
            dek_ciphertext TEXT NOT NULL,
            metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            scan_status VARCHAR(20) NOT NULL DEFAULT 'clean',
            extracted_text_ciphertext TEXT NULL,
            expires_at TIMESTAMPTZ NULL,
            deleted_at TIMESTAMPTZ NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_media_assets_source CHECK (
                source IN (
                    'chat_upload',
                    'voice_note',
                    'call_recording',
                    'sandbox_artifact',
                    'kb_source',
                    'channel_inbound',
                    'api_upload'
                )
            ),
            CONSTRAINT ck_media_assets_modality CHECK (
                modality IN ('image', 'audio', 'video', 'document', 'spreadsheet', 'code', 'chart')
            ),
            CONSTRAINT ck_media_assets_scan_status CHECK (
                scan_status IN ('pending', 'clean', 'quarantined')
            ),
            CONSTRAINT ck_media_assets_size_nonneg CHECK (size_bytes >= 0)
        );
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_media_assets_tenant_created "
        "ON media_assets (tenant_id, created_at DESC);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_media_assets_tenant_company "
        "ON media_assets (tenant_id, company_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_media_assets_tenant_thread "
        "ON media_assets (tenant_id, thread_id) WHERE thread_id IS NOT NULL;"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_media_assets_tenant_sha256 "
        "ON media_assets (tenant_id, sha256);"
    )
    op.execute("ALTER TABLE media_assets ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE media_assets FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS media_assets_tenant_isolation ON media_assets;")
    op.execute(
        f"CREATE POLICY media_assets_tenant_isolation ON media_assets "
        f"USING ({TENANT_PREDICATE}) WITH CHECK ({TENANT_PREDICATE});"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS media_assets;")
