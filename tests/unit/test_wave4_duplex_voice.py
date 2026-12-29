# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Wave 4 tests: Duplex VoiceSession, VAD, Barge-In, S2S Realtime, DTMF Step-Up, Twilio Streams, and Indic Redaction."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from api.deps import get_current_tenant
from api.v1 import voice_duplex
from core.ai_providers.resolver import ProviderNotConfigured, ResolvedCredential
from core.config import settings
from core.models.voice_session import VoiceSessionRecord
from core.speech import redaction
from core.voice.livekit_agent import VoiceAgentWorker, livekit_webrtc_configured, mint_livekit_room_token
from core.voice.runtime import build_stream_twiml
from core.voice.session import (
    GeminiLiveAdapter,
    OpenAIRealtimeAdapter,
    VoiceSession,
    build_twilio_stream_token,
    decrypt_session_turns,
    filler_phrase_for_locale,
    resolve_realtime_s2s_adapter,
    verify_twilio_stream_token,
)
from core.voice.stt import STTResult
from core.voice.tts import TTSAudioChunk
from core.voice.vad import (
    VoiceActivityDetector,
    decode_mulaw_to_pcm16,
    encode_pcm16_to_mulaw,
    estimate_semantic_turn_completeness,
    extract_pcm16_from_wav,
    resample_pcm16,
    wrap_pcm16_as_wav,
)


def _sine_pcm16(
    *, duration_ms: int = 300, sample_rate: int = 16000, freq_hz: float = 440.0, amp: float = 9000.0
) -> bytes:
    n = int(sample_rate * duration_ms / 1000)
    t = np.arange(n, dtype=np.float32) / float(sample_rate)
    samples = (amp * np.sin(2.0 * np.pi * freq_hz * t)).astype("<i2")
    return samples.tobytes()


def _silence_pcm16(*, duration_ms: int = 600, sample_rate: int = 16000) -> bytes:
    n = int(sample_rate * duration_ms / 1000)
    return np.zeros(n, dtype="<i2").tobytes()


def test_vad_g711_mulaw_resampling_semantic_eot_and_barge_in() -> None:
    pcm_orig = _sine_pcm16(duration_ms=100, sample_rate=16000)
    pcm_8k = resample_pcm16(pcm_orig, src_rate=16000, dst_rate=8000)
    assert len(pcm_8k) == len(pcm_orig) // 2

    mulaw = encode_pcm16_to_mulaw(pcm_8k)
    assert len(mulaw) == len(pcm_8k) // 2
    decoded_8k = decode_mulaw_to_pcm16(mulaw)
    pcm_16k = resample_pcm16(decoded_8k, src_rate=8000, dst_rate=16000)
    assert len(pcm_16k) == len(pcm_orig)
    assert decode_mulaw_to_pcm16(b"") == b""
    assert encode_pcm16_to_mulaw(b"") == b""

    wav_bytes = wrap_pcm16_as_wav(pcm_orig, sample_rate=16000)
    extracted_pcm, extracted_rate = extract_pcm16_from_wav(wav_bytes)
    assert extracted_rate == 16000 and extracted_pcm == pcm_orig

    # Semantic end-of-turn scoring across English, Hindi, and Hinglish
    assert estimate_semantic_turn_completeness("") == 0.0
    assert estimate_semantic_turn_completeness("I want to check invoice and") <= 0.3
    assert estimate_semantic_turn_completeness("Mera payment status batao matlab") <= 0.3
    assert estimate_semantic_turn_completeness("What is our Q3 GST reconciliation balance?") >= 0.8
    assert estimate_semantic_turn_completeness("मेरा चालान स्टेटस क्या है।") >= 0.8

    # Stateful 20ms VAD: speech_started -> eager_eot -> confirmed_eot
    vad = VoiceActivityDetector(sample_rate=16000)
    speech_events = vad.process_pcm16(_sine_pcm16(duration_ms=240))
    assert any(e.kind == "speech_started" for e in speech_events)

    eot_events = vad.process_pcm16(_silence_pcm16(duration_ms=420), interim_transcript="Show my balance?")
    kinds = [e.kind for e in eot_events]
    assert "eager_eot" in kinds
    assert "confirmed_eot" in kinds

    # Barge-in requires >220ms sustained voice while agent is speaking (ignores 100ms transient noise)
    vad.reset()
    short_cough = vad.process_pcm16(_sine_pcm16(duration_ms=100), is_agent_speaking=True)
    assert not any(e.kind == "barge_in" for e in short_cough)

    vad.reset()
    sustained_barge = vad.process_pcm16(_sine_pcm16(duration_ms=280), is_agent_speaking=True)
    assert any(e.kind == "barge_in" for e in sustained_barge)


