# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for workflow domain RBAC, route rate limits & RBAC guards, vault rotation, and RLS hardening."""

from __future__ import annotations

import importlib
import json
import pkgutil
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from api.route_enforcement import RATE_LIMIT_CLASSES
from api.v1 import workflows as workflows_api
from core.crypto import rewrap, verify_all
from core.models.base import BaseModel


def _fake_session_ctx(session):
    @asynccontextmanager
    async def _ctx(*_a, **_kw):
        yield session

    return _ctx


class _ScalarResult:
    def __init__(self, value=None, first_row=None):
        self._value = value
        self._first = first_row

    def scalar_one_or_none(self):
        return self._value

    def first(self):
        return self._first


class TestWorkflowDomainRBACAndCancelCleanup:
    @pytest.mark.asyncio
    async def test_single_resource_workflow_endpoints_fail_closed_outside_caller_domains(self):
        tid = str(uuid.uuid4())
        wf_id = uuid.uuid4()
        run_id = uuid.uuid4()
        hr_wf = SimpleNamespace(
            id=wf_id,
            tenant_id=uuid.UUID(tid),
            company_id=None,
            name="HR Onboarding",
            version="1.0",
            description="",
            domain="hr",
            definition={"steps": [{"id": "s1", "type": "agent"}]},
            trigger_type="manual",
            trigger_config={},
            is_active=True,
            created_at=None,
        )
        hr_run = SimpleNamespace(
            id=run_id,
            workflow_def_id=wf_id,
            tenant_id=uuid.UUID(tid),
            company_id=None,
            status="running",
            trigger_payload={},
            context={},
            result=None,
            error=None,
            steps_total=1,
            steps_completed=0,
            started_at=None,
            completed_at=None,
            created_at=None,
            steps=[],
        )

        # 1. GET /workflows/{wf_id}/graph
        sess = MagicMock(execute=AsyncMock(return_value=_ScalarResult(hr_wf)))
        with patch.object(workflows_api, "get_tenant_session", _fake_session_ctx(sess)):
            with pytest.raises(HTTPException) as exc:
                await workflows_api.workflow_graph_view(wf_id, tenant_id=tid, user_domains=["finance"])
            assert exc.value.status_code == 404

        # 2. GET /workflows/{wf_id}
        sess = MagicMock(execute=AsyncMock(return_value=_ScalarResult(hr_wf)))
        with patch.object(workflows_api, "get_tenant_session", _fake_session_ctx(sess)):
            with pytest.raises(HTTPException) as exc:
                await workflows_api.get_workflow(wf_id, tenant_id=tid, user_domains=["finance"])
            assert exc.value.status_code == 404

        # 3. GET /workflows/{wf_id}/runs
        sess = MagicMock(execute=AsyncMock(return_value=_ScalarResult(first_row=(wf_id, "hr"))))
        with patch.object(workflows_api, "get_tenant_session", _fake_session_ctx(sess)):
            with pytest.raises(HTTPException) as exc:
                await workflows_api.list_workflow_runs(wf_id, tenant_id=tid, user_domains=["finance"])
            assert exc.value.status_code == 404

        # 4. DELETE /workflows/{wf_id}
        sess = MagicMock(execute=AsyncMock(return_value=_ScalarResult(hr_wf)))
        with patch.object(workflows_api, "get_tenant_session", _fake_session_ctx(sess)):
            with pytest.raises(HTTPException) as exc:
                await workflows_api.delete_workflow(wf_id, tenant_id=tid, user_domains=["finance"])
            assert exc.value.status_code == 404

        # 5. POST /workflows/{wf_id}/run
        sess = MagicMock(execute=AsyncMock(return_value=_ScalarResult(hr_wf)))
        with patch.object(workflows_api, "get_tenant_session", _fake_session_ctx(sess)):
            with pytest.raises(HTTPException) as exc:
                await workflows_api.run_workflow(
                    wf_id,
                    MagicMock(),
                    MagicMock(),
                    tenant_id=tid,
                    user_domains=["finance"],
                )
            assert exc.value.status_code == 404

        # 6. PUT /workflows/{wf_id}/replan-config
        sess = MagicMock(execute=AsyncMock(return_value=_ScalarResult(hr_wf)))
        with patch.object(workflows_api, "get_tenant_session", _fake_session_ctx(sess)):
            with pytest.raises(HTTPException) as exc:
                await workflows_api.update_replan_config(
                    wf_id,
                    workflows_api.ReplanConfigUpdate(replan_on_failure=True),
                    tenant_id=tid,
                    user_domains=["finance"],
                )
            assert exc.value.status_code == 404

        # 7. GET /workflows/runs/{run_id}
        sess = MagicMock(execute=AsyncMock(side_effect=[_ScalarResult(hr_run), _ScalarResult("hr")]))
        with patch.object(workflows_api, "get_tenant_session", _fake_session_ctx(sess)):
            with pytest.raises(HTTPException) as exc:
                await workflows_api.get_workflow_run(run_id, tenant_id=tid, user_domains=["finance"])
            assert exc.value.status_code == 404

        # 8. GET /workflows/runs/{run_id}/replan-history
        sess = MagicMock(execute=AsyncMock(side_effect=[_ScalarResult(hr_run), _ScalarResult("hr")]))
        with patch.object(workflows_api, "get_tenant_session", _fake_session_ctx(sess)):
            with pytest.raises(HTTPException) as exc:
                await workflows_api.get_replan_history(run_id, tenant_id=tid, user_domains=["finance"])
            assert exc.value.status_code == 404

        # 9. POST /workflows/runs/{run_id}/cancel
        sess = MagicMock(execute=AsyncMock(side_effect=[_ScalarResult(hr_run), _ScalarResult("hr")]))
        with patch.object(workflows_api, "get_tenant_session", _fake_session_ctx(sess)):
            with pytest.raises(HTTPException) as exc:
                await workflows_api.cancel_workflow_run(run_id, tenant_id=tid, user_domains=["finance"])
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_cancel_workflow_run_always_closes_state_store(self):
        tid = str(uuid.uuid4())
        run_id = uuid.uuid4()
        run = SimpleNamespace(
            id=run_id,
            workflow_def_id=uuid.uuid4(),
            tenant_id=uuid.UUID(tid),
            company_id=None,
            status="running",
            trigger_payload={},
            context={"_engine_run_id": "eng-123"},
            result=None,
            error=None,
            steps_total=1,
            steps_completed=0,
            started_at=None,
            completed_at=None,
            created_at=None,
            steps=[],
        )
        sess = MagicMock(
            execute=AsyncMock(return_value=_ScalarResult(run)),
            commit=AsyncMock(),
            refresh=AsyncMock(),
        )
        fake_store = MagicMock(init=AsyncMock(), close=AsyncMock())
        fake_engine = MagicMock(cancel=AsyncMock(side_effect=RuntimeError("redis down")))

        with (
            patch.object(workflows_api, "get_tenant_session", _fake_session_ctx(sess)),
            patch("workflows.state_store.WorkflowStateStore", return_value=fake_store),
            patch("workflows.engine.WorkflowEngine", return_value=fake_engine),
            patch("core.tool_gateway.audit_logger.AuditLogger", MagicMock(return_value=MagicMock(log=AsyncMock()))),
        ):
            res = await workflows_api.cancel_workflow_run(run_id, tenant_id=tid, user_domains=None)

        assert res["status"] == "cancelled"
        fake_store.close.assert_awaited_once()


