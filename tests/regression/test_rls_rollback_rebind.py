# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for RLS GUC rebinding on session.rollback() and ABM CSV savepoint isolation."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import UploadFile
from sqlalchemy.exc import IntegrityError

import core.database as database

TENANT_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
COMPANY_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


class _GucTrackingSession:
    """Session double that models PostgreSQL transaction-local GUC reset on commit/rollback."""

    def __init__(self) -> None:
        self.gucs: dict[str, str] = {}
        self.guc_history: list[tuple[str, dict[str, str]]] = []
        self.commits = 0
        self.rollbacks = 0

    async def __aenter__(self) -> _GucTrackingSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, stmt: object, params: dict | None = None) -> SimpleNamespace:
        sql = str(stmt)
        if "set_config('agenticorg.tenant_id'" in sql and params:
            self.gucs["agenticorg.tenant_id"] = str(params["tenant_id"])
            self.guc_history.append(("bind_tenant", dict(self.gucs)))
        elif "set_config('agenticorg.company_id'" in sql and params:
            self.gucs["agenticorg.company_id"] = str(params["company_id"])
            self.guc_history.append(("bind_company", dict(self.gucs)))
        elif f"set_config('{database.PLATFORM_CTX_GUC}'" in sql:
            self.gucs[database.PLATFORM_CTX_GUC] = "1"
            self.guc_history.append(("bind_platform", dict(self.gucs)))
        else:
            self.guc_history.append(("query", dict(self.gucs)))
        return SimpleNamespace(scalar_one_or_none=lambda: None, scalars=lambda: SimpleNamespace(all=list))

    async def commit(self) -> None:
        self.commits += 1
        self.gucs.clear()
        self.guc_history.append(("commit", dict(self.gucs)))

    async def rollback(self) -> None:
        self.rollbacks += 1
        self.gucs.clear()
        self.guc_history.append(("rollback", dict(self.gucs)))


@pytest.mark.asyncio
async def test_get_tenant_session_rebinds_rls_gucs_after_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    session_double = _GucTrackingSession()
    monkeypatch.setattr(database, "current_session_factory", lambda: (lambda: session_double))

    async with database.get_tenant_session(TENANT_ID, COMPANY_ID) as session:
        assert session_double.gucs["agenticorg.tenant_id"] == str(TENANT_ID)
        assert session_double.gucs["agenticorg.company_id"] == str(COMPANY_ID)

        await session.rollback()

        assert session_double.rollbacks == 1
        assert session_double.gucs["agenticorg.tenant_id"] == str(TENANT_ID)
        assert session_double.gucs["agenticorg.company_id"] == str(COMPANY_ID)

        await session.execute("SELECT 1 FROM connectors")

    query_events = [gucs for kind, gucs in session_double.guc_history if kind == "query"]
    assert query_events == [
        {"agenticorg.tenant_id": str(TENANT_ID), "agenticorg.company_id": str(COMPANY_ID)}
    ]


@pytest.mark.asyncio
async def test_get_tenant_session_exception_exit_uses_raw_rollback_without_rebind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_double = _GucTrackingSession()
    monkeypatch.setattr(database, "current_session_factory", lambda: (lambda: session_double))

    with pytest.raises(RuntimeError, match="boom"):
        async with database.get_tenant_session(TENANT_ID):
            raise RuntimeError("boom")

    assert session_double.rollbacks == 1
    assert session_double.commits == 0
    assert session_double.guc_history[-1] == ("rollback", {})


@pytest.mark.asyncio
async def test_get_platform_session_rebinds_platform_guc_after_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_double = _GucTrackingSession()
    monkeypatch.setattr(database, "current_session_factory", lambda: (lambda: session_double))

    async with database.get_platform_session() as session:
        assert session_double.gucs[database.PLATFORM_CTX_GUC] == "1"

        await session.rollback()

        assert session_double.rollbacks == 1
        assert session_double.gucs[database.PLATFORM_CTX_GUC] == "1"
        await session.execute("SELECT 1 FROM tenants")

    query_events = [gucs for kind, gucs in session_double.guc_history if kind == "query"]
    assert query_events == [{database.PLATFORM_CTX_GUC: "1"}]


