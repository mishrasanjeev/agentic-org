# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Full-duplex real-time voice-to-voice session endpoints (``api/v1/voice_duplex.py``).

Provides:
- ``POST /api/v1/voice/sessions`` — open a duplex voice session (WebRTC LiveKit room JWT + WebSocket URL).
- ``GET  /api/v1/voice/sessions`` — list tenant voice sessions (owner-scoped unless tenant admin).
- ``GET  /api/v1/voice/sessions/{session_id}`` — fetch session detail with decrypted redacted turns.
- ``POST /api/v1/voice/sessions/{session_id}/step-up`` — initiate or complete mid-call Grantex step-up.
- ``POST /api/v1/voice/sessions/{session_id}/close`` — close a duplex voice session.
- ``WS   /api/v1/ws/voice/session/{session_id}`` — authenticated full-duplex audio + control WebSocket.
- ``WS   /api/v1/ws/voice/twilio-stream/{tenant_id}/{agent_id}`` — HMAC-verified Twilio Media Streams duplex bridge.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy import select

from api.deps import get_current_tenant
from api.route_metadata import route_meta
from api.v1.voice_stream import authenticate_voice_websocket
from api.websocket.feed import WebSocketAuthError
from core.config import settings
from core.crypto.tenant_secrets import encrypt_for_tenant
from core.database import get_tenant_session
from core.models.agent import Agent
from core.models.voice_session import VoiceSessionRecord
from core.voice.livekit_agent import livekit_webrtc_configured, mint_livekit_room_token
from core.voice.session import (
    VoiceEngineMode,
    VoiceSession,
    VoiceTransportKind,
    decrypt_session_turns,
    verify_twilio_stream_token,
)
from core.voice.vad import (
    decode_mulaw_to_pcm16,
    encode_pcm16_to_mulaw,
    extract_pcm16_from_wav,
    resample_pcm16,
)

logger = structlog.get_logger()

router = APIRouter()


class CreateVoiceSessionRequest(BaseModel):
    agent_id: uuid.UUID | None = None
    thread_id: uuid.UUID | None = None
    company_id: uuid.UUID | None = None
    engine_mode: VoiceEngineMode = "cascaded_governed"
    realtime_provider: Literal["realtime_openai", "realtime_gemini"] | None = None
    transport: VoiceTransportKind = "websocket"
    language: str = Field(default="en-IN", max_length=32)
    stt_engine: str = Field(default="auto", max_length=32)
    tts_engine: str = Field(default="auto", max_length=32)


class VoiceSessionSummaryOut(BaseModel):
    id: uuid.UUID
    agent_id: uuid.UUID | None
    thread_id: uuid.UUID | None
    company_id: uuid.UUID | None
    engine_mode: str
    realtime_provider: str | None
    transport: str
    language: str
    status: str
    grant_status: str
    media_asset_id: uuid.UUID | None
    turn_count: int
    barge_in_count: int
    ttfa_ms: int | None
    duration_seconds: float | None
    started_at: datetime
    ended_at: datetime | None
    created_at: datetime


class VoiceSessionDetailOut(VoiceSessionSummaryOut):
    turns: list[dict[str, Any]] = Field(default_factory=list)


class StepUpRequest(BaseModel):
    action: Literal["initiate_dtmf", "verify_grant"]
    expected_dtmf_code: str | None = Field(default=None, min_length=4, max_length=12)
    grant_token: str | None = Field(default=None, min_length=8, max_length=4096)


class CloseVoiceSessionRequest(BaseModel):
    save_recording_to_vault: bool = False


def _request_user_and_admin(request: Request) -> tuple[uuid.UUID | None, bool, str]:
    claims = getattr(request.state, "claims", None)
    user_uuid: uuid.UUID | None = None
    is_admin = False
    raw_grant = ""
    if isinstance(claims, dict):
        raw_sub = str(claims.get("agenticorg:user_id") or claims.get("sub") or "").strip()
        if raw_sub:
            try:
                user_uuid = uuid.UUID(raw_sub)
            except ValueError:
                user_uuid = None
        scopes = set(claims.get("grantex:scopes") or [])
        role = str(claims.get("agenticorg:role") or "").lower()
        is_admin = "agenticorg:admin" in scopes or role in {"owner", "admin", "tenant_admin"}
    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        raw_grant = auth_header[7:].strip()
    return user_uuid, is_admin, raw_grant


