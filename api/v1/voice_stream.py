# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Streaming STT, streaming TTS, and inline voice-note endpoints (``api/v1/voice_stream.py``).

Provides:
- ``GET  /api/v1/voice/engines`` — supported 23+ locales + STT/TTS engine matrix & feature flags.
- ``POST /api/v1/voice/transcribe`` — multipart audio dictation or encrypted MediaVault voice-note upload + STT.
- ``POST /api/v1/voice/synthesize:stream`` — sentence-chunked binary or SSE TTS synthesis stream.
- ``WS   /api/v1/ws/voice/stt`` — authenticated, CSWSH-guarded WebSocket dictation session.
"""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from api.deps import get_current_tenant
from api.route_metadata import route_meta
from api.websocket.feed import (
    WebSocketAuthError,
    _claims_from_api_key,
    _claims_from_grantex_token,
    _extract_token_with_source,
    _validate_cookie_websocket_origin,
)
from auth.grantex_middleware import _is_grantex_token, check_user_session_state
from auth.jwt import extract_scopes, extract_tenant_id, validate_token
from core.config import settings
from core.media.sniff import UnsupportedMediaError
from core.media.vault import MediaQuarantinedError, MediaTooLargeError, MediaVault
from core.voice.locales import SUPPORTED_VOICE_LOCALES
from core.voice.stt import VoiceSTTError, transcribe_audio, whisper_local_available
from core.voice.tts import VoiceTTSError, piper_local_available, stream_speech_chunks, synthesize_speech

logger = structlog.get_logger()

router = APIRouter()

_MAX_WS_AUDIO_BUFFER_BYTES = 15 * 1024 * 1024  # 15 MiB ceiling per WebSocket dictation turn


def _optional_uuid(raw: str | None, field_name: str) -> uuid.UUID | None:
    if not raw or not raw.strip():
        return None
    try:
        return uuid.UUID(raw.strip())
    except ValueError as exc:
        raise HTTPException(422, f"{field_name} must be a valid UUID") from exc


def _session_user_uuid(request: Request) -> uuid.UUID | None:
    claims = getattr(request.state, "claims", None)
    if not isinstance(claims, dict):
        return None
    raw = str(claims.get("agenticorg:user_id") or claims.get("sub") or "").strip()
    if not raw:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


async def authenticate_voice_websocket(websocket: WebSocket) -> dict[str, Any]:
    """Authenticate a voice WebSocket connection and derive ``tenant_id`` strictly from verified claims."""
    token, source = _extract_token_with_source(websocket)
    if not token:
        raise WebSocketAuthError("missing_auth", "Missing session cookie or bearer token")
    if source == "cookie":
        _validate_cookie_websocket_origin(websocket)

    if token.startswith("ao_sk_"):
        credential_kind = "api_key"
        claims = await _claims_from_api_key(token)
    elif _is_grantex_token(token):
        credential_kind = "grantex"
        claims = await _claims_from_grantex_token(token)
    else:
        credential_kind = "session"
        try:
            claims = await validate_token(token)
        except ValueError as exc:
            raise WebSocketAuthError("invalid_token", "Invalid or expired token") from exc
        rejection = await check_user_session_state(extract_tenant_id(claims), claims)
        if rejection == "unavailable":
            raise WebSocketAuthError("auth_unavailable", "Session validation temporarily unavailable")
        if rejection is not None:
            raise WebSocketAuthError("invalid_token", "Session is no longer valid")

    tenant_id = extract_tenant_id(claims)
    if not tenant_id:
        raise WebSocketAuthError("missing_tenant", "Token is missing tenant claim")
    try:
        tenant_uuid = uuid.UUID(str(tenant_id))
    except ValueError as exc:
        raise WebSocketAuthError("invalid_tenant", "Invalid tenant claim") from exc

    scopes = set(extract_scopes(claims))
    if not (scopes & {"agents:write", "agenticorg:admin", "agents:run"}):
        raise WebSocketAuthError("insufficient_scope", "Voice dictation requires agents:write scope")

    return {
        "claims": claims,
        "tenant_id": str(tenant_uuid),
        "tenant_uuid": tenant_uuid,
        "scopes": sorted(scopes),
        "credential_kind": credential_kind,
    }


class SynthesizeStreamRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=8000)
    language: str = Field(default="en-IN", max_length=32)
    engine: str = Field(default="auto", max_length=32)
    voice: str | None = Field(default=None, max_length=128)
    speaking_rate: float = Field(default=1.0, ge=0.5, le=2.0)
    response_mode: Literal["audio", "sse"] = "audio"


@router.get("/voice/engines")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.voice.engines.read",
    rate_limit="voice-config-read",
    idempotency="read-only",
    audit_event="voice.engines.read",
)
async def list_voice_engines(
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Return supported locales, STT/TTS engines, and streaming capability flags."""
    _ = uuid.UUID(tenant_id)
    return {
        "streaming_stt_enabled": bool(settings.voice_streaming_stt_enabled),
        "streaming_tts_enabled": bool(settings.voice_streaming_tts_enabled),
        "channel_media_enabled": bool(settings.channel_media_enabled),
        "locales": [
            {
                "code": loc.code,
                "label": loc.label,
                "group": loc.group,
            }
            for loc in SUPPORTED_VOICE_LOCALES
        ],
        "stt_engines": [
            {"id": "sarvam", "label": "Sarvam Saaras v2 (Indic & Hinglish)", "cloud": True},
            {"id": "deepgram", "label": "Deepgram Nova-3 (Keyterm Boosted)", "cloud": True},
            {"id": "azure", "label": "Azure Cognitive Speech STT", "cloud": True},
            {"id": "google", "label": "Google Cloud Speech-to-Text", "cloud": True},
            {
                "id": "whisper_local",
                "label": "Faster-Whisper Local",
                "cloud": False,
                "available": whisper_local_available(),
            },
        ],
        "tts_engines": [
            {"id": "sarvam", "label": "Sarvam Bulbul v2 (Indic & Indian English)", "cloud": True},
            {"id": "cartesia", "label": "Cartesia Sonic (Low Latency)", "cloud": True},
            {"id": "elevenlabs", "label": "ElevenLabs Flash v2.5", "cloud": True},
            {"id": "azure", "label": "Azure Neural Speech TTS", "cloud": True},
            {"id": "openai", "label": "OpenAI Audio Speech", "cloud": True},
            {
                "id": "piper_local",
                "label": "Piper Local TTS",
                "cloud": False,
                "available": piper_local_available(),
            },
        ],
    }


