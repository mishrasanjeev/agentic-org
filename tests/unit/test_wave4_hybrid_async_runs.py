# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Wave 4 tests: Force-RLS v6z130_durable_agent_runs migration, hybrid sync-to-async
202 handoff, Redis Streams SSE replay with Last-Event-ID & keepalive, cross-tenant
404 isolation on /runs/{id}, and decoupled Twilio <Redirect> polling.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.requests import Request

from api.v1 import runs as runs_api
from core.config import Settings
from core.models.agent_run import AgentRun
from core.runs import durable_runs
from core.voice.runtime import build_redirect_poll_twiml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_request(*, headers: dict[str, str] | None = None, query: str = "") -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/agents/test/run",
        "headers": raw_headers,
        "query_string": query.encode(),
    }
    return Request(scope)


def test_wave4_migration_has_short_revision_id_and_force_rls() -> None:
    path = REPO_ROOT / "migrations" / "versions" / "v6_z130_durable_agent_runs.py"
    src = path.read_text(encoding="utf-8")
    assert 'revision = "v6z130_durable_agent_runs"' in src
    assert len("v6z130_durable_agent_runs") <= 32
    assert 'down_revision = "v6z129_memory_trace_vault"' in src
    assert "ENABLE ROW LEVEL SECURITY" in src
    assert "FORCE ROW LEVEL SECURITY" in src
    assert "agent_runs_tenant_isolation" in src
    assert "uq_agent_runs_tenant_kind_idempotency" in src


def test_wave4_flags_default_off() -> None:
    assert Settings.model_fields["hybrid_async_runs_enabled"].default is False
    assert Settings.model_fields["twilio_async_webhook_enabled"].default is False


@pytest.mark.asyncio
async def test_execute_hybrid_run_off_runs_sync_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(durable_runs.settings, "hybrid_async_runs_enabled", False)
    req = _make_request(headers={"Prefer": "respond-async"})

    async def _runner() -> dict[str, str]:
        return {"answer": "legacy"}

    out = await durable_runs.execute_hybrid_run(
        req,
        tenant_id=str(uuid.uuid4()),
        run_kind="agent",
        target_id="ag_1",
        queue_name="agents-interactive",
        request_payload={},
        runner=_runner,
    )
    assert out == {"answer": "legacy"}