def test_multilingual_indic_spoken_digits_aadhaar_account_pan_and_gstin_redaction() -> None:
    # Valid Verhoeff 12-digit Aadhaar: 234123412346 (let's compute a Verhoeff-valid 12-digit number)
    base11 = "23456789012"
    valid_aadhaar = ""
    for check_digit in "0123456789":
        if redaction.verhoeff(base11 + check_digit):
            valid_aadhaar = base11 + check_digit
            break
    assert len(valid_aadhaar) == 12 and redaction.verhoeff(valid_aadhaar)

    # Hindi transliterated spoken OTP + Devanagari OTP + Aadhaar + Bank Account + PAN + GSTIN
    hindi_otp_text = "mera otp hai chaar paanch chhah saat aur pan ABCDE1234F aur gstin 27AABCU9603R1ZM"
    masked_text, cut_items = redaction.redact_text(hindi_otp_text)
    assert "[OTP REDACTED]" in masked_text
    assert "[PAN REDACTED]" in masked_text
    assert "[GSTIN REDACTED]" in masked_text
    assert "chaar paanch" not in masked_text
    assert "ABCDE1234F" not in masked_text
    assert "27AABCU9603R1ZM" not in masked_text
    cut_kinds = {c["kind"] for c in cut_items}
    assert {"otp", "pan", "gstin"}.issubset(cut_kinds)

    devanagari_text = (
        f"मेरा आधार {valid_aadhaar[:4]} {valid_aadhaar[4:8]} {valid_aadhaar[8:]} "
        "और खाता संख्या नौ आठ सात छह पाँच चार तीन दो एक शून्य"
    )
    masked_dev, cut_dev = redaction.redact_text(devanagari_text)
    assert f"[AADHAAR ****{valid_aadhaar[-4:]}]" in masked_dev
    assert "[ACCOUNT ****3210]" in masked_dev
    assert {c["kind"] for c in cut_dev} == {"aadhaar", "account"}


@pytest.mark.asyncio
async def test_voice_agent_worker_fixes_session_id_and_handles_hitl_gracefully(monkeypatch) -> None:
    captured_inputs: list[dict[str, Any]] = []

    async def fake_run_agent(**kwargs):
        captured_inputs.append(kwargs["task_input"])
        if "wire transfer" in kwargs["task_input"]["inputs"]["transcript"]:
            return {
                "status": "hitl_triggered",
                "hitl_reason": "high-value treasury approval",
                "hitl_item_id": "99887766-1111-2222-3333-444455556666",
            }
        return {"status": "completed", "output": {"response": "Balance is healthy."}}

    monkeypatch.setattr("core.langgraph.runner.run_agent", fake_run_agent)

    worker = VoiceAgentWorker({"agent_id": "ag-1", "tenant_id": str(uuid.uuid4())}, grant_token="gx_tok")
    reply1 = await worker.handle_call("CA_TWILIO_SID_99", "Check balance")
    assert reply1 == "Balance is healthy."
    # Verified fix: session_id uses the actual provider CallSid, never id(session) memory address
    assert captured_inputs[-1]["context"]["session_id"] == "CA_TWILIO_SID_99"

    reply_hitl = await worker.handle_call(SimpleNamespace(sid="CA_SID_100"), "Approve wire transfer")
    assert "high-value treasury approval" in reply_hitl
    assert "99887766" in reply_hitl

    # LiveKit room JWT minting when configured vs unconfigured
    monkeypatch.setattr(settings, "livekit_url", "")
    assert livekit_webrtc_configured() is False
    assert mint_livekit_room_token(session_id="s1", tenant_id="t1", participant_identity="u1") is None

    monkeypatch.setattr(settings, "livekit_url", "wss://livekit.example.com")
    monkeypatch.setattr(settings, "livekit_api_key", "stub")
    monkeypatch.setattr(settings, "livekit_api_secret", "a" * 32)
    bundle = mint_livekit_room_token(
        session_id="sess-42",
        tenant_id="11112222-3333-4444-5555-666677778888",
        participant_identity="user-1",
        agent_id="agent-1",
        thread_id="thread-1",
    )
    assert bundle is not None
    assert bundle["url"] == "wss://livekit.example.com"
    assert bundle["room"].startswith("ao-voice-11112222-sess-42")
    assert len(bundle["token"].split(".")) == 3


