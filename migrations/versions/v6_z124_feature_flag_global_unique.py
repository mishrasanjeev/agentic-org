# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Enforce unique global (tenant_id IS NULL) feature flag keys.

PostgreSQL treats NULL values as distinct in standard UNIQUE (tenant_id, flag_key)
constraints, permitting duplicate global rows that crash ``scalar_one_or_none()``.
This forward migration deduplicates any existing duplicate global rows (keeping the
most recently updated row per flag_key) and creates a partial unique index
``ux_feature_flags_global_key`` on ``feature_flags (flag_key) WHERE tenant_id IS NULL``.
"""

from __future__ import annotations

from alembic import op

revision = "v6z124_feature_flag_global_uq"
down_revision = "v6z123_rls_hardening"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DELETE FROM feature_flags
        WHERE id IN (
            SELECT id
            FROM (
                SELECT
                    id,
                    ROW_NUMBER() OVER (
                        PARTITION BY flag_key
                        ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST, id DESC
                    ) AS rn
                FROM feature_flags
                WHERE tenant_id IS NULL
            ) ranked
            WHERE ranked.rn > 1
        )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_feature_flags_global_key
        ON feature_flags (flag_key)
        WHERE tenant_id IS NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ux_feature_flags_global_key")
