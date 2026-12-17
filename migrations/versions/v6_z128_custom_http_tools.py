# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Add tenant-KEK encrypted endpoint_config_ciphertext to tool_registrations.

Revision ID: v6z128_custom_http_tools
Revises: v6z127_voice_sessions
Create Date: 2026-12-17

Allows tenant admins to bind custom OpenAPI 3.1 / signed HTTP webhook endpoints
and encrypted bearer/HMAC secrets to schema-enveloped tool registrations.
"""

from __future__ import annotations

from alembic import op

revision = "v6z128_custom_http_tools"
down_revision = "v6z127_voice_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE tool_registrations ADD COLUMN IF NOT EXISTS endpoint_config_ciphertext TEXT NULL;")


def downgrade() -> None:
    op.execute("ALTER TABLE tool_registrations DROP COLUMN IF EXISTS endpoint_config_ciphertext;")
