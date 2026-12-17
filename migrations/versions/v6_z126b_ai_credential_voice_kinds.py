# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Record expanded voice STT, TTS, and realtime AI credential allowlists.

Revision ID: v6z126b_ai_credential_voice
Revises: v6z126_chat_threads
Create Date: 2026-12-17
"""

from __future__ import annotations

revision = "v6z126b_ai_credential_voice"
down_revision = "v6z126_chat_threads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # TenantAICredential stores provider and credential_kind as unconstrained
    # VARCHAR(64)/VARCHAR(32) columns; allowlist expansion requires no DDL diff.
    pass


def downgrade() -> None:
    pass