@pytest.mark.asyncio
async def test_voice_session_cascaded_barge_in_truncation_dtmf_step_up_and_hitl(monkeypatch) -> None:
    tenant_id = uuid.uuid4()
    session_id = uuid.uuid4()
    emitted: list[dict[str, Any]] = []

    async def emit(ev: dict[str, Any]) -> None:
        emitted.append(ev)

    monkeypatch.setattr("core.voice.session.encrypt_for_tenant", AsyncMock(side_effect=lambda s, t: f"enc:{s}"))
    monkeypatch.setattr("core.voice.session.decrypt_for_tenant", lambda c: c.removeprefix("enc:"))

    stored_row = VoiceSessionRecord(
        id=session_id,
        tenant_id=tenant_id,
        engine_mode="cascaded_governed",
        transport="websocket",
        language="hi-Latn",
        status="open",
        grant_status="unverified",
        transcript_ciphertext="enc:[]",
    )

    class FakeDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: stored_row)

    monkeypatch.setattr("core.voice.session.get_tenant_session", lambda tid: FakeDB())

    # 1. Slow TTS stream so we can trigger <80ms barge-in after sentence 0 and verify text_spoken truncation!
    async def slow_tts_stream(*args, **kwargs):
        yield TTSAudioChunk(
            audio_bytes=b"MP3_SENTENCE_0",
            mime_type="audio/mpeg",
            sentence_index=0,
            text_segment="First sentence was spoken aloud.",
            engine="sarvam",
        )
        await asyncio.sleep(0.35)
        yield TTSAudioChunk(
            audio_bytes=b"MP3_SENTENCE_1",
            mime_type="audio/mpeg",
            sentence_index=1,
            text_segment="Second sentence must be cut by barge-in.",
            engine="sarvam",
        )

    async def fake_run_agent(**kwargs):
        await asyncio.sleep(0.05)
        tx = kwargs["task_input"]["inputs"]["transcript"]
        if "payout" in tx:
            return {
                "status": "hitl_triggered",
                "hitl_reason": "payout threshold exceeded",
                "hitl_item_id": str(uuid.uuid4()),
            }
        return {
            "status": "completed",
            "output": {"response": "First sentence was spoken aloud. Second sentence must be cut by barge-in."},
        }

    monkeypatch.setattr("core.voice.session.stream_speech_chunks", slow_tts_stream)
    monkeypatch.setattr("core.langgraph.runner.run_agent", fake_run_agent)

    vs = VoiceSession(
        session_id=session_id,
        tenant_id=tenant_id,
        agent_config={"agent_id": "ag-voice", "authorized_tools": ["payments:execute", "knowledge:read"]},
        emit=emit,
        language="hi-Latn",
        grant_verified=False,
        filler_delay_seconds=0.01,
    )
    assert "Ek moment" in filler_phrase_for_locale("hi-Latn")

    # Launch turn concurrently, wait for first sentence audio.delta, then barge in!
    vs._active_turn_task = asyncio.create_task(vs.process_text_turn("mera otp hai 4 5 6 7 check status"))
    for _ in range(30):
        if any(e.get("type") == "audio.delta" for e in emitted):
            break
        await asyncio.sleep(0.01)

    barge_res = await vs.trigger_barge_in(reason="caller_interrupted")
    assert barge_res["flush_ms"] < 80.0
    assert barge_res["barge_in_count"] == 1
    assert barge_res["text_spoken"] == "First sentence was spoken aloud."
    assert any(e.get("type") == "audio.clear" for e in emitted)
    assert any(e.get("type") == "tool.filler" for e in emitted)
    # Pre-LLM spoken OTP was redacted before reaching LLM or transcript
    user_turn = next(t for t in vs.turns if t["role"] == "user")
    assert "[OTP REDACTED]" in user_turn["text"]
    agent_turn = next(t for t in vs.turns if t["role"] == "agent")
    assert agent_turn["barge_in_truncated"] is True
    assert agent_turn["text_spoken"] == "First sentence was spoken aloud."
    assert "Second sentence" not in agent_turn["text"]

    # 2. Isolated DTMF keypad step-up verification (digits NEVER enter turns or transcripts!)
    challenge_id = vs.issue_dtmf_step_up_challenge("8426")
    assert challenge_id.startswith("stepup_")
    assert vs.grant_status == "step_up_pending"

    # Wrong code first -> verification_failed
    for d in ("1", "1", "1", "1", "#"):
        res_d = await vs.handle_dtmf(d)
    assert res_d["verified"] is False

    # Re-issue and enter 9 * (clear) then 8 4 2 6 #
    vs.issue_dtmf_step_up_challenge("8426")
    await vs.handle_dtmf("9")
    cleared = await vs.handle_dtmf("*")
    assert cleared["action"] == "cleared"
    for d in ("8", "4", "2", "6"):
        await vs.handle_dtmf(d)
    verified = await vs.handle_dtmf("#", on_verified_mint_grant=AsyncMock(return_value="gx_stepup_minted"))
    assert verified["verified"] is True
    assert vs.grant_status == "verified"
    assert vs.grant_token == "gx_stepup_minted"
    # Strip timestamp metadata so microsecond suffixes (e.g. ".958426+00:00")
    # cannot collide with the 4-digit test PIN.
    timestamp_keys = {"at", "timestamp", "ts"}
    turns_without_timestamps = [{k: v for k, v in t.items() if k not in timestamp_keys} for t in vs.turns]
    emitted_without_timestamps = [{k: v for k, v in e.items() if k not in timestamp_keys} for e in emitted]
    assert "8426" not in json.dumps(turns_without_timestamps)
    assert "8426" not in json.dumps(emitted_without_timestamps)

    # 3. HITL warm transfer turn
    hitl_out = await vs.process_text_turn("Execute vendor payout now")
    assert hitl_out["status"] == "hitl_triggered"
    assert vs.state == "transferred"
    assert any(e.get("type") == "hitl.transfer" for e in emitted)

    # Decrypt persisted turns round-trip
    decrypted = decrypt_session_turns(tenant_id, stored_row.transcript_ciphertext)
    assert len(decrypted) >= 4

    closed = await vs.close()
    assert closed["status"] == "closed"