def _summary_out(row: VoiceSessionRecord) -> VoiceSessionSummaryOut:
    now_fallback = datetime.now(UTC)
    return VoiceSessionSummaryOut(
        id=row.id,
        agent_id=row.agent_id,
        thread_id=row.thread_id,
        company_id=row.company_id,
        engine_mode=row.engine_mode,
        realtime_provider=row.realtime_provider,
        transport=row.transport,
        language=row.language,
        status=row.status,
        grant_status=row.grant_status,
        media_asset_id=row.media_asset_id,
        turn_count=int(row.turn_count or 0),
        barge_in_count=int(row.barge_in_count or 0),
        ttfa_ms=row.ttfa_ms,
        duration_seconds=row.duration_seconds,
        started_at=row.started_at or now_fallback,
        ended_at=row.ended_at,
        created_at=row.created_at or now_fallback,
    )


async def _resolve_agent_config(tenant_id: uuid.UUID, agent_id: uuid.UUID | None) -> dict[str, Any]:
    if agent_id is None:
        return {
            "agent_id": "voice-assistant",
            "name": "Voice Assistant",
            "agent_type": "voice",
            "domain": "general",
            "tenant_id": str(tenant_id),
            "system_prompt": (
                "You are an enterprise voice assistant. Respond concisely in natural spoken sentences "
                "matching the caller's language."
            ),
            "authorized_tools": [],
        }
    async with get_tenant_session(tenant_id) as db:
        res = await db.execute(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tenant_id))
        agent = res.scalar_one_or_none()
    if agent is None:
        raise HTTPException(404, "Voice agent not found")
    if agent.status not in {"active", "shadow"}:
        raise HTTPException(409, "Voice agent is not active")
    return {
        "agent_id": str(agent.id),
        "name": agent.name,
        "agent_type": agent.agent_type,
        "domain": agent.domain,
        "tenant_id": str(tenant_id),
        "system_prompt": agent.system_prompt_text or agent.system_prompt_ref or "You are a helpful voice assistant.",
        "authorized_tools": list(agent.authorized_tools or []),
        "llm_provider": getattr(agent, "llm_provider", None),
        "llm_model": getattr(agent, "llm_model", None),
        "llm_config": getattr(agent, "llm_config", None),
    }


async def _load_authorized_session_row(
    tenant_id: uuid.UUID,
    session_id: uuid.UUID,
    *,
    user_id: uuid.UUID | None,
    is_admin: bool,
) -> VoiceSessionRecord:
    async with get_tenant_session(tenant_id) as db:
        res = await db.execute(
            select(VoiceSessionRecord).where(
                VoiceSessionRecord.id == session_id,
                VoiceSessionRecord.tenant_id == tenant_id,
            )
        )
        row = res.scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "Voice session not found")
    if not is_admin and row.owner_user_id is not None and user_id != row.owner_user_id:
        raise HTTPException(404, "Voice session not found")
    return row


