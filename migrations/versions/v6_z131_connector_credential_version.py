# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Add monotonic credential_version column to connector_configs.

Revision ID: v6z131_conn_cred_ver
Revises: v6z130_durable_agent_runs
Create Date: 2027-01-01
"""

from __future__ import annotations

from alembic import op

revision = "v6z131_conn_cred_ver"
down_revision = "v6z130_durable_agent_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE connector_configs "
        "ADD COLUMN IF NOT EXISTS credential_version INTEGER NOT NULL DEFAULT 1;"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE connector_configs "
        "DROP COLUMN IF EXISTS credential_version;"
    )