@pytest.mark.asyncio
async def test_s2s_realtime_openai_and_gemini_adapters_route_tools_through_gateway(monkeypatch) -> None:
    tenant_id = uuid.uuid4()
    pcm_sample = _sine_pcm16(duration_ms=120)
    b64_pcm = base64.b64encode(pcm_sample).decode("ascii")
    openai_calls = 0
    gemini_calls = 0

    class FakeRealtimeHttpClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            from urllib.parse import urlparse

            nonlocal openai_calls, gemini_calls
            if (urlparse(url).hostname or "") == "api.openai.com":
                openai_calls += 1
                if openai_calls == 1:
                    return httpx.Response(
                        200,
                        json={
                            "input_transcript": "Check ledger balance",
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "tool_calls": [
                                            {
                                                "id": "call_1",
                                                "function": {"name": "knowledge:read", "arguments": '{"q":"ledger"}'},
                                            }
                                        ],
                                    }
                                }
                            ],
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "input_transcript": "Check ledger balance",
                        "choices": [
                            {
                                "message": {
                                    "audio": {
                                        "transcript": "Your ledger balance is reconciled.",
                                        "data": b64_pcm,
                                    }
                                }
                            }
                        ],
                    },
                )

            gemini_calls += 1
            if gemini_calls == 1:
                return httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {"functionCall": {"name": "knowledge:read", "args": {"q": "gst"}}},
                                    ]
                                }
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"text": "Gemini Live verified GST ledger."},
                                    {"inlineData": {"mimeType": "audio/pcm", "data": b64_pcm}},
                                ]
                            }
                        }
                    ]
                },
            )

    monkeypatch.setattr("core.voice.session.build_pinned_async_transport", lambda **kw: None)
    monkeypatch.setattr("core.voice.session.httpx.AsyncClient", FakeRealtimeHttpClient)

    async def fake_cred(tid, prov, kind):
        if prov in {"realtime_openai", "realtime_gemini"}:
            return ResolvedCredential(secret="rt-secret", provider=prov, kind=kind, source="tenant")
        raise ProviderNotConfigured(prov)

    monkeypatch.setattr("core.voice.session.get_provider_credential", fake_cred)

    oa_adapter = await resolve_realtime_s2s_adapter(tenant_id, preferred_provider="realtime_openai")
    assert isinstance(oa_adapter, OpenAIRealtimeAdapter)
    tool_exec = AsyncMock(return_value={"balance": "INR 4,50,000"})
    oa_res = await oa_adapter.execute_audio_turn(
        tenant_id=tenant_id,
        agent_config={"authorized_tools": ["knowledge:read"]},
        pcm16_bytes=pcm_sample,
        language="en-IN",
        grant_token="gx_1",
        grant_verified=True,
        tool_executor=tool_exec,
    )
    assert oa_res.response_text == "Your ledger balance is reconciled."
    assert len(oa_res.audio_chunks) == 1
    assert oa_res.tool_calls[0]["tool"] == "knowledge:read"
    tool_exec.assert_awaited_once_with("knowledge:read", {"q": "ledger"})

    gm_adapter = await resolve_realtime_s2s_adapter(tenant_id, preferred_provider="realtime_gemini")
    assert isinstance(gm_adapter, GeminiLiveAdapter)
    gm_res = await gm_adapter.execute_audio_turn(
        tenant_id=tenant_id,
        agent_config={"authorized_tools": ["knowledge:read"]},
        pcm16_bytes=pcm_sample,
        language="en-IN",
        grant_token="gx_1",
        grant_verified=True,
        tool_executor=tool_exec,
    )
    assert "Gemini Live verified" in gm_res.response_text
    assert len(gm_res.audio_chunks) == 1

    # VoiceSession in s2s_realtime mode executes adapter and records turn
    monkeypatch.setattr("core.voice.session.encrypt_for_tenant", AsyncMock(return_value="enc:[]"))
    monkeypatch.setattr(
        "core.voice.session.get_tenant_session",
        lambda tid: SimpleNamespace(
            __aenter__=AsyncMock(
                return_value=SimpleNamespace(
                    execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None))
                )
            ),
            __aexit__=AsyncMock(return_value=False),
        ),
    )
    s2s_events: list[dict[str, Any]] = []
    vs_s2s = VoiceSession(
        session_id=uuid.uuid4(),
        tenant_id=tenant_id,
        agent_config={"agent_id": "ag-rt", "authorized_tools": ["knowledge:read"]},
        emit=AsyncMock(side_effect=lambda ev: s2s_events.append(ev)),
        engine_mode="s2s_realtime",
        realtime_provider="realtime_gemini",
        grant_verified=True,
    )
    s2s_turn = await vs_s2s.process_utterance_pcm16(pcm_sample)
    assert s2s_turn["status"] == "completed"
    assert any(e.get("type") == "audio.delta" for e in s2s_events)