class TestRouteRateLimitsAndRBACGuards:
    def test_every_route_meta_rate_limit_class_is_registered(self):
        from api.main import app

        def walk(routes):
            for route in routes:
                if hasattr(route, "effective_route_contexts"):
                    contexts = route.effective_route_contexts
                    yield from walk(contexts() if callable(contexts) else contexts)
                elif hasattr(route, "effective_candidates"):
                    cands = route.effective_candidates
                    yield from walk(cands() if callable(cands) else cands)
                else:
                    yield route

        missing: set[tuple[str, str]] = set()
        for route in walk(app.routes):
            meta = getattr(getattr(route, "endpoint", None), "__enterprise_route_metadata__", None)
            if isinstance(meta, dict) and meta.get("rate_limit"):
                rl = meta["rate_limit"]
                if rl not in RATE_LIMIT_CLASSES:
                    missing.add((rl, str(getattr(route, "path", ""))))
        assert not missing, f"Unregistered @route_meta rate_limit classes: {sorted(missing)}"

    @pytest.mark.parametrize(
        "method,path",
        [
            ("POST", "/api/v1/bridge/register"),
            ("DELETE", "/api/v1/bridge/{bridge_id}"),
            ("POST", "/api/v1/bridge/route/{connector_type}"),
            ("POST", "/api/v1/schemas"),
            ("PUT", "/api/v1/schemas/{name}"),
            ("POST", "/api/v1/sales/pipeline/leads"),
            ("POST", "/api/v1/sales/pipeline/process-lead"),
            ("PATCH", "/api/v1/sales/pipeline/{lead_id}"),
            ("POST", "/api/v1/sales/import-csv"),
            ("POST", "/api/v1/sales/run-followups"),
            ("POST", "/api/v1/sales/seed-prospects"),
            ("POST", "/api/v1/sales/process-inbox"),
            ("POST", "/api/v1/abm/accounts/upload"),
            ("POST", "/api/v1/abm/accounts"),
            ("POST", "/api/v1/abm/accounts/{account_id}/campaign"),
            ("POST", "/api/v1/sop/upload"),
            ("POST", "/api/v1/sop/parse-text"),
            ("POST", "/api/v1/knowledge/upload"),
            ("DELETE", "/api/v1/knowledge/documents/{doc_id}"),
            ("POST", "/api/v1/knowledge/reindex"),
            ("POST", "/api/v1/companies/{company_id}/approvals"),
            ("POST", "/api/v1/companies/{company_id}/approvals/{approval_id}/approve"),
            ("POST", "/api/v1/companies/{company_id}/approvals/{approval_id}/reject"),
            ("POST", "/api/v1/companies/{company_id}/gstn-uploads"),
            ("PATCH", "/api/v1/companies/{company_id}/gstn-uploads/{upload_id}"),
            ("POST", "/api/v1/ca-subscription/activate"),
            ("POST", "/api/v1/companies/{company_id}/credentials"),
            ("DELETE", "/api/v1/companies/{company_id}/credentials/{credential_id}"),
            ("POST", "/api/v1/companies/{company_id}/credentials/{credential_id}/verify"),
            ("POST", "/api/v1/companies/bulk-approve"),
            ("POST", "/api/v1/companies/{company_id}/deadlines/generate"),
            ("PATCH", "/api/v1/companies/{company_id}/deadlines/{deadline_id}/filed"),
            ("POST", "/api/v1/companies/tally-detect"),
            ("POST", "/api/v1/companies/test-tally"),
            ("POST", "/api/v1/companies/{company_id}/bridge/generate"),
            ("POST", "/api/v1/aa/consent/request"),
        ],
    )
    def test_mutating_routes_reject_readonly_roles_at_dependency_boundary(self, method: str, path: str):
        from api.main import app

        def walk(routes):
            for route in routes:
                if hasattr(route, "effective_route_contexts"):
                    contexts = route.effective_route_contexts
                    yield from walk(contexts() if callable(contexts) else contexts)
                elif hasattr(route, "effective_candidates"):
                    cands = route.effective_candidates
                    yield from walk(cands() if callable(cands) else cands)
                else:
                    yield route

        matched = [
            route
            for route in walk(app.routes)
            if getattr(route, "path", None) == path and method in (getattr(route, "methods", None) or set())
        ]
        assert matched, f"Route not found on app: {method} {path}"
        route = matched[0]
        checkers = [
            dep.dependency
            for dep in getattr(route, "dependencies", [])
            if callable(getattr(dep, "dependency", None))
        ]
        dependant = getattr(route, "dependant", None)
        for sub in getattr(dependant, "dependencies", []) if dependant is not None else []:
            fn = getattr(sub, "call", None)
            qual = getattr(fn, "__qualname__", "")
            if callable(fn) and ("require_scope" in qual or "require_role" in qual) and fn not in checkers:
                checkers.append(fn)
        assert checkers, f"Expected explicit RBAC dependency on {method} {path}"

        for readonly_role, readonly_scopes in (
            ("auditor", ["audit:read", "insights:read"]),
            ("analyst", ["agents:read", "workflows:read", "approvals:read"]),
            ("merchant", ["commerce.merchant_config.write", "insights:read"]),
        ):
            req = SimpleNamespace(
                state=SimpleNamespace(
                    tenant_id="00000000-0000-0000-0000-000000000001",
                    scopes=readonly_scopes,
                    claims={"role": readonly_role},
                )
            )
            with pytest.raises(HTTPException) as exc:
                for fn in checkers:
                    fn(req)
            assert exc.value.status_code == 403, f"{readonly_role} was not denied on {method} {path}"

        admin_req = SimpleNamespace(
            state=SimpleNamespace(scopes=["agenticorg:admin"], claims={"role": "admin"})
        )
        for fn in checkers:
            fn(admin_req)