@pytest.mark.asyncio
async def test_get_platform_session_exception_exit_does_not_rebind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_double = _GucTrackingSession()
    monkeypatch.setattr(database, "current_session_factory", lambda: (lambda: session_double))

    with pytest.raises(ValueError, match="fail"):
        async with database.get_platform_session():
            raise ValueError("fail")

    assert session_double.rollbacks == 1
    assert session_double.guc_history[-1] == ("rollback", {})


@pytest.mark.asyncio
async def test_bind_tenant_context_accepts_uppercase_uuid() -> None:
    session_double = _GucTrackingSession()
    upper_tid = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
    await database.bind_tenant_context(session_double, upper_tid)  # type: ignore[arg-type]
    assert session_double.gucs["agenticorg.tenant_id"] == upper_tid.lower()


@pytest.mark.asyncio
async def test_abm_csv_upload_uses_savepoint_preserving_prior_rows_on_concurrent_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent IntegrityError on row 2 must not roll back row 1 or clear RLS context."""
    from api.v1 import abm

    class _SavepointSession:
        def __init__(self) -> None:
            self.committed_rows: list[object] = []
            self._staged: list[object] = []
            self.outer_rollbacks = 0
            self.savepoints_opened = 0

        async def execute(self, stmt: object, params: dict | None = None) -> SimpleNamespace:
            return SimpleNamespace(all=lambda: [])

        def add(self, obj: object) -> None:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()  # type: ignore[attr-defined]
            self._staged.append(obj)

        async def flush(self) -> None:
            latest = self._staged[-1]
            if getattr(latest, "domain", None) == "conflict.example":
                raise IntegrityError("INSERT", {}, Exception("duplicate key"))
            self.committed_rows.append(latest)

        @asynccontextmanager
        async def begin_nested(self):
            self.savepoints_opened += 1
            snapshot = len(self._staged)
            try:
                yield
            except Exception:
                del self._staged[snapshot:]
                raise

        async def rollback(self) -> None:
            self.outer_rollbacks += 1
            self.committed_rows.clear()
            self._staged.clear()

    fake_session = _SavepointSession()

    @asynccontextmanager
    async def _fake_tenant_session(tid: uuid.UUID, company_id: uuid.UUID | None = None):
        yield fake_session

    monkeypatch.setattr(abm, "get_tenant_session", _fake_tenant_session)

    csv_body = (
        b"company_name,domain,industry,revenue,tier\n"
        b"Alpha Corp,alpha.example,SaaS,10M,1\n"
        b"Conflict Corp,conflict.example,SaaS,20M,1\n"
        b"Gamma Corp,gamma.example,FinTech,30M,2\n"
    )
    upload = UploadFile(filename="accounts.csv", file=BytesIO(csv_body))

    result = await abm.upload_accounts(file=upload, tenant_id=str(TENANT_ID))

    assert fake_session.outer_rollbacks == 0
    assert fake_session.savepoints_opened == 3
    assert [getattr(r, "domain", None) for r in fake_session.committed_rows] == [
        "alpha.example",
        "gamma.example",
    ]
    assert result["created"] == 2
    assert len(result["dedup_skipped"]) == 1
    assert result["dedup_skipped"][0]["domain"] == "conflict.example"


@pytest.mark.asyncio
async def test_get_tenant_session_restores_commit_and_rollback_methods_on_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exiting get_tenant_session must restore original commit/rollback attributes."""
    session_double = _GucTrackingSession()
    orig_commit = session_double.commit
    orig_rollback = session_double.rollback

    @asynccontextmanager
    async def _factory():
        yield session_double

    monkeypatch.setattr(database, "async_session_factory", _factory)

    async with database.get_tenant_session(TENANT_ID) as s:
        assert s.commit != orig_commit
        assert s.rollback != orig_rollback

    assert session_double.commit == orig_commit
    assert session_double.rollback == orig_rollback


@pytest.mark.asyncio
async def test_get_tenant_session_tolerates_minimal_session_without_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Minimal test session doubles without a rollback attribute must still work."""

    class _MinimalSession:
        def __init__(self) -> None:
            self.executed = 0
            self.committed = 0

        async def execute(self, stmt: object, params: dict | None = None) -> None:
            self.executed += 1

        async def commit(self) -> None:
            self.committed += 1

    minimal = _MinimalSession()

    @asynccontextmanager
    async def _factory():
        yield minimal

    monkeypatch.setattr(database, "async_session_factory", _factory)

    async with database.get_tenant_session(TENANT_ID):
        pass

    assert minimal.executed == 2
    assert minimal.committed == 1