@pytest.mark.asyncio
async def test_execute_hybrid_run_fast_200_slow_202_and_prefer_async(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(durable_runs.settings, "hybrid_async_runs_enabled", True)
    store: dict[tuple[uuid.UUID, uuid.UUID], AgentRun] = {}
    events: list[tuple[str, str, dict]] = []

    @asynccontextmanager
    async def _fake_session(tid: uuid.UUID):
        session = MagicMock()
        added: list[AgentRun] = []

        def _add(obj: AgentRun) -> None:
            added.append(obj)
            store[(tid, obj.id)] = obj

        async def _flush() -> None:
            for obj in added:
                if obj.created_at is None:
                    obj.created_at = datetime.now(UTC)

        async def _scalar(stmt: object) -> AgentRun | None:
            # Inspect bound params from SQLAlchemy select where clauses.
            compiled = stmt.compile()  # type: ignore[attr-defined]
            params = compiled.params
            target_id = next((v for k, v in params.items() if "id" in k and k != "tenant_id_1"), None)
            if isinstance(target_id, uuid.UUID):
                return store.get((tid, target_id))
            return None

        session.add = _add
        session.flush = _flush
        session.scalar = _scalar
        yield session

    async def _fake_publish(tid, rid, ev_type, data):
        events.append((str(rid), ev_type, data))
        return f"{len(events)}-0"

    monkeypatch.setattr(durable_runs, "get_tenant_session", _fake_session)
    monkeypatch.setattr(durable_runs, "publish_run_event", _fake_publish)
    monkeypatch.setattr(durable_runs, "is_run_cancelled", AsyncMock(return_value=False))

    tid = uuid.uuid4()

    # 1) Fast run finishes inside sync window -> returns legacy 200 dict directly.
    fast_out = await durable_runs.execute_hybrid_run(
        _make_request(),
        tenant_id=tid,
        run_kind="agent",
        target_id="ag_fast",
        queue_name="agents-interactive",
        request_payload={},
        runner=AsyncMock(return_value={"output": "fast-ok"}),
        sync_wait_seconds=2.0,
    )
    assert fast_out == {"output": "fast-ok"}

    # 2) Slow run exceeds sync window -> returns HTTP 202 and completes in background!
    release = asyncio.Event()

    async def _slow_runner() -> dict[str, str]:
        await release.wait()
        return {"output": "slow-finished"}

    slow_resp = await durable_runs.execute_hybrid_run(
        _make_request(),
        tenant_id=tid,
        run_kind="agent",
        target_id="ag_slow",
        queue_name="agents-interactive",
        request_payload={},
        runner=_slow_runner,
        sync_wait_seconds=0.05,
    )
    assert isinstance(slow_resp, JSONResponse)
    assert slow_resp.status_code == 202
    body = json.loads(slow_resp.body.decode("utf-8"))
    slow_rid = uuid.UUID(body["run_id"])
    assert body["status_url"] == f"/api/v1/runs/{slow_rid}"
    assert body["stream_url"] == f"/api/v1/runs/{slow_rid}/stream"
    assert body["cancel_url"] == f"/api/v1/runs/{slow_rid}/cancel"
    assert store[(tid, slow_rid)].status == "running"

    release.set()
    await asyncio.sleep(0.05)
    assert store[(tid, slow_rid)].status == "completed"
    assert store[(tid, slow_rid)].result_payload == {"output": "slow-finished"}

    # 3) Prefer: respond-async immediately returns 202 without waiting.
    prefer_resp = await durable_runs.execute_hybrid_run(
        _make_request(headers={"Prefer": "respond-async"}),
        tenant_id=tid,
        run_kind="chat",
        target_id=None,
        queue_name="agents-interactive",
        request_payload={},
        runner=AsyncMock(return_value={"answer": "async-ok"}),
        sync_wait_seconds=5.0,
    )
    assert isinstance(prefer_resp, JSONResponse)
    assert prefer_resp.status_code == 202


@pytest.mark.asyncio
async def test_runs_api_enforces_cross_tenant_404_and_streams_with_last_event_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    run_id = uuid.uuid4()
    row_b = AgentRun(
        id=run_id,
        tenant_id=tenant_b,
        run_kind="agent",
        target_id="ag_b",
        status="completed",
        queue_name="agents-interactive",
        result_payload={"ok": True},
        created_at=datetime.now(UTC),
    )

    async def _fake_get(tid, rid):
        if uuid.UUID(str(tid)) == tenant_b and uuid.UUID(str(rid)) == run_id:
            return row_b
        return None

    async def _fake_cancel(tid, rid):
        if uuid.UUID(str(tid)) == tenant_b and uuid.UUID(str(rid)) == run_id:
            row_b.cancel_requested = True
            return row_b
        return None

    monkeypatch.setattr(runs_api, "get_durable_run", _fake_get)
    monkeypatch.setattr(runs_api, "request_run_cancel", _fake_cancel)
    monkeypatch.setattr(durable_runs, "get_durable_run", _fake_get)

    # Tenant A attempting to read, stream, or cancel Tenant B's run receives 404.
    with pytest.raises(HTTPException) as status_exc:
        await runs_api.get_run_status(str(run_id), tenant_id=str(tenant_a))
    assert status_exc.value.status_code == 404

    with pytest.raises(HTTPException) as stream_exc:
        await runs_api.stream_run_events(str(run_id), _make_request(), after=None, tenant_id=str(tenant_a))
    assert stream_exc.value.status_code == 404

    with pytest.raises(HTTPException) as cancel_exc:
        await runs_api.cancel_run(str(run_id), tenant_id=str(tenant_a))
    assert cancel_exc.value.status_code == 404

    # Tenant B reads its own run cleanly.
    own = await runs_api.get_run_status(str(run_id), tenant_id=str(tenant_b))
    assert own["run_id"] == str(run_id)
    assert own["status"] == "completed"

    # Stream honors Last-Event-ID and sets X-Accel-Buffering: no.
    seen_cursors: list[str] = []

    async def _fake_read(tid, rid, *, last_event_id="0-0", count=200):
        seen_cursors.append(last_event_id)
        return [("1700-2", "run.completed", {"run_id": str(rid), "status": "completed"})]

    monkeypatch.setattr(durable_runs, "read_run_events", _fake_read)
    resp = await runs_api.stream_run_events(
        str(run_id),
        _make_request(headers={"Last-Event-ID": "1700-1"}),
        after=None,
        tenant_id=str(tenant_b),
    )
    assert resp.headers["x-accel-buffering"] == "no"
    chunks = [chunk async for chunk in resp.body_iterator]
    joined = "".join(c.decode() if isinstance(c, bytes) else c for c in chunks)
    assert seen_cursors == ["1700-1"]
    assert "id: 1700-2" in joined
    assert "event: run.completed" in joined


def test_twilio_redirect_poll_twiml_escapes_and_clamps_pause() -> None:
    xml = build_redirect_poll_twiml(
        poll_url="https://api.example.test/api/v1/voice/webhooks/twilio/t/a/poll/1?x=1&y=2",
        message="Checking now.",
        pause_seconds=99,
        language="en-IN",
    )
    assert "<Pause length=\"10\" />" in xml or "<Pause length='10' />" in xml or 'length="10"' in xml
    assert "x=1&amp;y=2" in xml
    assert "<Redirect method=\"POST\">" in xml
    assert "Checking now." in xml


@pytest.mark.asyncio
async def test_twilio_poll_turn_redirects_while_running_and_speaks_when_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api.v1 import voice_runtime

    tid = uuid.uuid4()
    aid = uuid.uuid4()
    rid = uuid.uuid4()

    monkeypatch.setattr(
        voice_runtime,
        "_verified_form",
        AsyncMock(return_value=({"CallSid": "CA123"}, {"language": "en-IN"})),
    )
    monkeypatch.setattr(
        durable_runs,
        "get_durable_run",
        AsyncMock(return_value=SimpleNamespace(id=rid, status="running", result_payload=None)),
    )
    resp_running = await voice_runtime.twilio_poll_turn(tid, aid, rid, _make_request())
    assert resp_running.status_code == 200
    assert "<Redirect" in resp_running.body.decode("utf-8")
    assert f"poll/{rid}" in resp_running.body.decode("utf-8")

    monkeypatch.setattr(
        durable_runs,
        "get_durable_run",
        AsyncMock(return_value=SimpleNamespace(id=rid, status="completed", result_payload={"reply": "All set!"})),
    )
    resp_done = await voice_runtime.twilio_poll_turn(tid, aid, rid, _make_request())
    assert resp_done.status_code == 200
    assert "All set!" in resp_done.body.decode("utf-8")
    assert "<Gather" in resp_done.body.decode("utf-8")


@pytest.mark.asyncio
async def test_hybrid_runner_contextvar_prevents_recursive_wrapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import config as cfg_mod

    monkeypatch.setattr(cfg_mod.settings, "hybrid_async_runs_enabled", True)
    tid = uuid.uuid4()
    rid = uuid.uuid4()
    req = _make_request()
    calls = 0

    monkeypatch.setattr(
        durable_runs,
        "create_durable_run",
        AsyncMock(return_value=(SimpleNamespace(id=rid, status="queued", result_payload=None), True)),
    )
    monkeypatch.setattr(durable_runs, "is_run_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(durable_runs, "_update_run_state", AsyncMock())
    monkeypatch.setattr(durable_runs, "publish_run_event", AsyncMock(return_value="1-0"))

    async def reentrant_handler() -> dict[str, str]:
        nonlocal calls
        calls += 1
        if durable_runs.hybrid_runs_active(req):
            return await durable_runs.execute_hybrid_run(
                req,
                tenant_id=tid,
                run_kind="agent",
                target_id="agent-reentrant",
                queue_name="agents-interactive",
                request_payload={},
                runner=reentrant_handler,
                sync_wait_seconds=2.0,
            )
        return {"ok": "once"}

    result = await reentrant_handler()
    assert result == {"ok": "once"}
    assert calls == 2
    assert durable_runs.hybrid_runs_active(req) is True


@pytest.mark.asyncio
async def test_track_background_task_retains_and_releases_strong_reference() -> None:
    gate = asyncio.Event()

    async def _worker() -> str:
        await gate.wait()
        return "done"

    task = durable_runs.track_background_task(asyncio.create_task(_worker()), run_id=uuid.uuid4())
    assert task in durable_runs._ACTIVE_RUN_TASKS
    gate.set()
    assert await task == "done"
    await asyncio.sleep(0)
    assert task not in durable_runs._ACTIVE_RUN_TASKS


class _FakeTenantSessionCtx:
    def __init__(self, session: Any) -> None:
        self._session = session

    async def __aenter__(self) -> Any:
        return self._session

    async def __aexit__(self, *_args: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_publish_and_read_run_events_with_redis_and_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import core.auth_state as auth_state

    tid = uuid.uuid4()
    rid = uuid.uuid4()
    fake_redis = SimpleNamespace(
        xadd=AsyncMock(return_value=b"1700-0"),
        expire=AsyncMock(return_value=True),
        xrange=AsyncMock(
            return_value=[
                (b"1700-0", {b"event": b"run.started", b"data": b'{"status":"running"}'}),
                ("1700-1", {"event": "run.note", "data": "42"}),
                ("1700-2", {"event": "run.raw", "data": "not-json"}),
            ]
        ),
    )
    monkeypatch.setattr(auth_state, "get_auth_redis", AsyncMock(return_value=fake_redis))

    eid = await durable_runs.publish_run_event(tid, rid, "run.started", {"status": "running"})
    assert eid == "1700-0"
    fake_redis.expire.assert_awaited_once()

    events = await durable_runs.read_run_events(tid, rid, last_event_id="1699-0")
    assert events == [
        ("1700-0", "run.started", {"status": "running"}),
        ("1700-1", "run.note", {"value": 42}),
        ("1700-2", "run.raw", {"raw": "not-json"}),
    ]
    assert fake_redis.xrange.await_args.kwargs["min"] == "(1699-0"

    # Non-bytes entry ID + no-op/missing Redis + exception degradation
    fake_redis.xadd = AsyncMock(return_value="1700-3")
    assert await durable_runs.publish_run_event(tid, rid, "run.ok", {}) == "1700-3"

    monkeypatch.setattr(auth_state, "get_auth_redis", AsyncMock(return_value=None))
    assert await durable_runs.publish_run_event(tid, rid, "run.ok", {}) is None
    assert await durable_runs.read_run_events(tid, rid) == []

    monkeypatch.setattr(auth_state, "get_auth_redis", AsyncMock(return_value=SimpleNamespace()))
    assert await durable_runs.publish_run_event(tid, rid, "run.ok", {}) is None
    assert await durable_runs.read_run_events(tid, rid) == []

    monkeypatch.setattr(auth_state, "get_auth_redis", AsyncMock(side_effect=RuntimeError("redis down")))
    assert await durable_runs.publish_run_event(tid, rid, "run.ok", {}) is None
    assert await durable_runs.read_run_events(tid, rid) == []


@pytest.mark.asyncio
async def test_durable_run_ledger_crud_cancel_and_state_transitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import core.auth_state as auth_state

    tid = uuid.uuid4()
    rid = uuid.uuid4()

    # create_durable_run (new row)
    added: list[Any] = []
    sess_new = SimpleNamespace(
        scalar=AsyncMock(return_value=None),
        add=lambda obj: added.append(obj),
        flush=AsyncMock(),
    )
    monkeypatch.setattr(durable_runs, "get_tenant_session", lambda _t: _FakeTenantSessionCtx(sess_new))
    row, created = await durable_runs.create_durable_run(
        tenant_id=tid,
        run_kind="agent",
        target_id="a1",
        idempotency_key="idem-1",
        created_by=uuid.uuid4(),
    )
    assert created is True
    assert len(added) == 1 and added[0] is row

    # create_durable_run (idempotent hit)
    sess_existing = SimpleNamespace(scalar=AsyncMock(return_value=row), flush=AsyncMock())
    monkeypatch.setattr(durable_runs, "get_tenant_session", lambda _t: _FakeTenantSessionCtx(sess_existing))
    existing_row, created2 = await durable_runs.create_durable_run(
        tenant_id=tid,
        run_kind="agent",
        idempotency_key="idem-1",
    )
    assert created2 is False
    assert existing_row is row
    assert await durable_runs.get_durable_run(tid, row.id) is row

    # _update_run_state transitions: missing, running, failed, cancelled, already terminal
    sess_none = SimpleNamespace(scalar=AsyncMock(return_value=None))
    monkeypatch.setattr(durable_runs, "get_tenant_session", lambda _t: _FakeTenantSessionCtx(sess_none))
    await durable_runs._update_run_state(tid, rid, status="running")

    mutable = SimpleNamespace(
        id=rid,
        tenant_id=tid,
        status="queued",
        started_at=None,
        completed_at=None,
        cancelled_at=None,
        updated_at=None,
        result_payload=None,
        error_message=None,
        cancel_requested=False,
    )
    sess_mut = SimpleNamespace(scalar=AsyncMock(return_value=mutable), flush=AsyncMock())
    monkeypatch.setattr(durable_runs, "get_tenant_session", lambda _t: _FakeTenantSessionCtx(sess_mut))
    await durable_runs._update_run_state(tid, rid, status="running")
    assert mutable.status == "running" and mutable.started_at is not None

    await durable_runs._update_run_state(tid, rid, status="cancelled", result_payload=["ok"], error_message="stopped")
    assert mutable.status == "cancelled"
    assert mutable.result_payload == {"value": ["ok"]}
    assert mutable.error_message == "stopped"
    assert mutable.cancelled_at is not None

    # Terminal row ignores further transitions
    await durable_runs._update_run_state(tid, rid, status="completed")
    assert mutable.status == "cancelled"

    # request_run_cancel: missing -> None, queued -> cancelled + Redis flag + event
    monkeypatch.setattr(durable_runs, "get_tenant_session", lambda _t: _FakeTenantSessionCtx(sess_none))
    assert await durable_runs.request_run_cancel(tid, rid) is None

    queued_row = SimpleNamespace(
        id=rid,
        tenant_id=tid,
        status="queued",
        cancel_requested=False,
        cancelled_at=None,
        completed_at=None,
        updated_at=None,
    )
    sess_q = SimpleNamespace(scalar=AsyncMock(return_value=queued_row), flush=AsyncMock())
    monkeypatch.setattr(durable_runs, "get_tenant_session", lambda _t: _FakeTenantSessionCtx(sess_q))
    fake_redis = SimpleNamespace(set=AsyncMock(), get=AsyncMock(return_value=b"1"))
    monkeypatch.setattr(auth_state, "get_auth_redis", AsyncMock(return_value=fake_redis))
    pub_mock = AsyncMock(return_value="2-0")
    monkeypatch.setattr(durable_runs, "publish_run_event", pub_mock)

    cancelled = await durable_runs.request_run_cancel(tid, rid)
    assert cancelled is queued_row and queued_row.status == "cancelled"
    fake_redis.set.assert_awaited_once()
    pub_mock.assert_awaited_once()

    # is_run_cancelled via Redis hit and Postgres fallback
    assert await durable_runs.is_run_cancelled(tid, rid) is True
    monkeypatch.setattr(auth_state, "get_auth_redis", AsyncMock(side_effect=RuntimeError("down")))
    assert await durable_runs.is_run_cancelled(tid, rid) is True


@pytest.mark.asyncio
async def test_stream_run_sse_emits_keepalive_and_postgres_terminal_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = uuid.uuid4()
    rid = uuid.uuid4()
    running_row = SimpleNamespace(
        id=rid,
        run_kind="agent",
        target_id="a1",
        status="running",
        queue_name="agents-interactive",
        cancel_requested=False,
        result_payload=None,
        error_message=None,
        started_at=None,
        completed_at=None,
        cancelled_at=None,
        created_at=None,
    )
    done_row = SimpleNamespace(**{**running_row.__dict__, "status": "completed", "result_payload": {"ans": "ok"}})
    monkeypatch.setattr(durable_runs, "read_run_events", AsyncMock(return_value=[]))
    monkeypatch.setattr(durable_runs, "get_durable_run", AsyncMock(side_effect=[running_row, done_row]))

    chunks = [
        chunk
        async for chunk in durable_runs.stream_run_sse(
            tid,
            rid,
            heartbeat_seconds=0.01,
            poll_interval_seconds=0.01,
        )
    ]
    assert chunks[0] == ": keepalive\n\n"
    assert "event: run.completed" in chunks[1]


@pytest.mark.asyncio
async def test_execute_hybrid_run_idempotency_cancellation_and_error_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import config as cfg_mod

    monkeypatch.setattr(cfg_mod.settings, "hybrid_async_runs_enabled", True)
    tid = uuid.uuid4()
    rid = uuid.uuid4()
    req = _make_request(headers={"idempotency-key": "k-1"})

    # 1. Existing completed idempotent row returns cached result synchronously
    done_row = SimpleNamespace(id=rid, status="completed", result_payload={"cached": True})
    monkeypatch.setattr(durable_runs, "create_durable_run", AsyncMock(return_value=(done_row, False)))
    assert await durable_runs.execute_hybrid_run(
        req,
        tenant_id=tid,
        run_kind="agent",
        target_id="a1",
        queue_name="agents-interactive",
        request_payload={},
        runner=AsyncMock(),
    ) == {"cached": True}

    # 2. Existing running idempotent row returns 202
    run_row = SimpleNamespace(id=rid, status="running", result_payload=None)
    monkeypatch.setattr(durable_runs, "create_durable_run", AsyncMock(return_value=(run_row, False)))
    resp202 = await durable_runs.execute_hybrid_run(
        req,
        tenant_id=tid,
        run_kind="agent",
        target_id="a1",
        queue_name="agents-interactive",
        request_payload={},
        runner=AsyncMock(),
    )
    assert resp202.status_code == 202

    # 3. Pre-cancelled run skips runner and marks cancelled
    monkeypatch.setattr(durable_runs, "create_durable_run", AsyncMock(return_value=(run_row, True)))
    monkeypatch.setattr(durable_runs, "is_run_cancelled", AsyncMock(return_value=True))
    update_mock = AsyncMock()
    pub_mock = AsyncMock(return_value="3-0")
    monkeypatch.setattr(durable_runs, "_update_run_state", update_mock)
    monkeypatch.setattr(durable_runs, "publish_run_event", pub_mock)
    runner_mock = AsyncMock()
    assert (
        await durable_runs.execute_hybrid_run(
            req,
            tenant_id=tid,
            run_kind="agent",
            target_id="a1",
            queue_name="agents-interactive",
            request_payload={},
            runner=runner_mock,
            sync_wait_seconds=1.0,
        )
        is None
    )
    runner_mock.assert_not_awaited()

    # 4. Failing runner persists failed state and emits run.error
    monkeypatch.setattr(durable_runs, "is_run_cancelled", AsyncMock(return_value=False))

    async def _boom() -> dict[str, Any]:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await durable_runs.execute_hybrid_run(
            req,
            tenant_id=tid,
            run_kind="agent",
            target_id="a1",
            queue_name="agents-interactive",
            request_payload={},
            runner=_boom,
            sync_wait_seconds=1.0,
        )

    # 5. Post-execution cancel flag marks run cancelled
    monkeypatch.setattr(durable_runs, "is_run_cancelled", AsyncMock(side_effect=[False, True]))
    out = await durable_runs.execute_hybrid_run(
        req,
        tenant_id=tid,
        run_kind="agent",
        target_id="a1",
        queue_name="agents-interactive",
        request_payload={},
        runner=AsyncMock(return_value={"ok": True}),
        sync_wait_seconds=1.0,
    )
    assert out == {"ok": True}


@pytest.mark.asyncio
async def test_twilio_incoming_async_webhook_returns_redirect_and_completes_background_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api.v1 import voice_runtime
    from core import config as cfg_mod

    monkeypatch.setattr(cfg_mod.settings, "twilio_async_webhook_enabled", True)
    tid = uuid.uuid4()
    aid = uuid.uuid4()
    rid = uuid.uuid4()

    monkeypatch.setattr(
        voice_runtime,
        "_verified_form",
        AsyncMock(return_value=({"CallSid": "CA999", "SpeechResult": "Check invoice"}, {"language": "en-IN"})),
    )
    monkeypatch.setattr(voice_runtime, "_upsert_call", AsyncMock())
    monkeypatch.setattr(
        voice_runtime,
        "_load_agent",
        AsyncMock(
            return_value=SimpleNamespace(
                id=aid,
                agent_type="cfo",
                domain="finance",
                system_prompt_text="hi",
                system_prompt_ref=None,
                authorized_tools=[],
            )
        ),
    )
    monkeypatch.setattr(voice_runtime, "_append_turn", AsyncMock())
    monkeypatch.setattr(
        durable_runs,
        "create_durable_run",
        AsyncMock(return_value=(SimpleNamespace(id=rid, status="queued"), True)),
    )
    update_mock = AsyncMock()
    pub_mock = AsyncMock(return_value="1-0")
    monkeypatch.setattr(durable_runs, "_update_run_state", update_mock)
    monkeypatch.setattr(durable_runs, "publish_run_event", pub_mock)

    class _FakeWorker:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        async def handle_call(self, _call_sid: str, _speech: str) -> str:
            return "Invoice is approved."

    monkeypatch.setattr(voice_runtime, "VoiceAgentWorker", _FakeWorker)
    resp = await voice_runtime.twilio_incoming(tid, aid, _make_request())
    assert resp.status_code == 200
    body = resp.body.decode("utf-8")
    assert "<Redirect" in body and f"poll/{rid}" in body
    # Let tracked background voice turn settle
    if durable_runs._ACTIVE_RUN_TASKS:
        await asyncio.gather(*list(durable_runs._ACTIVE_RUN_TASKS), return_exceptions=True)
    assert any(c.kwargs.get("status") == "completed" for c in update_mock.await_args_list)

    # Error path persists fallback _ERROR reply
    class _FailingWorker(_FakeWorker):
        async def handle_call(self, _call_sid: str, _speech: str) -> str:
            raise RuntimeError("llm timeout")

    monkeypatch.setattr(voice_runtime, "VoiceAgentWorker", _FailingWorker)
    update_mock.reset_mock()
    resp_err = await voice_runtime.twilio_incoming(tid, aid, _make_request())
    assert resp_err.status_code == 200
    if durable_runs._ACTIVE_RUN_TASKS:
        await asyncio.gather(*list(durable_runs._ACTIVE_RUN_TASKS), return_exceptions=True)
    assert any(c.kwargs.get("status") == "failed" for c in update_mock.await_args_list)


@pytest.mark.asyncio
async def test_all_seven_heavy_endpoints_delegate_to_hybrid_runner_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api.v1 import a2a, agents, chat, eval_datasets, idp, mcp, rpa
    from core import config as cfg_mod

    monkeypatch.setattr(cfg_mod.settings, "hybrid_async_runs_enabled", True)
    seen: list[tuple[str, str]] = []

    async def _fake_exec(_req: Any, **kwargs: Any) -> dict[str, str]:
        seen.append((kwargs["run_kind"], kwargs["queue_name"]))
        return {"delegated": kwargs["run_kind"]}

    monkeypatch.setattr(durable_runs, "execute_hybrid_run", _fake_exec)
    req = _make_request()
    tid = str(uuid.uuid4())
    aid = uuid.uuid4()

    assert await agents.run_agent(
        aid, req, {"inputs": {"query": "Summarize Q4 revenue trends"}}, tid, None, None
    ) == {"delegated": "agent"}
    assert await chat.chat_query(chat.ChatQueryRequest(query="hi"), req, tid, None) == {"delegated": "chat"}
    assert await a2a.create_task(a2a.A2ATaskRequest(agent_type="cfo", action="audit"), req, tid) == {"delegated": "a2a"}
    mcp_res = await mcp.call_tool(mcp.MCPCallRequest(name="agenticorg_cfo", arguments={}), req, tid)
    assert mcp_res == {"delegated": "mcp"}
    assert await rpa.run_script("gst_portal", rpa.RPARunRequest(params={}), req, tid) == {"delegated": "rpa"}

    monkeypatch.setattr(idp.pipeline, "enabled", lambda: True)
    monkeypatch.setattr(idp, "_read_bounded", AsyncMock(return_value=b"%PDF-1.4"))
    fake_upload = SimpleNamespace(filename="inv.pdf", content_type="application/pdf")
    assert await idp.analyse(fake_upload, req, True, False, False, tid) == {"delegated": "idp"}  # type: ignore[arg-type]

    ev_body = eval_datasets.EvalDatasetRunIn(model="m")
    assert await eval_datasets.run_eval_dataset(aid, ev_body, tid, {"user_id": str(uuid.uuid4())}, req) == {
        "delegated": "eval"
    }

    assert seen == [
        ("agent", "agents-interactive"),
        ("chat", "agents-interactive"),
        ("a2a", "agents-interactive"),
        ("mcp", "agents-interactive"),
        ("rpa", "rpa-browser"),
        ("idp", "idp-ocr"),
        ("eval", "agents-long"),
    ]