class TestVaultRotationCompletenessAndLocking:
    def test_every_encrypted_orm_column_is_registered_in_verify_all_scanners(self):
        import core.models

        for mod in pkgutil.walk_packages(core.models.__path__, "core.models."):
            importlib.import_module(mod.name)

        scanners = dict(verify_all._SCANNERS)
        non_ciphertext_metadata = {"gstn_credentials.encryption_key_ref"}

        missing: list[str] = []
        for tbl_name, tbl in sorted(BaseModel.metadata.tables.items()):
            for col in tbl.columns:
                label = f"{tbl_name}.{col.name}"
                if label in non_ciphertext_metadata:
                    continue
                cname = col.name.lower()
                if any(
                    marker in cname
                    for marker in ("encrypt", "cipher", "mfa_totp_secret", "mfa_pending_secret", "signing_keys")
                ):
                    if label not in scanners:
                        missing.append(label)

        assert not missing, f"Encrypted ORM columns missing from verify_all._SCANNERS: {missing}"
        for expected_nested in (
            "sso_configs.config",
            "governed_cases.excerpts_encrypted",
            "commerce_c6z_merchant_configs.public_publishing",
        ):
            assert expected_nested in scanners

        for label, dotted in verify_all._SCANNERS:
            model = verify_all._resolve_scanner_model(dotted, strict=True)
            assert getattr(model, label.split(".")[1]) is not None

    def test_nested_jsonb_scan_and_rewrap_preserves_cleartext_siblings(self, monkeypatch):
        monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "old:local-test-old-key")
        old_sso_ct = rewrap.encrypt_credential("oidc-client-secret")
        old_excerpt_ct = rewrap.encrypt_credential("sanctions passage")
        old_key_ct = rewrap.encrypt_credential("synthetic-ucp-signing-material")

        sso_val = {"issuer_url": "https://issuer.example", "client_id": "cid-1", "client_secret_enc": old_sso_ct}
        excerpts_val = [
            {"excerpt_ref": "ex-1", "sha256": "abc", "text_encrypted": old_excerpt_ct},
            {"excerpt_ref": "ex-2", "sha256": "def"},
        ]
        pub_val = {
            "store_name": "Demo",
            "ucp": {
                "signing_keys": [
                    {"kid": "k1", "status": "active", "private_key_ciphertext": old_key_ct},
                ]
            },
        }

        refs: dict = {}
        verify_all._collect_key_refs(refs, "sso_configs.config", [sso_val])
        verify_all._collect_key_refs(refs, "governed_cases.excerpts_encrypted", [excerpts_val])
        verify_all._collect_key_refs(refs, "commerce_c6z_merchant_configs.public_publishing", [pub_val])
        assert refs["sso_configs.config"] == {verify_all.KeyRef("vault", "old")}
        assert refs["governed_cases.excerpts_encrypted"] == {verify_all.KeyRef("vault", "old")}
        assert refs["commerce_c6z_merchant_configs.public_publishing"] == {verify_all.KeyRef("vault", "old")}

        monkeypatch.setenv("AGENTICORG_VAULT_KEYRING", "new:local-test-new-key,old:local-test-old-key")
        row_id = uuid.uuid4()

        new_sso, kids1 = rewrap._rewrap_nested_jsonb(
            "sso_configs.config", sso_val, only_kid=None, active_kid="new", row_id=row_id
        )
        assert kids1 == ["old"]
        assert new_sso["issuer_url"] == "https://issuer.example"
        assert new_sso["client_id"] == "cid-1"
        assert new_sso["client_secret_enc"].startswith("agko_vnew$")
        assert rewrap.decrypt_credential(new_sso["client_secret_enc"]) == "oidc-client-secret"

        new_ex, kids2 = rewrap._rewrap_nested_jsonb(
            "governed_cases.excerpts_encrypted", excerpts_val, only_kid=None, active_kid="new", row_id=row_id
        )
        assert kids2 == ["old"]
        assert new_ex[0]["excerpt_ref"] == "ex-1"
        assert new_ex[0]["text_encrypted"].startswith("agko_vnew$")
        assert rewrap.decrypt_credential(new_ex[0]["text_encrypted"]) == "sanctions passage"
        assert new_ex[1] == {"excerpt_ref": "ex-2", "sha256": "def"}

        new_pub, kids3 = rewrap._rewrap_nested_jsonb(
            "commerce_c6z_merchant_configs.public_publishing", pub_val, only_kid=None, active_kid="new", row_id=row_id
        )
        assert kids3 == ["old"]
        assert new_pub["store_name"] == "Demo"
        rec = new_pub["ucp"]["signing_keys"][0]
        assert rec["kid"] == "k1"
        assert rec["private_key_ciphertext"].startswith("agko_vnew$")
        assert rewrap.decrypt_credential(rec["private_key_ciphertext"]) == "synthetic-ucp-signing-material"

    @pytest.mark.asyncio
    async def test_rewrap_fetch_rows_applies_for_update_only_when_requested(self):
        fake_result = MagicMock(all=MagicMock(return_value=[]))
        session = MagicMock(execute=AsyncMock(return_value=fake_result))

        await rewrap._fetch_rows(
            session,
            "users.mfa_totp_secret",
            only_kid=None,
            active_kid="new",
            limit=10,
            for_update=False,
        )
        read_sql = str(session.execute.call_args.args[0])
        assert "FOR UPDATE" not in read_sql

        await rewrap._fetch_rows(
            session,
            "users.mfa_totp_secret",
            only_kid=None,
            active_kid="new",
            limit=10,
            for_update=True,
        )
        write_sql = str(session.execute.call_args.args[0])
        assert "FOR UPDATE" in write_sql

    @pytest.mark.asyncio
    async def test_rewrap_update_row_casts_nested_jsonb_columns(self):
        session = MagicMock(execute=AsyncMock())
        payload = {"issuer_url": "https://issuer.example", "client_secret_enc": "agko_vnew$ct"}
        await rewrap._update_row(session, "sso_configs.config", str(uuid.uuid4()), payload)
        stmt, params = session.execute.call_args.args
        assert "CAST(:v AS jsonb)" in str(stmt)
        assert json.loads(params["v"]) == payload