@pytest.mark.asyncio
async def test_voice_duplex_http_websocket_and_twilio_media_stream_endpoints(monkeypatch) -> None:
    tenant_id = uuid.uuid4()
    other_user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    rows_by_id: dict[uuid.UUID, VoiceSessionRecord] = {}

    class FakeScalars:
        def __init__(self, items):
            self._items = items

        def all(self):
            return list(self._items)

    class FakeResult:
        def __init__(self, items):
            self._items = items

        def scalar_one_or_none(self):
            return self._items[0] if self._items else None

        def scalars(self):
            return FakeScalars(self._items)

    class FakeSessionDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def add(self, obj):
            rows_by_id[obj.id] = obj

        async def execute(self, stmt):
            sql = str(stmt)
            if "FROM agents" in sql:
                fake_agent = SimpleNamespace(
                    id=agent_id,
                    tenant_id=tenant_id,
                    name="Treasury Voice Agent",
                    agent_type="finance",
                    domain="finance",
                    status="active",
                    system_prompt_text="You assist treasury.",
                    system_prompt_ref=None,
                    authorized_tools=["knowledge:read"],
                    llm_provider=None,
                    llm_model=None,
                    llm_config=None,
                )
                return FakeResult([fake_agent])
            return FakeResult(list(rows_by_id.values()))

    monkeypatch.setattr(voice_duplex, "get_tenant_session", lambda tid: FakeSessionDB())
    monkeypatch.setattr("core.voice.session.get_tenant_session", lambda tid: FakeSessionDB())
    monkeypatch.setattr(voice_duplex, "encrypt_for_tenant", AsyncMock(side_effect=lambda s, t: f"enc:{s}"))
    monkeypatch.setattr("core.voice.session.encrypt_for_tenant", AsyncMock(side_effect=lambda s, t: f"enc:{s}"))
    monkeypatch.setattr("core.voice.session.decrypt_for_tenant", lambda c: c.removeprefix("enc:"))
    monkeypatch.setattr(settings, "voice_duplex_enabled", True)
    monkeypatch.setattr(settings, "voice_streaming_telephony_enabled", True)

    sample_wav = wrap_pcm16_as_wav(_sine_pcm16(duration_ms=80), sample_rate=16000)

    async def fast_tts_chunks(*args, **kwargs):
        yield TTSAudioChunk(
            audio_bytes=sample_wav,
            mime_type="audio/wav",
            sentence_index=0,
            text_segment="Reconciliation confirmed.",
            engine="sarvam",
        )

    monkeypatch.setattr("core.voice.session.stream_speech_chunks", fast_tts_chunks)
    monkeypatch.setattr(
        "core.voice.session.transcribe_audio",
        AsyncMock(
            return_value=STTResult(
                text="Verify invoice 108",
                language="en-IN",
                engine="sarvam",
                confidence=0.98,
                duration_ms=240,
            )
        ),
    )
    monkeypatch.setattr(
        "core.langgraph.runner.run_agent",
        AsyncMock(return_value={"status": "completed", "output": {"response": "Reconciliation confirmed."}}),
    )

    app = FastAPI()
    app.include_router(voice_duplex.router, prefix="/api/v1")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Unauthenticated fails closed
        unauth = await client.get("/api/v1/voice/sessions")
        assert unauth.status_code in (401, 403)

        app.dependency_overrides[get_current_tenant] = lambda: str(tenant_id)

        create_resp = await client.post(
            "/api/v1/voice/sessions",
            json={
                "agent_id": str(agent_id),
                "engine_mode": "cascaded_governed",
                "transport": "webrtc",
                "language": "en-IN",
            },
        )
        assert create_resp.status_code == 200
        created_data = create_resp.json()
        sid = created_data["session"]["id"]
        assert created_data["ws_url"] == f"/api/v1/ws/voice/session/{sid}"

        list_resp = await client.get("/api/v1/voice/sessions")
        assert list_resp.status_code == 200
        assert list_resp.json()["total"] == 1

        detail_resp = await client.get(f"/api/v1/voice/sessions/{sid}")
        assert detail_resp.status_code == 200
        assert detail_resp.json()["id"] == sid

        step_resp = await client.post(
            f"/api/v1/voice/sessions/{sid}/step-up",
            json={"action": "initiate_dtmf", "expected_dtmf_code": "1234"},
        )
        assert step_resp.status_code == 200 and step_resp.json()["grant_status"] == "step_up_pending"

        step_verify = await client.post(
            f"/api/v1/voice/sessions/{sid}/step-up",
            json={"action": "verify_grant", "grant_token": "gx_verified_token_123"},
        )
        assert step_verify.status_code == 200 and step_verify.json()["grant_status"] == "verified"

        # Owner isolation check: session owned by another user returns 404 to non-admin
        rows_by_id[uuid.UUID(sid)].owner_user_id = other_user_id
        isolated_resp = await client.get(f"/api/v1/voice/sessions/{sid}")
        assert isolated_resp.status_code == 404
        rows_by_id[uuid.UUID(sid)].owner_user_id = None

    # Duplex WebSocket session lifecycle
    monkeypatch.setattr(
        voice_duplex,
        "authenticate_voice_websocket",
        AsyncMock(
            return_value={
                "tenant_uuid": tenant_id,
                "tenant_id": str(tenant_id),
                "claims": {"grantex:scopes": ["agents:write"]},
                "scopes": ["agents:write"],
            }
        ),
    )
    with TestClient(app) as sync_client:
        with sync_client.websocket_connect(f"/api/v1/ws/voice/session/{sid}") as ws:
            ready = ws.receive_json()
            assert ready["type"] == "session.ready"

            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"

            ws.send_text("{bad-json")
            assert ws.receive_json()["code"] == "invalid_json"

            ws.send_json({"type": "step_up.challenge", "expected_code": "5566"})
            assert ws.receive_json()["type"] == "step_up.issued"

            ws.send_json({"type": "dtmf", "digit": "5"})
            assert ws.receive_json()["type"] == "dtmf.captured"

            ws.send_json({"type": "step_up.complete", "grant_token": "gx_live_ws_token"})
            assert ws.receive_json()["status"] == "verified"

            ws.send_json({"type": "text.turn", "text": "Verify invoice 108"})
            seen_types: list[str] = []
            for _ in range(10):
                ev = ws.receive_json()
                seen_types.append(ev["type"])
                if ev["type"] == "session.state" and ev.get("state") == "listening" and "turn.completed" in seen_types:
                    break
            assert "audio.delta" in seen_types
            assert "turn.completed" in seen_types

            ws.send_json({"type": "session.close"})
            close_ev = ws.receive_json()
            assert close_ev["state"] == "closed"

        # Twilio Media Streams (<Connect><Stream>) TwiML + HMAC-authenticated WebSocket bridge
        call_sid = "CA9988776655"
        stream_tok = build_twilio_stream_token(tenant_id=tenant_id, agent_id=agent_id, call_sid=call_sid)
        assert verify_twilio_stream_token(
            tenant_id=tenant_id,
            agent_id=agent_id,
            call_sid=call_sid,
            token=stream_tok,
        )
        assert not verify_twilio_stream_token(
            tenant_id=tenant_id,
            agent_id=agent_id,
            call_sid=call_sid,
            token="forged",
        )
        twiml = build_stream_twiml(
            stream_ws_url=f"wss://api.example.com/api/v1/ws/voice/twilio-stream/{tenant_id}/{agent_id}",
            welcome_prompt="Connected",
            custom_parameters={"call_sid": call_sid, "stream_token": stream_tok},
        )
        assert "<Connect><Stream" in twiml and stream_tok in twiml

        with sync_client.websocket_connect(f"/api/v1/ws/voice/twilio-stream/{tenant_id}/{agent_id}") as tws:
            tws.send_json({"event": "connected"})
            tws.send_json(
                {
                    "event": "start",
                    "start": {
                        "streamSid": "MZ12345",
                        "customParameters": {"call_sid": call_sid, "stream_token": stream_tok},
                    },
                }
            )
            mulaw_speech = encode_pcm16_to_mulaw(_sine_pcm16(duration_ms=240, sample_rate=8000))
            tws.send_json(
                {
                    "event": "media",
                    "media": {"payload": base64.b64encode(mulaw_speech).decode("ascii")},
                }
            )
            tws.send_json({"event": "dtmf", "dtmf": {"digit": "1"}})
            tws.send_json({"event": "stop"})
            outbound_frame = tws.receive_json()
            assert outbound_frame["event"] == "media"
            assert outbound_frame["streamSid"] == "MZ12345"

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        close_resp = await client.post(f"/api/v1/voice/sessions/{sid}/close")
        assert close_resp.status_code == 200
        assert close_resp.json()["session"]["status"] == "closed"


def test_bare_simplenamespace_settings_stub_fails_safe(monkeypatch) -> None:
    """Integration tests that replace settings with a minimal SimpleNamespace must never raise AttributeError."""
    from types import SimpleNamespace

    from api.v1 import voice_duplex, voice_runtime

    bare = SimpleNamespace(env="test", public_api_url="https://api.example.test")
    monkeypatch.setattr("core.config.settings", bare)
    monkeypatch.setattr(voice_runtime, "settings", bare)
    monkeypatch.setattr(voice_duplex, "settings", bare)

    assert livekit_webrtc_configured() is False
    assert getattr(voice_runtime.settings, "voice_streaming_telephony_enabled", False) is False
    assert getattr(voice_duplex.settings, "voice_duplex_enabled", False) is False
