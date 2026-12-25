# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Wave 1 async resilience, event-loop safety, SSE heartbeat, and lock hygiene tests."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoScriptError

from api.v1 import a2a_interop, mcp_stream, voice_duplex
from api.v1 import status as status_mod
from core.config import settings
from core.crypto import envelope as envelope_mod
from core.crypto import tenant_secrets
from core.langgraph.runner import _aget_graph_state
from core.langgraph.streaming import RunStreamSink
from core.tool_gateway.gateway import ToolGateway
from core.tool_gateway.idempotency import IdempotencyStore
from core.tool_gateway.rate_limiter import RateLimiter

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_aget_graph_state_uses_async_aget_state_for_postgres_checkpointer():
    class _AsyncPostgresCompiledStub:
        def get_state(self, _config):
            raise asyncio.InvalidStateError("sync get_state forbidden on running loop")

        async def aget_state(self, _config):
            return SimpleNamespace(values={"hitl_trigger": "high_value", "confidence": 0.42})

    snap = await _aget_graph_state(_AsyncPostgresCompiledStub(), {"configurable": {"thread_id": "t1"}})
    assert snap.values["hitl_trigger"] == "high_value"
    assert snap.values["confidence"] == 0.42


@pytest.mark.asyncio
async def test_aget_graph_state_preserves_legacy_sync_mock_compatibility():
    fake_compiled = MagicMock()
    fake_compiled.get_state = MagicMock(return_value=SimpleNamespace(values={"tokens": 150}))

    snap = await _aget_graph_state(fake_compiled, {"configurable": {"thread_id": "t2"}})
    assert snap.values == {"tokens": 150}


@pytest.mark.asyncio
async def test_public_status_uses_async_redis_and_degrades_cleanly_on_timeout():
    async def _slow_ping():
        await asyncio.sleep(5)
        return True

    fake_async_redis = SimpleNamespace(
        ping=_slow_ping,
        lrange=AsyncMock(return_value=[]),
        get=AsyncMock(return_value=b"99.98"),
    )

    with (
        patch.object(status_mod, "_REDIS_PROBE_TIMEOUT_SECONDS", 0.02),
        patch.object(status_mod, "_check_db", new=AsyncMock(return_value=True)),
        patch.object(status_mod, "_async_redis", new=AsyncMock(return_value=fake_async_redis)),
    ):
        resp = await status_mod.public_status()

    assert resp.overall == "degraded"
    cache_svc = next(s for s in resp.services if s.name == "Cache / sessions")
    assert cache_svc.status == "degraded"
    assert resp.uptime_30d_percent == 99.98


@pytest.mark.asyncio
async def test_envelope_kms_timeout_dek_cache_and_async_offload(monkeypatch):
    calls: dict[str, list[dict]] = {"encrypt": [], "decrypt": []}

    class _TimedKmsStub:
        def encrypt(self, *, request, timeout=None):
            calls["encrypt"].append({"request": request, "timeout": timeout})
            return SimpleNamespace(ciphertext=b"wrapped:" + request["plaintext"])

        def decrypt(self, *, request, timeout=None):
            calls["decrypt"].append({"request": request, "timeout": timeout})
            return SimpleNamespace(plaintext=request["ciphertext"].removeprefix(b"wrapped:"))

    envelope_mod.clear_dek_cache()
    monkeypatch.setattr(envelope_mod, "_kms_client", _TimedKmsStub())
    kek = "projects/p/locations/l/keyRings/r/cryptoKeys/k"

    with patch.object(tenant_secrets, "_resolve_kek", new=AsyncMock(return_value=kek)):
        ct = await tenant_secrets.encrypt_for_tenant("secret-payload", uuid.uuid4())

    assert ct.startswith("env1:")
    assert len(calls["encrypt"]) == 1
    assert calls["encrypt"][0]["timeout"] == envelope_mod.KMS_RPC_TIMEOUT_SECONDS

    # First decrypt hits KMS with timeout; second hits DEK cache without calling KMS again.
    pt1 = await tenant_secrets.decrypt_for_tenant_async(ct)
    pt2 = await tenant_secrets.decrypt_for_tenant_async(ct)
    assert pt1 == "secret-payload"
    assert pt2 == "secret-payload"
    assert len(calls["decrypt"]) == 1
    assert calls["decrypt"][0]["timeout"] == envelope_mod.KMS_RPC_TIMEOUT_SECONDS

    envelope_mod.clear_dek_cache()
    pt3 = await tenant_secrets.decrypt_for_tenant_async(ct)
    assert pt3 == "secret-payload"
    assert len(calls["decrypt"]) == 2


@pytest.mark.asyncio
async def test_stream_sink_iter_sse_frames_emits_keepalive_without_cancelling_producer():
    sink = RunStreamSink(tenant_id=str(uuid.uuid4()), stream_run_id="srun_hb_test", agent_id="a1")
    producer_finished = False

    async def _slow_producer():
        nonlocal producer_finished
        await asyncio.sleep(0.08)
        await sink.emit("text.delta", {"delta": "hello"})
        producer_finished = True
        await sink.close()

    task = asyncio.create_task(_slow_producer())
    frames: list[str] = []
    async for frame in sink.iter_sse_frames(heartbeat_seconds=0.025):
        frames.append(frame)
    await task

    assert producer_finished is True
    assert any(f == ": keepalive\n\n" for f in frames)
    assert any("event: text.delta" in f and "hello" in f for f in frames)