class TestRLSHardeningMigrationAndBridgePlatformSession:
    def test_v6z123_rls_hardening_migration_statements(self, monkeypatch):
        mod = importlib.import_module("migrations.versions.v6_z123_rls_hardening")
        assert len(mod.revision) <= 32
        assert mod.down_revision == "v6z122_commerce_outbox"

        executed: list[str] = []
        fake_op = MagicMock(execute=lambda sql: executed.append(" ".join(sql.split())))
        monkeypatch.setattr(mod, "op", fake_op)
        mod.upgrade()

        joined = "\n".join(executed)
        assert "ALTER TABLE knowledge_documents FORCE ROW LEVEL SECURITY" in joined
        for table in (
            "approval_steps",
            "agent_team_members",
            "workflow_state_transitions",
            "a2a_tasks",
            "report_schedules",
        ):
            assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in joined
            assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in joined
            assert f"CREATE POLICY {table}_tenant_isolation ON {table}" in joined
            assert "WITH CHECK" in next(s for s in executed if f"CREATE POLICY {table}_tenant_isolation" in s)
        assert "CREATE POLICY bridge_registry_platform_ctx ON bridge_registry FOR SELECT USING" in joined
        assert all("to_regclass(" in stmt for stmt in executed)

    @pytest.mark.asyncio
    async def test_bridge_registration_lookup_uses_platform_session(self):
        from bridge import server_handler

        assert not hasattr(server_handler, "async_session_factory")
        fake_reg = SimpleNamespace(bridge_id="b-1", tenant_id=uuid.uuid4())
        sess = MagicMock(execute=AsyncMock(return_value=_ScalarResult(fake_reg)))
        with patch.object(server_handler, "get_platform_session", _fake_session_ctx(sess)):
            reg = await server_handler._get_bridge_registration("b-1")
        assert reg is fake_reg
