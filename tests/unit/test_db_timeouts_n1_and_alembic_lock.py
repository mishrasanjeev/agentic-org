# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Unit tests for Phase 3 DB timeouts, batched policy queries, API-key write throttling,
deleted-agent billing exclusion, global feature-flag unique index, and Alembic advisory lock.
"""

from __future__ import annotations

import importlib.util
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bcrypt
import pytest

from api.v1 import approval_policies as policies_api
from api.websocket import feed as ws_feed
from auth import grantex_middleware as gm
from core import database as db_mod
from core.billing import usage_tracker
from core.models.feature_flag import FeatureFlag
from scripts import alembic_migrate

REPO_ROOT = Path(__file__).resolve().parents[2]


def _fake_tenant_session(session):
    @asynccontextmanager
    async def _ctx(*_args, **_kwargs):
        yield session

    return _ctx


class _ScalarsResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return SimpleNamespace(all=lambda: self._rows)

    def scalar_one(self):
        return self._rows


class TestDatabaseSessionTimeouts:
    def test_engine_connect_args_defaults_empty_and_emits_server_settings_when_enabled(self) -> None:
        off_cfg = SimpleNamespace(
            db_session_timeouts_enabled=False,
            db_statement_timeout_ms=30000,
            db_lock_timeout_ms=10000,
            db_idle_in_transaction_session_timeout_ms=60000,
        )
        assert db_mod._engine_connect_args(off_cfg) == {}

        on_cfg = SimpleNamespace(
            db_session_timeouts_enabled=True,
            db_statement_timeout_ms=25000,
            db_lock_timeout_ms=5000,
            db_idle_in_transaction_session_timeout_ms=45000,
        )
        assert db_mod._engine_connect_args(on_cfg) == {
            "server_settings": {
                "statement_timeout": "25000",
                "lock_timeout": "5000",
                "idle_in_transaction_session_timeout": "45000",
            }
        }

        zero_cfg = SimpleNamespace(
            db_session_timeouts_enabled=True,
            db_statement_timeout_ms=0,
            db_lock_timeout_ms=0,
            db_idle_in_transaction_session_timeout_ms=0,
        )
        assert db_mod._engine_connect_args(zero_cfg) == {}


class TestApprovalPoliciesBatchedQuery:
    @pytest.mark.asyncio
    async def test_list_policies_loads_all_steps_in_one_batched_query(self) -> None:
        tid = uuid.uuid4()
        p1_id, p2_id = uuid.uuid4(), uuid.uuid4()
        policies = [
            SimpleNamespace(
                id=p1_id,
                tenant_id=tid,
                name="Policy A",
                description="desc A",
                workflow_id=None,
                agent_id=None,
            ),
            SimpleNamespace(
                id=p2_id,
                tenant_id=tid,
                name="Policy B",
                description="desc B",
                workflow_id=None,
                agent_id=None,
            ),
        ]
        steps = [
            SimpleNamespace(
                id=uuid.uuid4(),
                policy_id=p1_id,
                sequence=1,
                approver_role="cfo",
                quorum_required=1,
                quorum_total=1,
                mode="sequential",
                condition=None,
                step_metadata={},
            ),
            SimpleNamespace(
                id=uuid.uuid4(),
                policy_id=p2_id,
                sequence=1,
                approver_role="ceo",
                quorum_required=1,
                quorum_total=1,
                mode="sequential",
                condition=None,
                step_metadata={},
            ),
        ]

        session = SimpleNamespace(
            execute=AsyncMock(side_effect=[_ScalarsResult(policies), _ScalarsResult(steps)])
        )
        with patch.object(policies_api, "get_tenant_session", _fake_tenant_session(session)):
            result = await policies_api.list_policies(tenant_id=str(tid))

        # Exactly 2 queries total (1 for policies + 1 batched IN query for all steps), never N+1.
        assert session.execute.await_count == 2
        assert len(result) == 2
        assert len(result[0].steps) == 1
        assert result[0].steps[0].approver_role == "cfo"
        assert result[1].steps[0].approver_role == "ceo"

        # Empty policy list short-circuits after 1 query.
        empty_session = SimpleNamespace(execute=AsyncMock(return_value=_ScalarsResult([])))
        with patch.object(policies_api, "get_tenant_session", _fake_tenant_session(empty_session)):
            assert await policies_api.list_policies(tenant_id=str(tid)) == []
        assert empty_session.execute.await_count == 1


class TestApiKeyLastUsedThrottlingAndBillingActiveAgents:
    @pytest.mark.asyncio
    async def test_ws_api_key_auth_throttles_recent_last_used_writes(self) -> None:
        tid = uuid.uuid4()
        token = "ao_sk_" + "a" * 40
        key_hash = bcrypt.hashpw(token.encode(), bcrypt.gensalt(rounds=4)).decode()

        fresh_key = SimpleNamespace(
            id=uuid.uuid4(),
            tenant_id=tid,
            prefix=token[:12],
            key_hash=key_hash,
            scopes=["agents:read"],
            expires_at=None,
            last_used_at=datetime.now(UTC) - timedelta(seconds=5),
        )
        stale_key = SimpleNamespace(
            id=uuid.uuid4(),
            tenant_id=tid,
            prefix=token[:12],
            key_hash=key_hash,
            scopes=["agents:read"],
            expires_at=None,
            last_used_at=datetime.now(UTC) - timedelta(seconds=120),
        )

        # Recent last_used_at (< 60s): skips write session completely.
        read_sess = SimpleNamespace(execute=AsyncMock(return_value=_ScalarsResult([fresh_key])))
        write_sess = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
        with (
            patch.object(ws_feed, "get_platform_session", _fake_tenant_session(read_sess)),
            patch.object(ws_feed, "get_tenant_session", _fake_tenant_session(write_sess)),
        ):
            claims = await ws_feed._claims_from_api_key(token)
        assert claims["agenticorg:tenant_id"] == str(tid)
        write_sess.execute.assert_not_awaited()

        # Stale last_used_at (>= 60s): refreshes last_used_at once.
        read_sess2 = SimpleNamespace(execute=AsyncMock(return_value=_ScalarsResult([stale_key])))
        write_sess2 = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
        with (
            patch.object(ws_feed, "get_platform_session", _fake_tenant_session(read_sess2)),
            patch.object(ws_feed, "get_tenant_session", _fake_tenant_session(write_sess2)),
        ):
            await ws_feed._claims_from_api_key(token)
        write_sess2.execute.assert_awaited_once()
        write_sess2.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_http_middleware_api_key_auth_throttles_recent_last_used_writes(self) -> None:
        tid = uuid.uuid4()
        token = "ao_sk_" + "b" * 40
        key_hash = bcrypt.hashpw(token.encode(), bcrypt.gensalt(rounds=4)).decode()
        fresh_key = SimpleNamespace(
            id=uuid.uuid4(),
            tenant_id=tid,
            name="ci-key",
            prefix=token[:12],
            key_hash=key_hash,
            scopes=["agents:read"],
            expires_at=None,
            last_used_at=datetime.now(UTC) - timedelta(seconds=10),
        )
        read_sess = SimpleNamespace(execute=AsyncMock(return_value=_ScalarsResult([fresh_key])))
        write_sess = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
        middleware = gm.GrantexAuthMiddleware(app=AsyncMock())
        req = SimpleNamespace(
            state=SimpleNamespace(),
            headers={},
            url=SimpleNamespace(path="/api/v1/agents"),
            method="GET",
        )
        call_next = AsyncMock(return_value="ok")
        with (
            patch.object(db_mod, "get_platform_session", _fake_tenant_session(read_sess)),
            patch.object(db_mod, "get_tenant_session", _fake_tenant_session(write_sess)),
            patch.object(middleware, "_clear_failures_or_503", AsyncMock(return_value=None)),
            patch.object(middleware, "_continue", AsyncMock(return_value="ok")),
        ):
            res = await middleware._handle_api_key(req, call_next, token, "198.51.100.1")
        assert res == "ok"
        write_sess.execute.assert_not_awaited()

        # Stale last_used_at (>= 60s): writes refreshed last_used_at once.
        stale_key = SimpleNamespace(**{**fresh_key.__dict__, "last_used_at": None})
        read_sess2 = SimpleNamespace(execute=AsyncMock(return_value=_ScalarsResult([stale_key])))
        write_sess2 = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
        with (
            patch.object(db_mod, "get_platform_session", _fake_tenant_session(read_sess2)),
            patch.object(db_mod, "get_tenant_session", _fake_tenant_session(write_sess2)),
            patch.object(middleware, "_clear_failures_or_503", AsyncMock(return_value=None)),
            patch.object(middleware, "_continue", AsyncMock(return_value="ok")),
        ):
            res2 = await middleware._handle_api_key(req, call_next, token, "198.51.100.1")
        assert res2 == "ok"
        write_sess2.execute.assert_awaited_once()
        write_sess2.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_count_active_agents_excludes_both_retired_and_deleted(self) -> None:
        tid = uuid.uuid4()
        captured_sql: list[str] = []

        async def _fake_exec(stmt, params=None):
            captured_sql.append(str(stmt))
            return _ScalarsResult(4)

        session = SimpleNamespace(execute=_fake_exec)
        with patch.object(db_mod, "get_tenant_session", _fake_tenant_session(session)):
            count = await usage_tracker.count_active_agents(str(tid))
        assert count == 4
        assert "NOT IN ('retired', 'deleted')" in captured_sql[0]


class TestGlobalFeatureFlagUniqueAndAlembicAdvisoryLock:
    def test_feature_flag_model_and_migration_v6z124_declare_global_partial_unique_index(self) -> None:
        index_names = {idx.name for idx in FeatureFlag.__table__.indexes}
        assert "ux_feature_flags_global_key" in index_names

        mig_path = REPO_ROOT / "migrations" / "versions" / "v6_z124_feature_flag_global_unique.py"
        spec = importlib.util.spec_from_file_location("v6z124", mig_path)
        assert spec is not None and spec.loader is not None
        mig = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mig)
        assert mig.revision == "v6z124_feature_flag_global_uq"
        assert len(mig.revision) <= 32
        assert mig.down_revision == "v6z123_rls_hardening"

        executed: list[str] = []
        mig.op = SimpleNamespace(execute=lambda sql: executed.append(" ".join(str(sql).split())))
        mig.upgrade()
        assert any("DELETE FROM feature_flags" in s and "tenant_id IS NULL" in s for s in executed)
        assert any(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_feature_flags_global_key" in s and "WHERE tenant_id IS NULL" in s
            for s in executed
        )

        executed.clear()
        mig.downgrade()
        assert any("DROP INDEX IF EXISTS ux_feature_flags_global_key" in s for s in executed)

    def test_alembic_migrate_holds_distinct_session_advisory_lock_even_on_error(self) -> None:
        env_src = (REPO_ROOT / "migrations" / "env.py").read_text(encoding="utf-8")
        assert "MIGRATION_ADVISORY_LOCK = 4815162342" in env_src
        assert alembic_migrate.MIGRATE_WRAPPER_ADVISORY_LOCK != 4815162342

        calls: list[tuple[str, dict]] = []

        class _LockConn:
            def execution_options(self, **_kw):
                return self

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, stmt, params):
                calls.append((str(stmt), dict(params)))

        fake_engine = SimpleNamespace(connect=lambda: _LockConn())
        with pytest.raises(RuntimeError, match="boom"):
            with alembic_migrate._migration_advisory_lock(fake_engine):
                assert len(calls) == 1
                assert "pg_advisory_lock" in calls[0][0]
                assert calls[0][1]["key"] == alembic_migrate.MIGRATE_WRAPPER_ADVISORY_LOCK
                raise RuntimeError("boom")

        assert len(calls) == 2
        assert "pg_advisory_unlock" in calls[1][0]
        assert calls[1][1]["key"] == alembic_migrate.MIGRATE_WRAPPER_ADVISORY_LOCK


@pytest.mark.parametrize(
    ("tables", "expect_stamp", "expect_error"),
    [
        (["alembic_version", "connector_configs"], False, False),
        (["connector_configs"], True, False),
        ([], False, False),
        (["mystery_table"], False, True),
    ],
)
def test_alembic_migrate_main_branches_run_under_advisory_lock(
    monkeypatch: pytest.MonkeyPatch,
    tables: list[str],
    expect_stamp: bool,
    expect_error: bool,
) -> None:
    import contextlib

    import scripts.alembic_migrate as alembic_migrate

    events: list[str] = []

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeEngine:
        def connect(self):
            return _FakeConn()

    @contextlib.contextmanager
    def _fake_lock(_engine):
        events.append("lock_enter")
        try:
            yield
        finally:
            events.append("lock_exit")

    class _FakeInspector:
        def get_table_names(self) -> list[str]:
            return tables

    monkeypatch.setattr(alembic_migrate, "_sync_url", lambda: "postgresql://u:p@h/db")
    monkeypatch.setattr(alembic_migrate, "create_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(alembic_migrate, "_migration_advisory_lock", _fake_lock)
    monkeypatch.setattr(alembic_migrate, "inspect", lambda _conn: _FakeInspector())
    monkeypatch.setattr(alembic_migrate, "_alembic_cfg", lambda: object())
    monkeypatch.setattr(
        alembic_migrate.command,
        "stamp",
        lambda _cfg, rev: events.append(f"stamp:{rev}"),
    )
    monkeypatch.setattr(
        alembic_migrate,
        "_upgrade_head_and_verify",
        lambda _cfg, _eng, msg: events.append(f"upgrade:{msg}"),
    )

    if expect_error:
        with pytest.raises(RuntimeError, match="Refusing to guess"):
            alembic_migrate.main()
        assert events == ["lock_enter", "lock_exit"]
    else:
        assert alembic_migrate.main() == 0
        assert events[0] == "lock_enter"
        assert events[-1] == "lock_exit"
        if expect_stamp:
            assert any(e.startswith("stamp:") for e in events)
        assert any(e.startswith("upgrade:") for e in events)
