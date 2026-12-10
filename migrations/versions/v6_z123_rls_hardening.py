# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Harden row-level security policies on child, knowledge, bridge, and legacy tables.

Revision ID: v6z123_rls_hardening
Revises: v6z122_commerce_outbox
Create Date: 2026-12-10

Closes remaining RLS defense-in-depth gaps identified in the full data-model
audit:

* ``knowledge_documents``: adds ``FORCE ROW LEVEL SECURITY`` (the table had
  ``ENABLE ROW LEVEL SECURITY`` and a tenant policy from
  ``v6z13_knowledge_documents_repair`` without ``FORCE``).
* ``approval_steps``: preserves parent-policy tenant isolation and adds an
  explicit ``WITH CHECK`` clause so cross-tenant writes cannot attach steps
  to another tenant's approval policy.
* ``agent_team_members``: enables and forces RLS with both ``USING`` and
  ``WITH CHECK`` verifying that both ``team_id`` and ``agent_id`` belong to
  the active tenant.
* ``workflow_state_transitions``: enables and forces RLS with both ``USING``
  and ``WITH CHECK`` via parent ``workflow_run_states.tenant_id``.
* ``a2a_tasks`` and ``report_schedules``: replaces the ``USING``-only policies
  with explicit ``USING`` and ``WITH CHECK`` clauses.
* ``bridge_registry``: adds a permissive ``FOR SELECT`` platform-context policy
  (matching ``v6z87_platform_ctx_policies``) so pre-auth WebSocket bridge
  authentication via ``get_platform_session()`` works under a non-superuser
  application role without widening INSERT/UPDATE/DELETE.

Idempotent and safe on partial schemas via ``to_regclass`` guards.
Forward-only by design for safety: downgrade drops only the newly added
platform-context read policy and leaves forced tenant isolation intact.
"""

from alembic import op

revision = "v6z123_rls_hardening"
down_revision = "v6z122_commerce_outbox"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id::text = current_setting('agenticorg.tenant_id', true)"
PLATFORM_CTX_PREDICATE = "current_setting('agenticorg.platform_ctx', true) = '1'"


def _guarded(table: str, body: str) -> str:
    return f"DO $$ BEGIN IF to_regclass('public.{table}') IS NOT NULL THEN {body} END IF; END $$;"


def upgrade() -> None:
    # 1. knowledge_documents: enforce FORCE RLS alongside existing tenant policy.
    op.execute(
        _guarded(
            "knowledge_documents",
            "ALTER TABLE knowledge_documents ENABLE ROW LEVEL SECURITY; "
            "ALTER TABLE knowledge_documents FORCE ROW LEVEL SECURITY;",
        )
    )

    # 2. approval_steps: explicit USING + WITH CHECK via parent approval_policies.
    approval_steps_pred = (
        "policy_id IN ("
        "SELECT id FROM approval_policies "
        "WHERE tenant_id::text = current_setting('agenticorg.tenant_id', true)"
        ")"
    )
    op.execute(
        _guarded(
            "approval_steps",
            "ALTER TABLE approval_steps ENABLE ROW LEVEL SECURITY; "
            "ALTER TABLE approval_steps FORCE ROW LEVEL SECURITY; "
            "DROP POLICY IF EXISTS approval_steps_tenant_isolation ON approval_steps; "
            "CREATE POLICY approval_steps_tenant_isolation ON approval_steps "
            f"USING ({approval_steps_pred}) WITH CHECK ({approval_steps_pred});",
        )
    )

    # 3. agent_team_members: tenant isolation via both parent team and agent.
    team_members_pred = (
        "team_id IN ("
        "SELECT id FROM agent_teams "
        "WHERE tenant_id::text = current_setting('agenticorg.tenant_id', true)"
        ") AND agent_id IN ("
        "SELECT id FROM agents "
        "WHERE tenant_id::text = current_setting('agenticorg.tenant_id', true)"
        ")"
    )
    op.execute(
        _guarded(
            "agent_team_members",
            "ALTER TABLE agent_team_members ENABLE ROW LEVEL SECURITY; "
            "ALTER TABLE agent_team_members FORCE ROW LEVEL SECURITY; "
            "DROP POLICY IF EXISTS agent_team_members_tenant_isolation ON agent_team_members; "
            "CREATE POLICY agent_team_members_tenant_isolation ON agent_team_members "
            f"USING ({team_members_pred}) WITH CHECK ({team_members_pred});",
        )
    )

    # 4. workflow_state_transitions: tenant isolation via parent workflow_run_states.
    transitions_pred = (
        "run_id IN ("
        "SELECT run_id FROM workflow_run_states "
        "WHERE tenant_id::text = current_setting('agenticorg.tenant_id', true)"
        ")"
    )
    op.execute(
        _guarded(
            "workflow_state_transitions",
            "ALTER TABLE workflow_state_transitions ENABLE ROW LEVEL SECURITY; "
            "ALTER TABLE workflow_state_transitions FORCE ROW LEVEL SECURITY; "
            "DROP POLICY IF EXISTS workflow_state_transitions_tenant_isolation ON workflow_state_transitions; "
            "CREATE POLICY workflow_state_transitions_tenant_isolation ON workflow_state_transitions "
            f"USING ({transitions_pred}) WITH CHECK ({transitions_pred});",
        )
    )

    # 5. a2a_tasks & report_schedules: add explicit WITH CHECK matching USING.
    for table in ("a2a_tasks", "report_schedules"):
        op.execute(
            _guarded(
                table,
                f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY; "
                f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY; "
                f"DROP POLICY IF EXISTS {table}_tenant_isolation ON {table}; "
                f"CREATE POLICY {table}_tenant_isolation ON {table} "
                f"USING ({TENANT_PREDICATE}) WITH CHECK ({TENANT_PREDICATE});",
            )
        )

    # 6. bridge_registry: pre-auth SELECT policy for get_platform_session() lookup.
    op.execute(
        _guarded(
            "bridge_registry",
            "DROP POLICY IF EXISTS bridge_registry_platform_ctx ON bridge_registry; "
            "CREATE POLICY bridge_registry_platform_ctx ON bridge_registry "
            f"FOR SELECT USING ({PLATFORM_CTX_PREDICATE});",
        )
    )


def downgrade() -> None:
    # Forward-only for tenant isolation hardening; only remove the additive
    # platform-context read policy on rollback.
    op.execute(
        _guarded(
            "bridge_registry",
            "DROP POLICY IF EXISTS bridge_registry_platform_ctx ON bridge_registry;",
        )
    )