@router.post("/voice/transcribe")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.voice.transcribe.write",
    rate_limit="voice-transcribe",
    idempotency="not_idempotent-audio-transcription",
    audit_event="voice.transcribe",
)
async def transcribe_voice_upload(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    language: Annotated[str, Form()] = "en-IN",
    engine: Annotated[str, Form()] = "auto",
    store_in_vault: Annotated[bool, Form()] = False,
    company_id: Annotated[str | None, Form()] = None,
    thread_id: Annotated[str | None, Form()] = None,
    keyterms: Annotated[str | None, Form()] = None,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Transcribe an uploaded audio clip (WebM/Opus, Ogg, MP3, M4A, WAV) and optionally store in MediaVault."""
    if not settings.voice_streaming_stt_enabled:
        raise HTTPException(404, "Voice transcription is disabled")

    tenant_uuid = uuid.UUID(tenant_id)
    company_uuid = _optional_uuid(company_id, "company_id")
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(400, "Uploaded audio file is empty")
    if len(raw_bytes) > settings.media_max_upload_bytes:
        raise HTTPException(413, "Audio payload exceeds maximum upload size")

    parsed_keyterms: list[str] | None = None
    if keyterms and keyterms.strip():
        parsed_keyterms = [t.strip() for t in keyterms.split(",") if t.strip()][:40]

    filename = (file.filename or "voice-note.webm").strip() or "voice-note.webm"
    declared_mime = (file.content_type or "").split(";", 1)[0].strip() or None

    try:
        stt_result = await transcribe_audio(
            tenant_uuid,
            raw_bytes,
            filename=filename,
            declared_mime_type=declared_mime,
            language=language,
            engine=engine,
            keyterms=parsed_keyterms,
        )
    except VoiceSTTError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc

    stored_asset_dict: dict[str, Any] | None = None
    if store_in_vault and settings.media_vault_enabled:
        try:
            vault = MediaVault()
            stored = await vault.store_bytes(
                tenant_id=tenant_uuid,
                data=raw_bytes,
                filename=filename,
                declared_mime=declared_mime,
                source="voice_note",
                company_id=company_uuid,
                uploaded_by_user_id=_session_user_uuid(request),
                thread_id=(thread_id or "").strip() or None,
                extracted_text=stt_result.text or None,
                extra_metadata={
                    "duration_ms": stt_result.duration_ms,
                    "language": stt_result.language,
                    "stt_engine": stt_result.engine,
                },
                normalize_audio=False,
            )
            stored_asset_dict = stored.to_dict()
        except UnsupportedMediaError as exc:
            raise HTTPException(415, exc.reason) from exc
        except MediaTooLargeError as exc:
            raise HTTPException(413, str(exc)) from exc
        except MediaQuarantinedError as exc:
            raise HTTPException(422, str(exc)) from exc

    return {
        "transcript": stt_result.to_dict(),
        "asset": stored_asset_dict,
    }


@router.post("/voice/synthesize:stream")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.voice.synthesize.write",
    rate_limit="voice-synthesize",
    idempotency="read-only-speech-synthesis",
    audit_event="voice.synthesize.stream",
)
async def synthesize_voice_stream(
    body: SynthesizeStreamRequest,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
) -> StreamingResponse:
    """Synthesize agent text into speech, streaming either direct audio bytes or sentence-chunked SSE frames."""
    if not settings.voice_streaming_tts_enabled:
        raise HTTPException(404, "Streaming speech synthesis is disabled")

    tenant_uuid = uuid.UUID(tenant_id)
    accept = (request.headers.get("accept") or "").lower()
    use_sse = body.response_mode == "sse" or "text/event-stream" in accept

    if use_sse:
        # Validate engine/text eagerly before returning 200 SSE headers so missing credentials surface 503/422 cleanly.
        gen = stream_speech_chunks(
            tenant_uuid,
            body.text,
            language=body.language,
            engine=body.engine,
            voice=body.voice,
            speaking_rate=body.speaking_rate,
        )
        try:
            first_chunk = await anext(gen)
        except StopAsyncIteration as exc:
            raise HTTPException(422, "No speakable text provided") from exc
        except VoiceTTSError as exc:
            raise HTTPException(exc.status_code, exc.message) from exc

        async def _sse_iter() -> AsyncIterator[str]:
            def _frame(ev_name: str, payload: dict[str, Any], seq_num: int) -> str:
                return f"id: {seq_num}\nevent: {ev_name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"

            seq = 1
            yield _frame(
                "audio.delta",
                {
                    "sentence_index": first_chunk.sentence_index,
                    "text_segment": first_chunk.text_segment,
                    "mime_type": first_chunk.mime_type,
                    "engine": first_chunk.engine,
                    "audio_b64": base64.b64encode(first_chunk.audio_bytes).decode("ascii"),
                },
                seq,
            )
            try:
                async for chunk in gen:
                    if await request.is_disconnected():
                        break
                    seq += 1
                    yield _frame(
                        "audio.delta",
                        {
                            "sentence_index": chunk.sentence_index,
                            "text_segment": chunk.text_segment,
                            "mime_type": chunk.mime_type,
                            "engine": chunk.engine,
                            "audio_b64": base64.b64encode(chunk.audio_bytes).decode("ascii"),
                        },
                        seq,
                    )
                seq += 1
                yield _frame("audio.completed", {"chunks": seq - 1, "engine": first_chunk.engine}, seq)
            except VoiceTTSError as exc:
                seq += 1
                yield _frame("audio.error", {"code": exc.code, "message": exc.message}, seq)

        return StreamingResponse(
            _sse_iter(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )

    # Direct audio mode: for MP3-capable providers stream sentence chunks directly; for WAV merge valid RIFF container.
    try:
        audio_bytes, mime_type, engine_used = await synthesize_speech(
            tenant_uuid,
            body.text,
            language=body.language,
            engine=body.engine,
            voice=body.voice,
            speaking_rate=body.speaking_rate,
        )
    except VoiceTTSError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc

    async def _bytes_iter() -> AsyncIterator[bytes]:
        step = 32_768
        for offset in range(0, len(audio_bytes), step):
            yield audio_bytes[offset : offset + step]

    return StreamingResponse(
        _bytes_iter(),
        media_type=mime_type,
        headers={
            "Cache-Control": "no-store",
            "X-Voice-Engine": engine_used,
        },
    )


@router.websocket("/ws/voice/stt")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.voice.stt.websocket",
    rate_limit="websocket-connect",
    idempotency="not_idempotent-websocket-dictation",
    audit_event="voice.stt.websocket.connect",
)
async def websocket_streaming_stt(websocket: WebSocket) -> None:
    """Authenticated WebSocket dictation stream accepting binary audio frames + JSON flush/stop controls."""
    if not settings.voice_streaming_stt_enabled:
        await websocket.close(code=1008, reason="Streaming STT is disabled")
        return

    try:
        auth_ctx = await authenticate_voice_websocket(websocket)
    except WebSocketAuthError as exc:
        await websocket.close(code=1013 if exc.code == "auth_unavailable" else 1008, reason=exc.message[:120])
        return
    # enterprise-gate: broad-except-ok reason=websocket-handshake-auth-backend-error-fails-closed
    except Exception:
        await websocket.close(code=1013, reason="Session validation temporarily unavailable")
        return

    tenant_uuid: uuid.UUID = auth_ctx["tenant_uuid"]
    await websocket.accept()

    language = "en-IN"
    engine = "auto"
    mime_type = "audio/webm"
    keyterms: list[str] = []
    audio_buffer = bytearray()

    await websocket.send_json(
        {
            "type": "stt.ready",
            "language": language,
            "engine": engine,
        }
    )

    async def _flush_buffer(*, final: bool) -> None:
        if not audio_buffer:
            await websocket.send_json(
                {
                    "type": "transcript.final" if final else "transcript.interim",
                    "text": "",
                    "language": language,
                    "duration_ms": 0,
                }
            )
            return
        ext = "wav" if "wav" in mime_type else ("ogg" if "ogg" in mime_type else "webm")
        result = await transcribe_audio(
            tenant_uuid,
            bytes(audio_buffer),
            filename=f"stream.{ext}",
            declared_mime_type=mime_type.split(";", 1)[0].strip() or None,
            language=language,
            engine=engine,
            keyterms=keyterms or None,
        )
        await websocket.send_json(
            {
                "type": "transcript.final" if final else "transcript.interim",
                **result.to_dict(),
            }
        )
        if final:
            audio_buffer.clear()

    idle_timeout_s = float(getattr(settings, "voice_ws_idle_timeout_seconds", 300.0) or 300.0)
    try:
        while True:
            try:
                msg = await asyncio.wait_for(websocket.receive(), timeout=idle_timeout_s)
            except TimeoutError:
                audio_buffer.clear()
                try:
                    await websocket.close(code=1000, reason="Voice dictation idle timeout")
                except RuntimeError:
                    pass
                break
            if msg.get("type") == "websocket.disconnect":
                break
            raw_bytes = msg.get("bytes")
            if raw_bytes is not None:
                if len(audio_buffer) + len(raw_bytes) > _MAX_WS_AUDIO_BUFFER_BYTES:
                    await websocket.send_json(
                        {
                            "type": "stt.error",
                            "code": "audio_buffer_exceeded",
                            "message": "Maximum audio utterance buffer exceeded",
                        }
                    )
                    audio_buffer.clear()
                    continue
                audio_buffer.extend(raw_bytes)
                await websocket.send_json(
                    {
                        "type": "audio.ack",
                        "buffered_bytes": len(audio_buffer),
                    }
                )
                continue

            raw_text = msg.get("text")
            if not raw_text:
                continue
            try:
                control = json.loads(raw_text)
            except json.JSONDecodeError:
                await websocket.send_json(
                    {"type": "stt.error", "code": "invalid_json", "message": "Invalid JSON frame"}
                )
                continue

            ctrl_type = str(control.get("type") or "").strip().lower()
            if ctrl_type == "config":
                if isinstance(control.get("language"), str) and control["language"].strip():
                    language = control["language"].strip()[:32]
                if isinstance(control.get("engine"), str) and control["engine"].strip():
                    engine = control["engine"].strip()[:32]
                if isinstance(control.get("mime_type"), str) and control["mime_type"].strip():
                    mime_type = control["mime_type"].strip()[:64]
                if isinstance(control.get("keyterms"), list):
                    keyterms = [str(k).strip() for k in control["keyterms"] if str(k).strip()][:40]
                await websocket.send_json(
                    {
                        "type": "stt.configured",
                        "language": language,
                        "engine": engine,
                        "mime_type": mime_type,
                    }
                )
            elif ctrl_type == "ping":
                await websocket.send_json({"type": "pong"})
            elif ctrl_type in {"flush", "interim"}:
                try:
                    await _flush_buffer(final=False)
                except VoiceSTTError as exc:
                    await websocket.send_json({"type": "stt.error", "code": exc.code, "message": exc.message})
            elif ctrl_type in {"stop", "commit", "final"}:
                try:
                    await _flush_buffer(final=True)
                except VoiceSTTError as exc:
                    await websocket.send_json({"type": "stt.error", "code": exc.code, "message": exc.message})
                if ctrl_type == "stop":
                    break
    except WebSocketDisconnect:
        return
    # enterprise-gate: broad-except-ok reason=websocket-stt-loop-logs-and-fails-closed-on-transport-error
    except Exception as exc:
        logger.warning("voice_ws_stt_failed", error_type=type(exc).__name__)
        try:
            await websocket.close(code=1011, reason="Voice dictation stream failed")
        except RuntimeError:
            pass