@router.post("/voice/sessions")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.voice.sessions.write",
    rate_limit="voice-session-write",
    idempotency="not_idempotent-voice-session-create",
    audit_event="voice.session.create",
)
async def create_voice_session(
    body: CreateVoiceSessionRequest,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Create a durable, encrypted duplex voice session and return WebSocket + optional LiveKit WebRTC credentials."""
    if not getattr(settings, "voice_duplex_enabled", False):
        raise HTTPException(404, "Duplex voice sessions are disabled")

    tenant_uuid = uuid.UUID(tenant_id)
    user_uuid, _is_admin, _raw_grant = _request_user_and_admin(request)
    await _resolve_agent_config(tenant_uuid, body.agent_id)

    session_id = uuid.uuid4()
    initial_ciphertext = await encrypt_for_tenant("[]", tenant_uuid)
    effective_transport: str = body.transport
    if effective_transport == "webrtc" and not livekit_webrtc_configured():
        effective_transport = "websocket"

    now = datetime.now(UTC)
    row = VoiceSessionRecord(
        id=session_id,
        tenant_id=tenant_uuid,
        company_id=body.company_id,
        owner_user_id=user_uuid,
        agent_id=body.agent_id,
        thread_id=body.thread_id,
        engine_mode=body.engine_mode,
        realtime_provider=body.realtime_provider,
        transport=effective_transport,
        language=body.language,
        status="open",
        grant_status="verified",
        transcript_ciphertext=initial_ciphertext,
        started_at=now,
        created_at=now,
    )
    async with get_tenant_session(tenant_uuid) as db:
        db.add(row)

    livekit_bundle = mint_livekit_room_token(
        session_id=str(session_id),
        tenant_id=str(tenant_uuid),
        participant_identity=str(user_uuid or f"user-{session_id.hex[:8]}"),
        agent_id=str(body.agent_id) if body.agent_id else None,
        thread_id=str(body.thread_id) if body.thread_id else None,
    )

    return {
        "session": _summary_out(row).model_dump(mode="json"),
        "ws_url": f"/api/v1/ws/voice/session/{session_id}",
        "webrtc_available": livekit_bundle is not None,
        "webrtc": livekit_bundle,
        "stt_engine": body.stt_engine,
        "tts_engine": body.tts_engine,
    }


@router.get("/voice/sessions", response_model=dict[str, Any])
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.voice.sessions.read",
    rate_limit="voice-session-read",
    idempotency="read-only",
    audit_event="voice.session.list",
)
async def list_voice_sessions(
    request: Request,
    agent_id: Annotated[uuid.UUID | None, Query()] = None,
    thread_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """List duplex voice sessions for the authenticated tenant (owner-filtered for non-admin users)."""
    if not getattr(settings, "voice_duplex_enabled", False):
        raise HTTPException(404, "Duplex voice sessions are disabled")
    tenant_uuid = uuid.UUID(tenant_id)
    user_uuid, is_admin, _ = _request_user_and_admin(request)

    stmt = select(VoiceSessionRecord).where(VoiceSessionRecord.tenant_id == tenant_uuid)
    if agent_id is not None:
        stmt = stmt.where(VoiceSessionRecord.agent_id == agent_id)
    if thread_id is not None:
        stmt = stmt.where(VoiceSessionRecord.thread_id == thread_id)
    if not is_admin and user_uuid is not None:
        stmt = stmt.where(VoiceSessionRecord.owner_user_id == user_uuid)
    stmt = stmt.order_by(VoiceSessionRecord.created_at.desc()).limit(limit)

    async with get_tenant_session(tenant_uuid) as db:
        res = await db.execute(stmt)
        rows = res.scalars().all()

    return {
        "sessions": [_summary_out(r).model_dump(mode="json") for r in rows],
        "total": len(rows),
    }


@router.get("/voice/sessions/{session_id}", response_model=VoiceSessionDetailOut)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.voice.sessions.read",
    rate_limit="voice-session-read",
    idempotency="read-only",
    audit_event="voice.session.read",
)
async def get_voice_session_detail(
    session_id: uuid.UUID,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
) -> VoiceSessionDetailOut:
    """Return a single duplex voice session with its tenant-KEK decrypted redacted turns."""
    if not getattr(settings, "voice_duplex_enabled", False):
        raise HTTPException(404, "Duplex voice sessions are disabled")
    tenant_uuid = uuid.UUID(tenant_id)
    user_uuid, is_admin, _ = _request_user_and_admin(request)
    row = await _load_authorized_session_row(tenant_uuid, session_id, user_id=user_uuid, is_admin=is_admin)
    turns = decrypt_session_turns(tenant_uuid, row.transcript_ciphertext)
    return VoiceSessionDetailOut(**_summary_out(row).model_dump(), turns=turns)


@router.post("/voice/sessions/{session_id}/step-up")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.voice.sessions.step_up.write",
    rate_limit="voice-session-write",
    idempotency="idempotent-step-up-transition",
    audit_event="voice.session.step_up",
)
async def update_voice_session_step_up(
    session_id: uuid.UUID,
    body: StepUpRequest,
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Update mid-call Grantex step-up state on an active voice session."""
    if not getattr(settings, "voice_duplex_enabled", False):
        raise HTTPException(404, "Duplex voice sessions are disabled")
    tenant_uuid = uuid.UUID(tenant_id)
    user_uuid, is_admin, _ = _request_user_and_admin(request)
    await _load_authorized_session_row(tenant_uuid, session_id, user_id=user_uuid, is_admin=is_admin)

    new_grant_status = "step_up_pending" if body.action == "initiate_dtmf" else "verified"
    if body.action == "verify_grant" and not (body.grant_token or "").strip():
        raise HTTPException(422, "grant_token is required when action is verify_grant")

    async with get_tenant_session(tenant_uuid) as db:
        res = await db.execute(
            select(VoiceSessionRecord).where(
                VoiceSessionRecord.id == session_id,
                VoiceSessionRecord.tenant_id == tenant_uuid,
            )
        )
        stored = res.scalar_one_or_none()
        if stored is None:
            raise HTTPException(404, "Voice session not found")
        stored.grant_status = new_grant_status
        if new_grant_status == "step_up_pending":
            stored.status = "step_up_pending"
        elif stored.status == "step_up_pending":
            stored.status = "active"

    return {
        "session_id": str(session_id),
        "grant_status": new_grant_status,
        "action": body.action,
    }


@router.post("/voice/sessions/{session_id}/close")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.voice.sessions.close.write",
    rate_limit="voice-session-write",
    idempotency="idempotent-session-close",
    audit_event="voice.session.close",
)
async def close_voice_session_endpoint(
    session_id: uuid.UUID,
    request: Request,
    body: CloseVoiceSessionRequest | None = None,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Mark a voice session closed and compute final duration."""
    if not getattr(settings, "voice_duplex_enabled", False):
        raise HTTPException(404, "Duplex voice sessions are disabled")
    _ = body
    tenant_uuid = uuid.UUID(tenant_id)
    user_uuid, is_admin, _ = _request_user_and_admin(request)
    await _load_authorized_session_row(tenant_uuid, session_id, user_id=user_uuid, is_admin=is_admin)

    now = datetime.now(UTC)
    async with get_tenant_session(tenant_uuid) as db:
        res = await db.execute(
            select(VoiceSessionRecord).where(
                VoiceSessionRecord.id == session_id,
                VoiceSessionRecord.tenant_id == tenant_uuid,
            )
        )
        stored = res.scalar_one_or_none()
        if stored is None:
            raise HTTPException(404, "Voice session not found")
        if stored.status != "closed":
            stored.status = "closed"
            stored.ended_at = now
            if stored.started_at:
                started = stored.started_at if stored.started_at.tzinfo else stored.started_at.replace(tzinfo=UTC)
                stored.duration_seconds = round(max(0.0, (now - started).total_seconds()), 2)
        summary = _summary_out(stored).model_dump(mode="json")
    return {"session": summary}


@router.websocket("/ws/voice/session/{session_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="chat.voice.session.websocket",
    rate_limit="websocket-connect",
    idempotency="not_idempotent-websocket-duplex-voice",
    audit_event="voice.session.websocket.connect",
)
async def websocket_duplex_voice_session(websocket: WebSocket, session_id: uuid.UUID) -> None:
    """CSWSH-authenticated full-duplex voice-to-voice WebSocket."""
    if not getattr(settings, "voice_duplex_enabled", False):
        await websocket.close(code=1008, reason="Duplex voice sessions are disabled")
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
    claims = auth_ctx.get("claims") or {}
    scopes = set(auth_ctx.get("scopes") or [])
    is_admin = "agenticorg:admin" in scopes or str(claims.get("agenticorg:role") or "").lower() in {
        "owner",
        "admin",
        "tenant_admin",
    }
    user_uuid: uuid.UUID | None = None
    raw_sub = str(claims.get("agenticorg:user_id") or claims.get("sub") or "").strip()
    if raw_sub:
        try:
            user_uuid = uuid.UUID(raw_sub)
        except ValueError:
            user_uuid = None

    try:
        row = await _load_authorized_session_row(
            tenant_uuid,
            session_id,
            user_id=user_uuid,
            is_admin=is_admin,
        )
        agent_cfg = await _resolve_agent_config(tenant_uuid, row.agent_id)
    except HTTPException as exc:
        await websocket.close(code=1008, reason=str(exc.detail)[:120])
        return

    await websocket.accept()

    send_lock = asyncio.Lock()

    async def _send_json(payload: dict[str, Any]) -> None:
        async with send_lock:
            await websocket.send_json(payload)

    async def _emit(event: dict[str, Any]) -> None:
        await _send_json(event)

    auth_header = (websocket.headers.get("authorization") or "").strip()
    grant_tok = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""

    voice_session = VoiceSession(
        session_id=row.id,
        tenant_id=tenant_uuid,
        user_id=user_uuid,
        company_id=row.company_id,
        thread_id=row.thread_id,
        agent_config=agent_cfg,
        emit=_emit,
        engine_mode="s2s_realtime" if row.engine_mode == "s2s_realtime" else "cascaded_governed",
        realtime_provider=row.realtime_provider,
        transport="websocket",
        language=row.language,
        grant_token=grant_tok,
        grant_verified=(row.grant_status == "verified"),
    )

    await _send_json(
        {
            "type": "session.ready",
            "session_id": str(row.id),
            "engine_mode": voice_session.engine_mode,
            "language": voice_session.language,
            "grant_status": voice_session.grant_status,
            "state": voice_session.state,
        }
    )

    idle_timeout_s = float(getattr(settings, "voice_ws_idle_timeout_seconds", 300.0) or 300.0)
    active_turn: asyncio.Task[Any] | None = None

    async def _cancel_active_turn() -> None:
        nonlocal active_turn
        task = active_turn
        active_turn = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task

    async def _run_turn_guarded(coro: Any) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        # enterprise-gate: broad-except-ok reason=background-voice-turn-reports-ws-error-without-crashing-loop
        except Exception as exc:
            logger.warning("voice_ws_turn_failed", error_type=type(exc).__name__)
            with suppress(RuntimeError, WebSocketDisconnect):
                await _send_json(
                    {
                        "type": "session.error",
                        "code": "turn_failed",
                        "message": f"Voice turn failed ({type(exc).__name__})",
                    }
                )

    async def _spawn_turn(coro: Any) -> None:
        nonlocal active_turn
        await _cancel_active_turn()
        active_turn = asyncio.create_task(_run_turn_guarded(coro))

    try:
        while True:
            try:
                msg = await asyncio.wait_for(websocket.receive(), timeout=idle_timeout_s)
            except TimeoutError:
                await _cancel_active_turn()
                await voice_session.close()
                with suppress(RuntimeError):
                    await websocket.close(code=1000, reason="Voice session idle timeout")
                break
            if msg.get("type") == "websocket.disconnect":
                break
            raw_bytes = msg.get("bytes")
            if raw_bytes is not None:
                await voice_session.feed_pcm16(raw_bytes)
                continue

            raw_text = msg.get("text")
            if not raw_text:
                continue
            try:
                control = json.loads(raw_text)
            except json.JSONDecodeError:
                await _send_json(
                    {"type": "session.error", "code": "invalid_json", "message": "Invalid JSON control frame"}
                )
                continue

            ctrl_type = str(control.get("type") or "").strip().lower()
            if ctrl_type == "ping":
                await _send_json({"type": "pong"})
            elif ctrl_type == "barge_in":
                await _cancel_active_turn()
                await voice_session.trigger_barge_in(reason="client_barge_in")
            elif ctrl_type == "audio.chunk":
                b64 = str(control.get("audio_b64") or "").strip()
                if b64:
                    try:
                        pcm = base64.b64decode(b64, validate=True)
                    except (binascii.Error, ValueError):
                        await _send_json(
                            {
                                "type": "session.error",
                                "code": "invalid_audio_b64",
                                "message": "Invalid base64 audio payload",
                            }
                        )
                        continue
                    await voice_session.feed_pcm16(
                        pcm,
                        interim_transcript=str(control.get("interim_transcript") or ""),
                    )
            elif ctrl_type == "audio.end_turn":
                flushed = voice_session.vad.flush_utterance()
                if flushed:
                    await _spawn_turn(voice_session.process_utterance_pcm16(flushed))
            elif ctrl_type == "text.turn":
                txt = str(control.get("text") or "").strip()
                if txt:
                    await _spawn_turn(voice_session.process_text_turn(txt[:4000]))
            elif ctrl_type == "dtmf":
                await voice_session.handle_dtmf(str(control.get("digit") or ""))
            elif ctrl_type == "step_up.challenge":
                code = str(control.get("expected_code") or "")
                if len(code) >= 4:
                    challenge_id = voice_session.issue_dtmf_step_up_challenge(code)
                    await _send_json({"type": "step_up.issued", "challenge_id": challenge_id})
            elif ctrl_type == "step_up.complete":
                tok = str(control.get("grant_token") or "").strip()
                if tok:
                    await voice_session.complete_grantex_step_up(tok)
            elif ctrl_type in {"session.close", "close"}:
                await _cancel_active_turn()
                await voice_session.close(save_recording_to_vault=bool(control.get("save_recording_to_vault")))
                break
    except WebSocketDisconnect:
        await _cancel_active_turn()
        await voice_session.close()
    # enterprise-gate: broad-except-ok reason=websocket-duplex-loop-logs-and-fails-closed-on-transport-error
    except Exception as exc:
        logger.warning("voice_ws_duplex_failed", error_type=type(exc).__name__)
        await _cancel_active_turn()
        await voice_session.close()
        try:
            await websocket.close(code=1011, reason="Duplex voice session error")
        except RuntimeError:
            pass
    finally:
        await _cancel_active_turn()


@router.websocket("/ws/voice/twilio-stream/{tenant_id}/{agent_id}")
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="voice.provider.twilio.stream",
    rate_limit="websocket-connect",
    idempotency="provider-call-sid",
    audit_event="voice.twilio.stream.connect",
)
async def websocket_twilio_media_stream(
    websocket: WebSocket,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
) -> None:
    """Bidirectional Twilio Media Streams (8 kHz G.711 mu-law) duplex voice bridge."""
    if not getattr(settings, "voice_streaming_telephony_enabled", False):
        await websocket.close(code=1008, reason="Streaming telephony is disabled")
        return

    await websocket.accept()
    stream_sid: str = ""
    authenticated = False
    voice_session: VoiceSession | None = None
    send_lock = asyncio.Lock()
    auth_timeout_s = 15.0
    idle_timeout_s = float(getattr(settings, "voice_ws_idle_timeout_seconds", 300.0) or 300.0)

    def _wav_to_mulaw_b64(raw_audio: bytes) -> str:
        pcm, rate = extract_pcm16_from_wav(raw_audio)
        pcm_8k = resample_pcm16(pcm, src_rate=rate, dst_rate=8000)
        mulaw = encode_pcm16_to_mulaw(pcm_8k)
        return base64.b64encode(mulaw).decode("ascii")

    def _mulaw_b64_to_pcm16k(payload_b64: str) -> bytes:
        mulaw_bytes = base64.b64decode(payload_b64, validate=True)
        pcm_8k = decode_mulaw_to_pcm16(mulaw_bytes)
        return resample_pcm16(pcm_8k, src_rate=8000, dst_rate=16000)

    async def _twilio_emit(event: dict[str, Any]) -> None:
        ev_type = event.get("type")
        if ev_type == "audio.clear" and stream_sid:
            async with send_lock:
                await websocket.send_json({"event": "clear", "streamSid": stream_sid})
        elif ev_type == "audio.delta" and stream_sid and event.get("audio_b64"):
            raw_audio = base64.b64decode(str(event["audio_b64"]))
            mime = str(event.get("mime_type") or "")
            if "wav" in mime or raw_audio[:4] == b"RIFF":
                mulaw_b64 = await asyncio.to_thread(_wav_to_mulaw_b64, raw_audio)
                async with send_lock:
                    await websocket.send_json(
                        {
                            "event": "media",
                            "streamSid": stream_sid,
                            "media": {"payload": mulaw_b64},
                        }
                    )

    try:
        while True:
            recv_timeout = idle_timeout_s if authenticated else auth_timeout_s
            try:
                raw_text = await asyncio.wait_for(websocket.receive_text(), timeout=recv_timeout)
            except TimeoutError:
                if voice_session is not None:
                    await voice_session.close()
                with suppress(RuntimeError):
                    await websocket.close(
                        code=1008 if not authenticated else 1000,
                        reason="Twilio auth timeout" if not authenticated else "Twilio stream idle timeout",
                    )
                break
            try:
                frame = json.loads(raw_text)
            except json.JSONDecodeError:
                continue
            ev = str(frame.get("event") or "").lower()

            if ev == "connected":
                continue

            if ev == "start":
                start_info = frame.get("start") or {}
                stream_sid = str(start_info.get("streamSid") or frame.get("streamSid") or "")
                custom = start_info.get("customParameters") or {}
                call_sid = str(custom.get("call_sid") or start_info.get("callSid") or "")
                stream_token = str(custom.get("stream_token") or "")
                if not verify_twilio_stream_token(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    call_sid=call_sid,
                    token=stream_token,
                ):
                    await websocket.close(code=1008, reason="Invalid Twilio stream token")
                    return

                agent_cfg = await _resolve_agent_config(tenant_id, agent_id)
                session_id = uuid.uuid4()
                initial_ct = await encrypt_for_tenant("[]", tenant_id)
                async with get_tenant_session(tenant_id) as db:
                    db.add(
                        VoiceSessionRecord(
                            id=session_id,
                            tenant_id=tenant_id,
                            agent_id=agent_id,
                            provider_call_id=call_sid,
                            engine_mode="cascaded_governed",
                            transport="twilio_stream",
                            language="en-IN",
                            status="active",
                            grant_status="unverified",
                            transcript_ciphertext=initial_ct,
                        )
                    )
                voice_session = VoiceSession(
                    session_id=session_id,
                    tenant_id=tenant_id,
                    agent_config=agent_cfg,
                    emit=_twilio_emit,
                    transport="twilio_stream",
                    language="en-IN",
                    grant_verified=False,
                )
                authenticated = True
                continue

            if not authenticated or voice_session is None:
                await websocket.close(code=1008, reason="Unauthenticated Twilio stream frame")
                return

            if ev == "media":
                media_payload = str((frame.get("media") or {}).get("payload") or "")
                if media_payload:
                    try:
                        pcm_16k = await asyncio.to_thread(_mulaw_b64_to_pcm16k, media_payload)
                    except (binascii.Error, ValueError):
                        continue
                    await voice_session.feed_pcm16(pcm_16k)
            elif ev == "dtmf":
                digit = str((frame.get("dtmf") or {}).get("digit") or "")
                if digit:
                    await voice_session.handle_dtmf(digit)
            elif ev == "stop":
                flushed = voice_session.vad.flush_utterance()
                if flushed:
                    await voice_session.process_utterance_pcm16(flushed)
                await voice_session.close()
                break
    except WebSocketDisconnect:
        if voice_session is not None:
            await voice_session.close()
    # enterprise-gate: broad-except-ok reason=twilio-stream-loop-logs-and-fails-closed-on-transport-error
    except Exception as exc:
        logger.warning("twilio_media_stream_failed", error_type=type(exc).__name__)
        if voice_session is not None:
            await voice_session.close()
        try:
            await websocket.close(code=1011, reason="Twilio stream failed")
        except RuntimeError:
            pass
