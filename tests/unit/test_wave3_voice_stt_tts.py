# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Wave 3 tests: Streaming STT, Streaming TTS, Voice Locales, Health Probes, and Channel Voice Notes."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import uuid
import wave
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from core.ai_providers.resolver import ResolvedCredential
from core.channels.providers import decode_messages
from core.voice.locales import (
    SUPPORTED_VOICE_LOCALES,
    build_stt_keyterms,
    is_indic_locale,
    normalize_voice_locale,
    resolve_tts_voice_for_locale,
)
from core.voice.stt import STTResult, transcribe_audio
from core.voice.tts import split_sentences_for_tts, strip_markdown_for_speech, synthesize_speech


def _make_pcm_wav_bytes(*, sample_rate: int = 8000, duration_ms: int = 250) -> bytes:
    buf = io.BytesIO()
    n_samples = int(sample_rate * (duration_ms / 1000.0))
    with wave.open(buf, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(b"\x10\x00" * n_samples)
    return buf.getvalue()


def test_locales_cover_24_multilingual_indic_and_hinglish_entries() -> None:
    codes = {loc.code for loc in SUPPORTED_VOICE_LOCALES}
    assert len(codes) >= 24
    for expected in (
        "auto_detect",
        "en-IN",
        "hi-IN",
        "hi-Latn",
        "ta-IN",
        "te-IN",
        "kn-IN",
        "ml-IN",
        "mr-IN",
        "bn-IN",
        "gu-IN",
        "pa-IN",
        "or-IN",
        "as-IN",
        "ur-IN",
        "en-US",
        "en-GB",
        "es-ES",
        "fr-FR",
        "de-DE",
        "ar-SA",
        "ja-JP",
    ):
        assert expected in codes
    assert is_indic_locale("hi-Latn") is True
    assert is_indic_locale("ta-IN") is True
    assert is_indic_locale("es-ES") is False
    assert normalize_voice_locale("hi").code == "hi-IN"
    assert resolve_tts_voice_for_locale("azure", "hi-IN") == "hi-IN-SwaraNeural"
    assert resolve_tts_voice_for_locale("sarvam", "ta-IN") == "anushka"

    boosted = build_stt_keyterms(["Nimbus Ledger", "GSTIN"])
    assert boosted[0] == "Nimbus Ledger"
    assert "GSTIN" in boosted
    assert "GSTR-2B" in boosted


def test_tts_markdown_stripping_and_sentence_chunking() -> None:
    markdown = (
        "## Q3 Reconciliation Summary\n\n"
        "Verified **GSTIN 27AABCU9603R1ZM** against [GSTR-2B Portal](https://example.com/gstr2b).\n"
        "```python\nprint('secret_debug')\n```\n"
        "कुल राशि ₹1,25,000 स्वीकृत है। Please approve the payout!"
    )
    cleaned = strip_markdown_for_speech(markdown)
    assert "```" not in cleaned
    assert "https://example.com" not in cleaned
    assert "secret_debug" not in cleaned
    assert "GSTIN 27AABCU9603R1ZM" in cleaned
    assert "Code block omitted." in cleaned

    chunks = split_sentences_for_tts(markdown, max_chunk_chars=90)
    assert len(chunks) >= 2
    assert all(len(c) <= 90 for c in chunks)


@pytest.mark.asyncio
async def test_stt_sarvam_and_deepgram_adapters_normalize_wav_and_boost_keyterms(monkeypatch) -> None:
    tenant_id = uuid.uuid4()
    wav_8k = _make_pcm_wav_bytes(sample_rate=8000, duration_ms=300)
    captured_requests: list[tuple[str, Any, Any]] = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            from urllib.parse import urlparse

            captured_requests.append((url, kwargs.get("params"), kwargs.get("headers")))
            host = urlparse(url).hostname or ""
            if host == "api.sarvam.ai" or host.endswith(".sarvam.ai"):
                return httpx.Response(
                    200,
                    json={"transcript": "मेरा GSTR-2B चालान दिखाएं", "language_code": "hi-IN"},
                )
            return httpx.Response(
                200,
                json={
                    "results": {
                        "channels": [
                            {
                                "detected_language": "en-IN",
                                "alternatives": [
                                    {
                                        "transcript": "Verify GSTIN reconciliation",
                                        "confidence": 0.98,
                                        "words": [
                                            {"punctuated_word": "Verify", "start": 0.0, "end": 0.2, "confidence": 0.99},
                                            {"punctuated_word": "GSTIN", "start": 0.2, "end": 0.5, "confidence": 0.98},
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                },
            )

    async def fake_get_cred(tid, provider, kind="stt", **kw):
        return ResolvedCredential(secret="stub", provider=provider, kind=kind, source="tenant")

    monkeypatch.setattr("core.voice.stt.get_provider_credential", fake_get_cred)
    monkeypatch.setattr("core.voice.stt.build_pinned_async_transport", lambda **kw: None)
    monkeypatch.setattr("core.voice.stt.httpx.AsyncClient", FakeAsyncClient)

    sarvam_res = await transcribe_audio(
        tenant_id,
        wav_8k,
        filename="clip.wav",
        declared_mime_type="audio/wav",
        language="hi-Latn",
        engine="auto",
    )
    assert sarvam_res.engine == "sarvam"
    assert "GSTR-2B" in sarvam_res.text
    assert sarvam_res.language == "hi-IN"
    assert sarvam_res.duration_ms >= 250

    deepgram_res = await transcribe_audio(
        tenant_id,
        wav_8k,
        filename="clip.wav",
        declared_mime_type="audio/wav",
        language="en-US",
        engine="deepgram",
        keyterms=["Nimbus Shopper 2.4"],
    )
    assert deepgram_res.engine == "deepgram"
    assert deepgram_res.text == "Verify GSTIN reconciliation"
    assert len(deepgram_res.words) == 2
    raw_dg_params = captured_requests[-1][1]
    dg_params = dict(raw_dg_params) if isinstance(raw_dg_params, dict) else raw_dg_params
    assert ("keyterm", "Nimbus Shopper 2.4") in dg_params


@pytest.mark.asyncio
async def test_tts_sarvam_merges_multi_sentence_wav_cleanly(monkeypatch) -> None:
    tenant_id = uuid.uuid4()
    sample_wav = _make_pcm_wav_bytes(sample_rate=16000, duration_ms=120)
    b64_wav = base64.b64encode(sample_wav).decode("ascii")

    class FakeTTSClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            return httpx.Response(200, json={"audios": [b64_wav]})

    async def fake_get_cred(tid, provider, kind="tts", **kw):
        return ResolvedCredential(secret="stub", provider=provider, kind=kind, source="tenant")

    monkeypatch.setattr("core.voice.tts.get_provider_credential", fake_get_cred)
    monkeypatch.setattr("core.voice.tts.build_pinned_async_transport", lambda **kw: None)
    monkeypatch.setattr("core.voice.tts.httpx.AsyncClient", FakeTTSClient)

    audio_bytes, mime_type, engine_used = await synthesize_speech(
        tenant_id,
        "First sentence is ready. Second sentence follows immediately.",
        language="hi-IN",
        engine="sarvam",
    )
    assert engine_used == "sarvam"
    assert mime_type == "audio/wav"
    with wave.open(io.BytesIO(audio_bytes), "rb") as reader:
        assert reader.getframerate() == 16000
        assert reader.getnframes() > 0


@pytest.mark.asyncio
async def test_voice_stream_endpoints_fail_closed_unauthenticated_and_stream_authenticated(monkeypatch) -> None:
    from fastapi import FastAPI

    from api.deps import get_current_tenant
    from api.v1 import voice_stream
    from api.websocket.feed import WebSocketAuthError
    from core.config import settings

    tenant_id = uuid.uuid4()
    app = FastAPI()
    app.include_router(voice_stream.router, prefix="/api/v1")

    monkeypatch.setattr(
        "api.v1.voice_stream.transcribe_audio",
        AsyncMock(
            return_value=STTResult(
                text="Approve vendor batch 42",
                language="en-IN",
                engine="sarvam",
                confidence=0.97,
                duration_ms=420,
            )
        ),
    )
    sample_mp3 = b"ID3\x04\x00\x00\x00\x00\x00\x00synthetic-mp3-frame"
    monkeypatch.setattr(
        "api.v1.voice_stream.synthesize_speech",
        AsyncMock(return_value=(sample_mp3, "audio/mpeg", "cartesia")),
    )
    monkeypatch.setattr(settings, "media_vault_enabled", False)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Fail-closed unauthenticated check (no tenant context -> 401/403)
        unauth = await client.post(
            "/api/v1/voice/synthesize:stream",
            json={"text": "Hello"},
        )
        assert unauth.status_code in (401, 403)

        # WebSocket auth helper fails closed when no cookie/Bearer token is present
        fake_ws = _fake_ws(headers={}, cookies={})
        with pytest.raises(WebSocketAuthError, match="Missing session cookie or bearer token"):
            await voice_stream.authenticate_voice_websocket(fake_ws)  # type: ignore[arg-type]

        # 2. Authenticated tenant context
        app.dependency_overrides[get_current_tenant] = lambda: str(tenant_id)

        engines_resp = await client.get("/api/v1/voice/engines")
        assert engines_resp.status_code == 200
        engines_body = engines_resp.json()
        assert len(engines_body["locales"]) >= 24
        assert any(e["id"] == "sarvam" for e in engines_body["stt_engines"])
        assert any(e["id"] == "cartesia" for e in engines_body["tts_engines"])

        # 3. Multipart audio transcription
        wav_bytes = _make_pcm_wav_bytes()
        stt_resp = await client.post(
            "/api/v1/voice/transcribe",
            data={"language": "en-IN", "store_in_vault": "false"},
            files={"file": ("dictation.wav", wav_bytes, "audio/wav")},
        )
        assert stt_resp.status_code == 200
        assert stt_resp.json()["transcript"]["text"] == "Approve vendor batch 42"

        # 4. Streaming audio synthesis
        tts_resp = await client.post(
            "/api/v1/voice/synthesize:stream",
            json={"text": "Batch 42 approved.", "language": "en-IN"},
        )
        assert tts_resp.status_code == 200
        assert tts_resp.headers["x-voice-engine"] == "cartesia"
        assert tts_resp.content == sample_mp3


def _fake_ws(*, headers: dict[str, str], cookies: dict[str, str]) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(headers=headers, cookies=cookies)


def test_channel_voice_note_decoding_gated_by_channel_media_enabled(monkeypatch) -> None:
    from core.config import settings

    telegram_voice_payload = json.dumps(
        {
            "update_id": 901,
            "message": {
                "from": {"id": 555},
                "chat": {"id": 555, "type": "private"},
                "voice": {"file_id": "AwACAgUAAxkBAAIB", "mime_type": "audio/ogg"},
            },
        }
    ).encode("utf-8")
    tg_creds = {"webhook_secret": "synthetic-telegram-secret"}
    tg_headers = {"x-telegram-bot-api-secret-token": "synthetic-telegram-secret"}

    # Default off -> voice notes ignored cleanly
    monkeypatch.setattr(settings, "channel_media_enabled", False)
    assert decode_messages("telegram", tg_creds, tg_headers, telegram_voice_payload) == []

    # Flag on -> private voice note decoded with media_ref
    monkeypatch.setattr(settings, "channel_media_enabled", True)
    decoded_tg = decode_messages("telegram", tg_creds, tg_headers, telegram_voice_payload)
    assert len(decoded_tg) == 1
    assert decoded_tg[0].text == "[Voice note]"
    assert decoded_tg[0].media_ref == {
        "provider": "telegram",
        "file_id": "AwACAgUAAxkBAAIB",
        "mime_type": "audio/ogg",
    }

    # WhatsApp voice note with flag on
    wa_creds = {"app_secret": "synthetic-wa-secret", "receiver_id": "10001"}
    wa_data = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "10001"},
                            "messages": [
                                {
                                    "id": "wamid.voice1",
                                    "from": "919876543210",
                                    "type": "audio",
                                    "audio": {"id": "media-id-77", "mime_type": "audio/ogg; codecs=opus"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }
    wa_body = json.dumps(wa_data).encode("utf-8")
    wa_sig = "sha256=" + hmac.new(wa_creds["app_secret"].encode(), wa_body, hashlib.sha256).hexdigest()
    decoded_wa = decode_messages("whatsapp", wa_creds, {"x-hub-signature-256": wa_sig}, wa_body)
    assert len(decoded_wa) == 1
    assert decoded_wa[0].media_ref is not None
    assert decoded_wa[0].media_ref["provider"] == "whatsapp"
    assert decoded_wa[0].media_ref["file_id"] == "media-id-77"


@pytest.mark.asyncio
async def test_stt_azure_google_whisper_and_resolution_edges(monkeypatch) -> None:
    import sys
    from types import SimpleNamespace

    from core.ai_providers.resolver import ProviderNotConfigured
    from core.voice import stt

    tenant_id = uuid.uuid4()
    wav_16k = _make_pcm_wav_bytes(sample_rate=16000, duration_ms=200)

    class FakeSTTClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            from urllib.parse import urlparse

            host = urlparse(url).hostname or ""
            if host == "speech.microsoft.com" or host.endswith(".speech.microsoft.com"):
                return httpx.Response(200, json={"NBest": [{"Display": "Azure reconciled ledger", "Confidence": 0.95}]})
            if host == "speech.googleapis.com":
                return httpx.Response(
                    200,
                    json={"results": [{"alternatives": [{"transcript": "Google speech invoice", "confidence": 0.93}]}]},
                )
            return httpx.Response(500, text="error")

    async def fake_validate_url(url, **kw):
        return SimpleNamespace(url=url)

    monkeypatch.setattr("core.voice.stt.validate_public_url_async", fake_validate_url)
    monkeypatch.setattr("core.voice.stt.build_pinned_async_transport", lambda **kw: None)
    monkeypatch.setattr("core.voice.stt.httpx.AsyncClient", FakeSTTClient)

    async def fake_cred(tid, provider, kind="stt", **kw):
        if provider == "stt_azure":
            return ResolvedCredential(
                secret="az-key",
                provider=provider,
                kind=kind,
                source="tenant",
                provider_config={"region": "centralindia"},
            )
        if provider == "stt_google":
            return ResolvedCredential(secret="goog-key", provider=provider, kind=kind, source="tenant")
        raise ProviderNotConfigured(provider)

    monkeypatch.setattr("core.voice.stt.get_provider_credential", fake_cred)

    az_res = await transcribe_audio(tenant_id, wav_16k, language="hi-Latn", engine="azure")
    assert az_res.engine == "azure" and az_res.text == "Azure reconciled ledger"

    g_res = await transcribe_audio(tenant_id, wav_16k, language="auto_detect", engine="google", keyterms=["GSTR-2B"])
    assert g_res.engine == "google" and g_res.text == "Google speech invoice"

    # Malformed Azure region fails closed with 422
    bad_az = ResolvedCredential(
        secret="az",
        provider="stt_azure",
        kind="stt",
        source="tenant",
        provider_config={"region": "evil.host/.."},
    )
    with pytest.raises(stt.VoiceSTTError) as exc_info:
        await stt._transcribe_azure(bad_az, wav_16k, language="en-IN", duration_ms=200)
    assert exc_info.value.status_code == 422

    # Faster-Whisper local execution via mocked module
    fake_word = SimpleNamespace(word="Local", start=0.0, end=0.25, probability=0.96)
    fake_seg = SimpleNamespace(text="Local whisper transcript", words=[fake_word])
    fake_info = SimpleNamespace(language="en")

    class FakeWhisperModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, *args, **kwargs):
            return [fake_seg], fake_info

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeWhisperModel))
    monkeypatch.setattr(stt, "whisper_local_available", lambda: True)
    w_res = await transcribe_audio(tenant_id, wav_16k, language="en-IN", engine="whisper_local")
    assert w_res.engine == "whisper_local" and "Local whisper" in w_res.text and len(w_res.words) == 1

    # Resolution error branches
    with pytest.raises(stt.VoiceSTTError) as unk_exc:
        await stt.resolve_stt_engine_and_credential(tenant_id, requested_engine="nonexistent_stt")
    assert unk_exc.value.status_code == 422

    with pytest.raises(stt.VoiceSTTError) as miss_exc:
        await stt.resolve_stt_engine_and_credential(tenant_id, requested_engine="deepgram")
    assert miss_exc.value.status_code == 503

    monkeypatch.setattr(stt, "whisper_local_available", lambda: False)
    with pytest.raises(stt.VoiceSTTError) as wl_exc:
        await stt.resolve_stt_engine_and_credential(tenant_id, requested_engine="whisper_local")
    assert wl_exc.value.status_code == 503

    async def no_cred(tid, provider, kind="stt", **kw):
        raise ProviderNotConfigured(provider)

    monkeypatch.setattr("core.voice.stt.get_provider_credential", no_cred)
    with pytest.raises(stt.VoiceSTTError) as none_exc:
        await stt.resolve_stt_engine_and_credential(tenant_id, requested_engine="auto")
    assert none_exc.value.code == "no_stt_engine_configured"


@pytest.mark.asyncio
async def test_tts_cartesia_elevenlabs_azure_openai_piper_and_errors(monkeypatch) -> None:
    import sys
    from types import SimpleNamespace

    from core.ai_providers.resolver import ProviderNotConfigured
    from core.voice import tts

    tenant_id = uuid.uuid4()
    fake_mp3 = b"ID3\x04\x00\x00\x00\x00\x00\x00mp3-segment"

    class FakeTTSHttpClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            return httpx.Response(200, content=fake_mp3)

    monkeypatch.setattr(
        "core.voice.tts.validate_public_url_async", AsyncMock(side_effect=lambda u, **k: SimpleNamespace(url=u))
    )
    monkeypatch.setattr("core.voice.tts.build_pinned_async_transport", lambda **kw: None)
    monkeypatch.setattr("core.voice.tts.httpx.AsyncClient", FakeTTSHttpClient)

    async def fake_tts_cred(tid, provider, kind="tts", **kw):
        if provider == "tts_openai" and kind == "tts":
            raise ProviderNotConfigured(provider)
        if provider == "openai" and kind == "llm":
            return ResolvedCredential(secret="stub", provider="openai", kind="llm", source="tenant")
        if provider in {"tts_cartesia", "tts_elevenlabs", "tts_azure"}:
            return ResolvedCredential(
                secret="tts-key",
                provider=provider,
                kind=kind,
                source="tenant",
                provider_config={"region": "centralindia"},
            )
        raise ProviderNotConfigured(provider)

    monkeypatch.setattr("core.voice.tts.get_provider_credential", fake_tts_cred)

    for eng, lang in (("cartesia", "hi-Latn"), ("elevenlabs", "en-US"), ("azure", "hi-IN"), ("openai", "en-IN")):
        audio_out, mime_out, used_out = await synthesize_speech(
            tenant_id,
            "Payment voucher verified. Ready for settlement.",
            language=lang,
            engine=eng,
            speaking_rate=1.1,
        )
        assert used_out == eng
        assert mime_out == "audio/mpeg"
        assert audio_out.startswith(b"ID3")

    # Unsafe ElevenLabs voice ID & malformed Azure region fail closed
    cred_dummy = ResolvedCredential(
        secret="k",
        provider="tts_azure",
        kind="tts",
        source="tenant",
        provider_config={"region": "bad/region"},
    )
    with pytest.raises(tts.VoiceTTSError) as el_exc:
        await tts._synthesize_elevenlabs_segment(cred_dummy, "hi", voice="../bad")
    assert el_exc.value.status_code == 422

    with pytest.raises(tts.VoiceTTSError) as az_exc:
        await tts._synthesize_azure_segment(
            cred_dummy, "hi", language="en-IN", voice="en-IN-NeerjaNeural", speaking_rate=1.0
        )
    assert az_exc.value.status_code == 422

    # Piper local synthesis via mocked piper.voice.PiperVoice
    class FakePiperVoice:
        @classmethod
        def load(cls, model_name):
            return cls()

        def synthesize(self, segment, wav_out):
            wav_out.setnchannels(1)
            wav_out.setsampwidth(2)
            wav_out.setframerate(16000)
            wav_out.writeframes(b"\x05\x00" * 400)

    fake_piper_pkg = SimpleNamespace(voice=SimpleNamespace(PiperVoice=FakePiperVoice))
    monkeypatch.setitem(sys.modules, "piper", fake_piper_pkg)
    monkeypatch.setitem(sys.modules, "piper.voice", fake_piper_pkg.voice)
    monkeypatch.setattr(tts, "piper_local_available", lambda: True)
    p_bytes, p_mime, p_eng = await synthesize_speech(tenant_id, "Local speech synthesis.", engine="piper_local")
    assert p_eng == "piper_local" and p_mime == "audio/wav" and p_bytes[:4] == b"RIFF"

    # Empty speakable text & unconfigured resolution errors
    with pytest.raises(tts.VoiceTTSError) as empty_exc:
        await synthesize_speech(tenant_id, "```python\nx = 1\n```"[:0] + "   ")
    assert empty_exc.value.status_code == 422

    monkeypatch.setattr(tts, "piper_local_available", lambda: False)
    monkeypatch.setattr(
        "core.voice.tts.get_provider_credential",
        AsyncMock(side_effect=ProviderNotConfigured("none")),
    )
    with pytest.raises(tts.VoiceTTSError) as no_tts_exc:
        await tts.resolve_tts_engine_and_credential(tenant_id, requested_engine="auto")
    assert no_tts_exc.value.code == "no_tts_engine_configured"


@pytest.mark.asyncio
async def test_voice_stream_sse_vault_and_websocket_dictation_flows(monkeypatch) -> None:
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.deps import get_current_tenant
    from api.v1 import voice_stream
    from api.websocket.feed import WebSocketAuthError
    from core.config import settings
    from core.voice.tts import TTSAudioChunk

    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    app = FastAPI()
    app.include_router(voice_stream.router, prefix="/api/v1")
    app.dependency_overrides[get_current_tenant] = lambda: str(tenant_id)

    monkeypatch.setattr(settings, "voice_streaming_stt_enabled", True)
    monkeypatch.setattr(settings, "voice_streaming_tts_enabled", True)
    monkeypatch.setattr(settings, "media_vault_enabled", True)

    # 1. Exercise authenticate_voice_websocket branches (api_key, grantex, session, insufficient scope)
    monkeypatch.setattr(
        voice_stream,
        "_claims_from_api_key",
        AsyncMock(return_value={"agenticorg:tenant_id": str(tenant_id), "grantex:scopes": ["agents:write"]}),
    )
    ak_ctx = await voice_stream.authenticate_voice_websocket(
        _fake_ws(headers={"authorization": "Bearer ao_sk_test123"}, cookies={})
    )
    assert ak_ctx["credential_kind"] == "api_key" and ak_ctx["tenant_uuid"] == tenant_id

    monkeypatch.setattr(voice_stream, "_is_grantex_token", lambda tok: tok.startswith("gx_"))
    monkeypatch.setattr(
        voice_stream,
        "_claims_from_grantex_token",
        AsyncMock(return_value={"agenticorg:tenant_id": str(tenant_id), "grantex:scopes": ["agents:run"]}),
    )
    gx_ctx = await voice_stream.authenticate_voice_websocket(
        _fake_ws(headers={"authorization": "Bearer gx_tok"}, cookies={})
    )
    assert gx_ctx["credential_kind"] == "grantex"

    monkeypatch.setattr(
        voice_stream,
        "validate_token",
        AsyncMock(
            return_value={
                "agenticorg:tenant_id": str(tenant_id),
                "sub": str(user_id),
                "grantex:scopes": ["viewer:read"],
            }
        ),
    )
    monkeypatch.setattr(voice_stream, "check_user_session_state", AsyncMock(return_value=None))
    with pytest.raises(WebSocketAuthError) as scope_err:
        await voice_stream.authenticate_voice_websocket(
            _fake_ws(headers={"authorization": "Bearer sess_tok"}, cookies={})
        )
    assert scope_err.value.code == "insufficient_scope"

    # 2. HTTP /voice/transcribe with store_in_vault=True + SSE /voice/synthesize:stream
    fake_stored = SimpleNamespace(
        to_dict=lambda: {"asset_id": str(uuid.uuid4()), "modality": "audio", "mime_type": "audio/wav"}
    )
    monkeypatch.setattr(
        "api.v1.voice_stream.MediaVault",
        lambda: SimpleNamespace(store_bytes=AsyncMock(return_value=fake_stored)),
    )
    monkeypatch.setattr(
        "api.v1.voice_stream.transcribe_audio",
        AsyncMock(
            return_value=STTResult(
                text="Store voice note in vault",
                language="hi-IN",
                engine="sarvam",
                confidence=0.96,
                duration_ms=510,
            )
        ),
    )

    async def fake_stream_chunks(*args, **kwargs):
        yield TTSAudioChunk(
            audio_bytes=b"MP3A",
            mime_type="audio/mpeg",
            sentence_index=0,
            text_segment="First sentence.",
            engine="cartesia",
        )
        yield TTSAudioChunk(
            audio_bytes=b"MP3B",
            mime_type="audio/mpeg",
            sentence_index=1,
            text_segment="Second sentence.",
            engine="cartesia",
        )

    monkeypatch.setattr("api.v1.voice_stream.stream_speech_chunks", fake_stream_chunks)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        empty_resp = await client.post(
            "/api/v1/voice/transcribe",
            data={"language": "en-IN"},
            files={"file": ("empty.wav", b"", "audio/wav")},
        )
        assert empty_resp.status_code == 400

        bad_company = await client.post(
            "/api/v1/voice/transcribe",
            data={"company_id": "not-a-uuid"},
            files={"file": ("note.wav", _make_pcm_wav_bytes(), "audio/wav")},
        )
        assert bad_company.status_code == 422

        vault_resp = await client.post(
            "/api/v1/voice/transcribe",
            data={
                "language": "hi-IN",
                "store_in_vault": "true",
                "company_id": str(uuid.uuid4()),
                "keyterms": "GSTIN, TDS",
            },
            files={"file": ("note.wav", _make_pcm_wav_bytes(), "audio/wav")},
        )
        assert vault_resp.status_code == 200
        assert vault_resp.json()["asset"]["modality"] == "audio"

        sse_resp = await client.post(
            "/api/v1/voice/synthesize:stream",
            json={"text": "First sentence. Second sentence.", "response_mode": "sse"},
        )
        assert sse_resp.status_code == 200
        assert "event: audio.delta" in sse_resp.text
        assert "event: audio.completed" in sse_resp.text

    # 3. Full WebSocket /api/v1/ws/voice/stt session lifecycle
    monkeypatch.setattr(
        voice_stream,
        "authenticate_voice_websocket",
        AsyncMock(return_value={"tenant_uuid": tenant_id, "tenant_id": str(tenant_id)}),
    )
    with TestClient(app) as sync_client, sync_client.websocket_connect("/api/v1/ws/voice/stt") as ws:
        ready = ws.receive_json()
        assert ready["type"] == "stt.ready"

        ws.send_json(
            {"type": "config", "language": "hi-IN", "engine": "sarvam", "mime_type": "audio/wav", "keyterms": ["GSTIN"]}
        )
        assert ws.receive_json()["type"] == "stt.configured"

        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"

        ws.send_text("{invalid-json")
        assert ws.receive_json()["code"] == "invalid_json"

        # Empty flush before sending bytes
        ws.send_json({"type": "flush"})
        empty_interim = ws.receive_json()
        assert empty_interim["type"] == "transcript.interim" and empty_interim["text"] == ""

        # Send binary PCM WAV bytes, flush interim, then stop
        ws.send_bytes(_make_pcm_wav_bytes())
        ack = ws.receive_json()
        assert ack["type"] == "audio.ack" and ack["buffered_bytes"] > 0

        ws.send_json({"type": "flush"})
        interim = ws.receive_json()
        assert interim["type"] == "transcript.interim" and interim["text"] == "Store voice note in vault"

        ws.send_json({"type": "stop"})
        final_msg = ws.receive_json()
        assert final_msg["type"] == "transcript.final" and final_msg["text"] == "Store voice note in vault"


@pytest.mark.asyncio
async def test_voice_provider_health_probes_and_channel_audio_transfer(monkeypatch) -> None:
    from types import SimpleNamespace

    from core.ai_providers import health
    from core.channels.providers import ChannelError, download_channel_audio, send_audio_reply

    tenant_id = uuid.uuid4()

    class FakeProbeHttpClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, **kwargs):
            from urllib.parse import urlparse

            parsed = urlparse(url)
            host = parsed.hostname or ""
            if (host == "api.telegram.org" and parsed.path.startswith("/file/bot")) or host == "lookaside.fbsbx.com":
                return httpx.Response(200, content=b"OggS-voice-bytes", headers={"content-type": "audio/ogg"})
            if host == "graph.facebook.com":
                return httpx.Response(
                    200, json={"url": "https://lookaside.fbsbx.com/whatsapp_business/attachments?mid=1"}
                )
            return httpx.Response(200, json={"ok": True, "models": []})

        async def post(self, url, **kwargs):
            from urllib.parse import urlparse

            parsed = urlparse(url)
            host = parsed.hostname or ""
            if host == "api.telegram.org" and parsed.path.endswith("/getFile"):
                return httpx.Response(200, json={"ok": True, "result": {"file_path": "voice/file_1.ogg"}})
            if host == "api.telegram.org" and parsed.path.endswith("/sendAudio"):
                return httpx.Response(200, json={"ok": True})
            if host == "graph.facebook.com" and parsed.path.endswith("/media"):
                return httpx.Response(200, json={"id": "wa-media-99"})
            if host == "graph.facebook.com" and parsed.path.endswith("/messages"):
                return httpx.Response(200, json={"messages": [{"id": "wamid.out"}]})
            return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(health, "build_pinned_async_transport", lambda **kw: None)
    monkeypatch.setattr(
        health,
        "validate_public_url_async",
        AsyncMock(side_effect=lambda u, **k: SimpleNamespace(url=u)),
    )
    monkeypatch.setattr(health.httpx, "AsyncClient", FakeProbeHttpClient)
    monkeypatch.setattr(
        health,
        "get_provider_credential",
        AsyncMock(
            side_effect=lambda tid, prov, kind: ResolvedCredential(
                secret="stub",
                provider=prov,
                kind=kind,
                source="tenant",
                provider_config={"region": "centralindia"},
            )
        ),
    )

    for prov, kind in (
        ("stt_deepgram", "stt"),
        ("stt_sarvam", "stt"),
        ("tts_sarvam", "tts"),
        ("stt_azure", "stt"),
        ("stt_google", "stt"),
        ("tts_elevenlabs", "tts"),
        ("tts_cartesia", "tts"),
        ("tts_openai", "tts"),
        ("realtime_openai", "realtime"),
        ("realtime_gemini", "realtime"),
    ):
        res = await health.probe_provider(tenant_id, prov, kind)
        assert res["ok"] is True, f"Probe failed for {prov}: {res}"

    # Channel audio download & reply across Telegram, WhatsApp, Messenger + SSRF rejection
    monkeypatch.setattr("core.security.egress.build_pinned_async_transport", lambda **kw: None)
    monkeypatch.setattr("core.channels.providers.httpx.AsyncClient", FakeProbeHttpClient)

    tg_bytes, tg_mime = await download_channel_audio(
        "telegram",
        {"access_token": "tg-tok"},
        {"file_id": "AwACAgUAAxkBAAIB", "mime_type": "audio/ogg"},
    )
    assert tg_bytes == b"OggS-voice-bytes" and tg_mime == "audio/ogg"

    wa_bytes, wa_mime = await download_channel_audio(
        "whatsapp",
        {"access_token": "wa-tok", "api_version": "v21.0"},
        {"file_id": "media-id-77", "mime_type": "audio/ogg"},
    )
    assert wa_bytes == b"OggS-voice-bytes" and wa_mime == "audio/ogg"

    fb_bytes, _ = await download_channel_audio(
        "messenger",
        {},
        {"url": "https://lookaside.fbsbx.com/ig_messaging_cdn/clip.ogg", "mime_type": "audio/ogg"},
    )
    assert fb_bytes == b"OggS-voice-bytes"

    with pytest.raises(ChannelError):
        await download_channel_audio(
            "messenger",
            {},
            {"url": "https://169.254.169.254/latest/meta-data", "mime_type": "audio/ogg"},
        )

    await send_audio_reply("telegram", {"access_token": "tg-tok"}, "555", b"MP3", "audio/mpeg")
    await send_audio_reply(
        "whatsapp",
        {"access_token": "wa-tok", "api_version": "v21.0", "receiver_id": "10001"},
        "919876543210",
        b"MP3",
        "audio/mpeg",
    )