@pytest.mark.asyncio
async def test_a2a_stream_emits_working_and_keepalive_with_no_buffering_header(monkeypatch):
    monkeypatch.setattr(settings, "a2a_streaming_enabled", True)
    monkeypatch.setattr(a2a_interop, "_A2A_SSE_HEARTBEAT_SECONDS", 0.02)

    async def _slow_internal(_body, _req):
        await asyncio.sleep(0.06)
        return {"text": "done", "metadata": {"status": "completed"}}

    monkeypatch.setattr(a2a_interop, "_run_internal_agent_message", _slow_internal)

    fake_request = SimpleNamespace(
        headers={"A2A-Version": "1.0"},
        query_params={},
        state=SimpleNamespace(
            auth_mode="internal",
            scopes=["a2a:write"],
            tenant_id=str(uuid.uuid4()),
        ),
        is_disconnected=AsyncMock(return_value=False),
    )
    body = a2a_interop.A2ASendRequest(
        message={
            "messageId": "m-1",
            "role": "ROLE_USER",
            "parts": [{"text": "check status"}],
            "metadata": {"agentType": "finance", "companyId": str(uuid.uuid4())},
        }
    )

    resp = await a2a_interop.stream_message(body, fake_request)
    assert resp.headers["x-accel-buffering"] == "no"
    chunks = [chunk async for chunk in resp.body_iterator]
    joined = "".join(c.decode() if isinstance(c, bytes) else c for c in chunks)
    assert "TASK_STATE_WORKING" in joined
    assert ": keepalive\n\n" in joined
    assert "TASK_STATE_COMPLETED" in joined
    assert joined.index("TASK_STATE_WORKING") < joined.index("TASK_STATE_COMPLETED")


@pytest.mark.asyncio
async def test_mcp_stream_sse_emits_keepalive_and_no_buffering_header(monkeypatch):
    monkeypatch.setattr(settings, "mcp_streamable_http_enabled", True)
    monkeypatch.setattr(mcp_stream, "_MCP_SSE_HEARTBEAT_SECONDS", 0.02)

    async def _slow_rpc(_rpc, *, tenant_id, user):
        await asyncio.sleep(0.06)
        return {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}

    monkeypatch.setattr(mcp_stream, "_handle_mcp_rpc", _slow_rpc)

    fake_request = SimpleNamespace(
        headers={"accept": "text/event-stream", "Mcp-Session-Id": "mcp_test_1"},
        is_disconnected=AsyncMock(return_value=False),
    )
    rpc = mcp_stream.JsonRpcRequest(jsonrpc="2.0", id=1, method="tools/list")

    resp = await mcp_stream.mcp_streamable_http(
        body=rpc,
        request=fake_request,
        tenant_id=str(uuid.uuid4()),
        user={"sub": str(uuid.uuid4())},
    )
    assert resp.headers["x-accel-buffering"] == "no"
    chunks = [chunk async for chunk in resp.body_iterator]
    joined = "".join(c.decode() if isinstance(c, bytes) else c for c in chunks)
    assert ": keepalive\n\n" in joined
    assert "event: message" in joined
    assert '"ok":true' in joined


def test_voice_duplex_barge_in_and_ping_stay_responsive_during_slow_turn(monkeypatch):
    tenant_id = uuid.uuid4()
    session_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    turn_cancelled = False

    class _FakeVoiceSession:
        engine_mode = "cascaded_governed"
        language = "en-IN"
        grant_status = "verified"
        state = "listening"
        vad = SimpleNamespace(flush_utterance=lambda: b"")

        def __init__(self, *, emit, **_kw):
            self._emit = emit

        async def process_text_turn(self, _text):
            nonlocal turn_cancelled
            try:
                await self._emit({"type": "turn.started"})
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                turn_cancelled = True
                raise

        async def trigger_barge_in(self, *, reason):
            await self._emit({"type": "barge_in.ack", "reason": reason})

        async def close(self, **_kw):
            await self._emit({"type": "session.state", "state": "closed"})

    monkeypatch.setattr(settings, "voice_duplex_enabled", True)
    monkeypatch.setattr(
        voice_duplex,
        "authenticate_voice_websocket",
        AsyncMock(
            return_value={
                "tenant_uuid": tenant_id,
                "tenant_id": str(tenant_id),
                "user_id": None,
                "claims": {},
                "scopes": ["agents:write"],
            }
        ),
    )
    monkeypatch.setattr(
        voice_duplex,
        "_load_authorized_session_row",
        AsyncMock(
            return_value=SimpleNamespace(
                id=session_id,
                agent_id=agent_id,
                company_id=None,
                thread_id=None,
                engine_mode="cascaded_governed",
                realtime_provider=None,
                language="en-IN",
                grant_status="verified",
            )
        ),
    )
    monkeypatch.setattr(voice_duplex, "_resolve_agent_config", AsyncMock(return_value={}))
    monkeypatch.setattr(voice_duplex, "VoiceSession", _FakeVoiceSession)

    app = FastAPI()
    app.include_router(voice_duplex.router, prefix="/api/v1")

    with TestClient(app) as client:
        with client.websocket_connect(f"/api/v1/ws/voice/session/{session_id}") as ws:
            assert ws.receive_json()["type"] == "session.ready"
            # Bad base64 returns structured error without disconnecting socket
            ws.send_json({"type": "audio.chunk", "audio_b64": "!!!not-base64!!!"})
            assert ws.receive_json()["code"] == "invalid_audio_b64"

            # Start slow turn, immediately send ping and barge_in while turn is sleeping
            ws.send_json({"type": "text.turn", "text": "Long query"})
            assert ws.receive_json()["type"] == "turn.started"

            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"

            ws.send_json({"type": "barge_in"})
            assert ws.receive_json()["type"] == "barge_in.ack"

            ws.send_json({"type": "session.close"})
            assert ws.receive_json()["state"] == "closed"

    assert turn_cancelled is True


@pytest.mark.asyncio
async def test_tool_gateway_idempotency_cancelled_post_dispatch_marks_indeterminate():
    store = IdempotencyStore()
    kv: dict[str, str] = {}

    async def _fake_set(key, val, ex=None, nx=False):
        if nx and key in kv:
            return False
        kv[key] = val
        return True

    async def _fake_get(key):
        return kv.get(key)

    async def _fake_setex(key, _ttl, val):
        kv[key] = val
        return True

    async def _fake_delete(key):
        kv.pop(key, None)
        return 1

    store.redis = SimpleNamespace(set=_fake_set, get=_fake_get, setex=_fake_setex, delete=_fake_delete)

    started = asyncio.Event()

    class _SlowConnector:
        async def execute_tool(self, _tool, _params):
            started.set()
            await asyncio.sleep(5)
            return {"ok": True}

    from auth.run_grants import NO_RUN_GRANT_FOR_TESTS

    gw = ToolGateway(idempotency_store=store)
    gw._connectors[("t1", None, "erp")] = _SlowConnector()

    with patch("core.tool_gateway.gateway.is_strict_runtime_env", return_value=False):
        task = asyncio.create_task(
            gw.execute(
                tenant_id="t1",
                agent_id="a1",
                agent_scopes=["tool:erp:admin"],
                connector_name="erp",
                tool_name="create_invoice",
                params={"amount": 100},
                idempotency_key="idem-cancel-1",
                run_grant=NO_RUN_GRANT_FOR_TESTS,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Key must be marked indeterminate so a blind retry gets E1009 instead of double-executing.
        stored_raw = kv[store._key("t1", "_global:idem-cancel-1")]
        assert json.loads(stored_raw).get("__idempotency_indeterminate__") is True

        retry_res = await gw.execute(
            tenant_id="t1",
            agent_id="a1",
            agent_scopes=["tool:erp:admin"],
            connector_name="erp",
            tool_name="create_invoice",
            params={"amount": 100},
            idempotency_key="idem-cancel-1",
            run_grant=NO_RUN_GRANT_FOR_TESTS,
        )
    assert retry_res["error"]["code"] == "E1009"


@pytest.mark.asyncio
async def test_rate_limiter_reloads_on_noscript_and_fails_open_on_redis_error():
    limiter = RateLimiter()
    limiter._script_sha = "sha1"
    limiter.redis = SimpleNamespace(
        evalsha=AsyncMock(side_effect=[NoScriptError("NOSCRIPT"), [1, 59.0, 0.0]]),
        script_load=AsyncMock(return_value="sha2"),
    )
    res = await limiter.check("t1", "slack")
    assert res.allowed is True
    assert limiter._script_sha == "sha2"

    # Redis outage must fail open cleanly rather than raising.
    limiter.redis = SimpleNamespace(
        evalsha=AsyncMock(side_effect=RedisConnectionError("redis down")),
        script_load=AsyncMock(),
    )
    res_outage = await limiter.check("t1", "slack")
    assert res_outage.allowed is True


def test_nginx_configs_raise_upload_limit_and_nest_unbuffered_sse_location():
    for rel in ("ui/nginx.conf", "ui/nginx.cloudrun.conf.template"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "client_max_body_size 50m;" in text, rel
        api_idx = text.index("location ^~ /api/")
        sse_idx = text.index("location ~ (:stream|/stream)$")
        api_502_idx = text.index("location @api_502")
        assert api_idx < sse_idx < api_502_idx, f"SSE regex must be nested inside ^~ /api/ in {rel}"
        sse_block = text[sse_idx:api_502_idx]
        assert "proxy_buffering off;" in sse_block, rel
        assert "proxy_read_timeout 3600s;" in sse_block, rel
        assert "X-Forwarded-Host $host;" in sse_block, rel
