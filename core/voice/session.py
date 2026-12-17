# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Unified Dual-Engine Voice-to-Voice Session Orchestrator (``core/voice/session.py``).

Supports two governed voice execution engines behind a single transport-neutral
``VoiceSession`` interface (LiveKit WebRTC, WebSocket binary duplex, Twilio Media
Streams, and SIP trunks):

1. ``cascaded_governed``:
   20 ms VAD -> Pluggable STT (Sarvam / Deepgram / Azure / Google / Whisper) ->
   Multilingual pre-LLM spoken PII redaction -> LangGraph ``run_agent`` with
   >600 ms async filler speech -> Sentence-chunked streaming TTS, tracking exact
   ``text_spoken`` as audio chunks are delivered.

2. ``s2s_realtime``:
   Native Speech-to-Speech Realtime adapters (``OpenAIRealtimeAdapter`` for
   ``gpt-realtime-2.1`` / ``gpt-realtime-2.1-mini`` and ``GeminiLiveAdapter`` for
   ``gemini-3.8-live``) where every model ``function_call`` event is intercepted
   and routed through ``ToolGateway`` + Grantex scope & grant verification +
   audit logging, falling back cleanly to ``cascaded_governed`` if no realtime
   credential is configured.

Includes:
- 5-stage ``<80 ms`` barge-in (``audio.clear`` transport flush + task cancel +
  ``text_spoken`` history truncation + counter telemetry + ``listening`` reset).
- Isolated DTMF keypad capture (never entering STT transcripts or LLM prompts)
  and mid-call Grantex step-up hot-swap.
- Graceful ``hitl_triggered`` spoken confirmation + warm supervisor transfer.
- Tenant-KEK encrypted ``VoiceSessionRecord`` persistence + optional
  ``ChatService`` thread turn synchronization.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
import structlog
from sqlalchemy import select

from core.ai_providers.resolver import ProviderNotConfigured, ResolvedCredential, get_provider_credential
from core.config import settings
from core.crypto.tenant_secrets import decrypt_for_tenant, encrypt_for_tenant
from core.database import get_tenant_session
from core.insights.context import entrypoint as insights_entrypoint
from core.models.voice_session import VoiceSessionRecord
from core.security.egress import build_pinned_async_transport
from core.speech import redaction as speech_redaction
from core.spend import context as spend_context
from core.voice.locales import is_indic_locale, normalize_voice_locale
from core.voice.stt import transcribe_audio
from core.voice.tts import stream_speech_chunks, strip_markdown_for_speech
from core.voice.vad import VoiceActivityDetector, wrap_pcm16_as_wav

logger = structlog.get_logger()

VoiceEngineMode = Literal["cascaded_governed", "s2s_realtime"]
VoiceTransportKind = Literal["webrtc", "websocket", "twilio_stream", "sip"]
VoiceAgentState = Literal["listening", "thinking", "speaking", "tool_calling", "step_up", "transferred", "closed"]

EventEmitter = Callable[[dict[str, Any]], Awaitable[None]]

# Restricted tool-scope allowlist for unauthenticated PSTN/SIP callers prior to step-up verification.
UNVERIFIED_CALLER_ALLOWED_SCOPES: frozenset[str] = frozenset(
    {
        "knowledge:read",
        "catalog:read",
        "faq:read",
        "appointments:availability.read",
        "support:ticket.status.read",
    }
)

_FILLER_PHRASES: dict[str, str] = {
    "en": "One moment while I check that for you.",
    "hi": "कृपया एक क्षण प्रतीक्षा करें, मैं अभी जांच कर रहा हूँ।",
    "ta": "தயவுசெய்து ஒரு நிமிடம் காத்திருங்கள், நான் சரிபார்க்கிறேன்.",
    "te": "దయచేसी ఒక్క క్షణం ఆగండి, నేను పరిశీలిస్తున్నాను.",
}


def filler_phrase_for_locale(language: str) -> str:
    """Return a short natural filler utterance for >600 ms tool execution."""
    spec = normalize_voice_locale(language)
    if spec.code == "hi-Latn":
        return "Ek moment rukiye, main abhi check kar raha hoon."
    prefix = spec.code.split("-", 1)[0]
    return _FILLER_PHRASES.get(prefix, _FILLER_PHRASES["en"])


@dataclass
class RealtimeTurnResponse:
    """Result produced by a native Speech-to-Speech Realtime adapter turn."""

    transcript_in: str
    response_text: str
    audio_chunks: list[tuple[bytes, str]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    provider: str = "realtime_openai"
    model: str = "gpt-realtime-2.1"


class RealtimeS2SAdapter:
    """Base interface for governed native Speech-to-Speech Realtime providers."""

    provider_slug: str = "realtime_openai"
    default_model: str = "gpt-realtime-2.1"

    def __init__(self, credential: ResolvedCredential, *, model: str | None = None) -> None:
        self.credential = credential
        self.model = model or self.default_model

    async def execute_audio_turn(
        self,
        *,
        tenant_id: uuid.UUID,
        agent_config: dict[str, Any],
        pcm16_bytes: bytes,
        language: str,
        grant_token: str,
        grant_verified: bool,
        tool_executor: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> RealtimeTurnResponse:
        raise NotImplementedError


class OpenAIRealtimeAdapter(RealtimeS2SAdapter):
    """OpenAI Realtime (``gpt-realtime-2.1`` / ``gpt-realtime-2.1-mini``) governed S2S adapter.

    Exchanges audio turns over DNS-pinned HTTPS/WebSocket session transport and
    routes every ``function_call`` item strictly through ``tool_executor``
    (backed by ``ToolGateway`` + Grantex grant verification).
    """

    provider_slug = "realtime_openai"
    default_model = "gpt-realtime-2.1"

    async def execute_audio_turn(
        self,
        *,
        tenant_id: uuid.UUID,
        agent_config: dict[str, Any],
        pcm16_bytes: bytes,
        language: str,
        grant_token: str,
        grant_verified: bool,
        tool_executor: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> RealtimeTurnResponse:
        wav_bytes = wrap_pcm16_as_wav(pcm16_bytes, sample_rate=16000)
        b64_audio = base64.b64encode(wav_bytes).decode("ascii")
        system_prompt = str(agent_config.get("system_prompt") or "You are a helpful enterprise voice agent.")
        authorized_tools = list(agent_config.get("authorized_tools") or [])
        if not grant_verified:
            authorized_tools = [t for t in authorized_tools if str(t) in UNVERIFIED_CALLER_ALLOWED_SCOPES]

        tool_defs = [
            {
                "type": "function",
                "function": {
                    "name": str(t_name),
                    "description": f"Execute governed enterprise tool {t_name}",
                    "parameters": {"type": "object", "additionalProperties": True},
                },
            }
            for t_name in authorized_tools[:32]
        ]

        payload: dict[str, Any] = {
            "model": self.model,
            "modalities": ["text", "audio"],
            "audio": {"voice": "alloy", "format": "pcm16"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_audio",
                            "input_audio": {"data": b64_audio, "format": "wav"},
                        }
                    ],
                },
            ],
        }
        if tool_defs:
            payload["tools"] = tool_defs

        async with httpx.AsyncClient(
            timeout=25.0,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.credential.secret}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"OpenAI Realtime S2S returned HTTP {resp.status_code}")
            body = resp.json()

            choices = body.get("choices") or [{}]
            msg = (choices[0].get("message") or {}) if choices else {}
            executed_tools: list[dict[str, Any]] = []

            raw_tool_calls = msg.get("tool_calls") or []
            if raw_tool_calls:
                followup_messages: list[dict[str, Any]] = list(payload["messages"]) + [msg]
                for tc in raw_tool_calls:
                    fn = tc.get("function") or {}
                    fn_name = str(fn.get("name") or "")
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    except (ValueError, TypeError):
                        parsed_args = {}
                    tool_out = await tool_executor(fn_name, parsed_args)
                    executed_tools.append({"tool": fn_name, "args": parsed_args, "result": tool_out})
                    followup_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
                            "content": json.dumps(tool_out, default=str),
                        }
                    )
                followup_payload = {
                    "model": self.model,
                    "modalities": ["text", "audio"],
                    "audio": {"voice": "alloy", "format": "pcm16"},
                    "messages": followup_messages,
                }
                resp2 = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.credential.secret}",
                        "Content-Type": "application/json",
                    },
                    json=followup_payload,
                )
                if resp2.status_code < 400:
                    body = resp2.json()
                    choices = body.get("choices") or [{}]
                    msg = (choices[0].get("message") or {}) if choices else {}

        audio_obj = msg.get("audio") or {}
        response_text = str(audio_obj.get("transcript") or msg.get("content") or "").strip()
        transcript_in = str(body.get("input_transcript") or "[Realtime audio turn]").strip()
        audio_chunks: list[tuple[bytes, str]] = []
        if isinstance(audio_obj.get("data"), str) and audio_obj["data"]:
            pcm_out = base64.b64decode(audio_obj["data"])
            audio_chunks.append((wrap_pcm16_as_wav(pcm_out, sample_rate=24000), "audio/wav"))

        return RealtimeTurnResponse(
            transcript_in=transcript_in,
            response_text=response_text,
            audio_chunks=audio_chunks,
            tool_calls=executed_tools,
            provider=self.provider_slug,
            model=self.model,
        )


class GeminiLiveAdapter(RealtimeS2SAdapter):
    """Google Gemini Live (``gemini-3.8-live``) governed multimodal S2S adapter."""

    provider_slug = "realtime_gemini"
    default_model = "gemini-3.8-live"

    async def execute_audio_turn(
        self,
        *,
        tenant_id: uuid.UUID,
        agent_config: dict[str, Any],
        pcm16_bytes: bytes,
        language: str,
        grant_token: str,
        grant_verified: bool,
        tool_executor: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> RealtimeTurnResponse:
        wav_bytes = wrap_pcm16_as_wav(pcm16_bytes, sample_rate=16000)
        b64_audio = base64.b64encode(wav_bytes).decode("ascii")
        system_prompt = str(agent_config.get("system_prompt") or "You are a helpful enterprise voice agent.")
        authorized_tools = list(agent_config.get("authorized_tools") or [])
        if not grant_verified:
            authorized_tools = [t for t in authorized_tools if str(t) in UNVERIFIED_CALLER_ALLOWED_SCOPES]

        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"inlineData": {"mimeType": "audio/wav", "data": b64_audio}},
                    ],
                }
            ],
            "generationConfig": {"responseModalities": ["TEXT", "AUDIO"]},
        }
        if authorized_tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": str(t_name),
                            "description": f"Execute governed enterprise tool {t_name}",
                            "parameters": {"type": "OBJECT"},
                        }
                        for t_name in authorized_tools[:32]
                    ]
                }
            ]

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        executed_tools: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            timeout=25.0,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                url,
                headers={"x-goog-api-key": self.credential.secret, "Content-Type": "application/json"},
                json=body,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Gemini Live S2S returned HTTP {resp.status_code}")
            payload = resp.json()

            candidates = payload.get("candidates") or [{}]
            parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
            fn_calls = [p["functionCall"] for p in parts if isinstance(p.get("functionCall"), dict)]
            if fn_calls:
                fn_response_parts: list[dict[str, Any]] = []
                for fc in fn_calls:
                    fn_name = str(fc.get("name") or "")
                    fn_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    tool_out = await tool_executor(fn_name, fn_args)
                    executed_tools.append({"tool": fn_name, "args": fn_args, "result": tool_out})
                    fn_response_parts.append(
                        {
                            "functionResponse": {
                                "name": fn_name,
                                "response": {"result": tool_out},
                            }
                        }
                    )
                body["contents"].append({"role": "model", "parts": parts})
                body["contents"].append({"role": "user", "parts": fn_response_parts})
                resp2 = await client.post(
                    url,
                    headers={"x-goog-api-key": self.credential.secret, "Content-Type": "application/json"},
                    json=body,
                )
                if resp2.status_code < 400:
                    payload = resp2.json()
                    candidates = payload.get("candidates") or [{}]
                    parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []

        text_segments: list[str] = []
        audio_chunks: list[tuple[bytes, str]] = []
        for part in parts:
            if isinstance(part.get("text"), str) and part["text"].strip():
                text_segments.append(part["text"].strip())
            inline = part.get("inlineData")
            if isinstance(inline, dict) and isinstance(inline.get("data"), str):
                mime = str(inline.get("mimeType") or "audio/wav")
                raw = base64.b64decode(inline["data"])
                if "pcm" in mime.lower():
                    raw = wrap_pcm16_as_wav(raw, sample_rate=24000)
                    mime = "audio/wav"
                audio_chunks.append((raw, mime))

        return RealtimeTurnResponse(
            transcript_in="[Realtime audio turn]",
            response_text=" ".join(text_segments).strip(),
            audio_chunks=audio_chunks,
            tool_calls=executed_tools,
            provider=self.provider_slug,
            model=self.model,
        )


async def resolve_realtime_s2s_adapter(
    tenant_id: uuid.UUID,
    *,
    preferred_provider: str | None = None,
    model: str | None = None,
) -> RealtimeS2SAdapter | None:
    """Resolve a tenant's configured S2S Realtime adapter, or None to fall back to cascaded."""
    order: tuple[str, ...]
    if preferred_provider == "realtime_gemini":
        order = ("realtime_gemini", "realtime_openai")
    elif preferred_provider == "realtime_openai":
        order = ("realtime_openai", "realtime_gemini")
    else:
        order = ("realtime_openai", "realtime_gemini")

    for slug in order:
        try:
            cred = await get_provider_credential(tenant_id, slug, "realtime")
            if slug == "realtime_gemini":
                return GeminiLiveAdapter(cred, model=model)
            return OpenAIRealtimeAdapter(cred, model=model)
        except ProviderNotConfigured:
            continue

    # Allow fallback to general openai/gemini LLM credentials when explicitly requested
    if preferred_provider in {None, "realtime_openai"}:
        try:
            cred = await get_provider_credential(tenant_id, "openai", "llm")
            return OpenAIRealtimeAdapter(cred, model=model)
        except ProviderNotConfigured:
            pass
    if preferred_provider in {None, "realtime_gemini"}:
        try:
            cred = await get_provider_credential(tenant_id, "gemini", "llm")
            return GeminiLiveAdapter(cred, model=model)
        except ProviderNotConfigured:
            pass
    return None


def build_twilio_stream_token(*, tenant_id: uuid.UUID, agent_id: uuid.UUID, call_sid: str) -> str:
    """Mint an HMAC-SHA256 token binding a Twilio Media Stream WebSocket to a verified webhook call."""
    secret = str(settings.secret_key or "local-dev-secret").encode("utf-8")
    msg = f"twilio-stream:{tenant_id}:{agent_id}:{call_sid}".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def verify_twilio_stream_token(*, tenant_id: uuid.UUID, agent_id: uuid.UUID, call_sid: str, token: str) -> bool:
    """Constant-time verification of a Twilio Media Stream token."""
    if not token or not call_sid:
        return False
    expected = build_twilio_stream_token(tenant_id=tenant_id, agent_id=agent_id, call_sid=call_sid)
    return hmac.compare_digest(expected, token.strip())


class VoiceSession:
    """Stateful full-duplex voice-to-voice session across WebRTC, WebSocket, and Telephony."""

    def __init__(
        self,
        *,
        session_id: uuid.UUID,
        tenant_id: uuid.UUID,
        agent_config: dict[str, Any],
        emit: EventEmitter,
        user_id: uuid.UUID | None = None,
        company_id: uuid.UUID | None = None,
        thread_id: uuid.UUID | None = None,
        engine_mode: VoiceEngineMode = "cascaded_governed",
        realtime_provider: str | None = None,
        transport: VoiceTransportKind = "websocket",
        language: str = "en-IN",
        stt_engine: str = "auto",
        tts_engine: str = "auto",
        grant_token: str = "",
        grant_verified: bool = False,
        filler_delay_seconds: float = 0.6,
    ) -> None:
        self.session_id = session_id
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.company_id = company_id
        self.thread_id = thread_id
        self.agent_config = dict(agent_config)
        self.emit = emit
        self.engine_mode: VoiceEngineMode = engine_mode
        self.realtime_provider = realtime_provider
        self.transport: VoiceTransportKind = transport
        self.language = language
        self.stt_engine = stt_engine
        self.tts_engine = tts_engine
        self.grant_token = grant_token
        self.grant_status: str = "verified" if (grant_verified or bool(grant_token)) else "unverified"
        self.filler_delay_seconds = filler_delay_seconds

        self.vad = VoiceActivityDetector(sample_rate=16000)
        self.state: VoiceAgentState = "listening"
        self.turns: list[dict[str, Any]] = []
        self.turn_count: int = 0
        self.barge_in_count: int = 0
        self.first_ttfa_ms: int | None = None

        self._active_turn_task: asyncio.Task[None] | None = None
        self._current_spoken_segments: list[str] = []
        self._current_full_response: str = ""
        # Isolated DTMF keypad buffer — NEVER appended to STT transcripts or LLM context!
        self._dtmf_buffer: list[str] = []
        self._pending_step_up_challenge_hash: str | None = None
        self._pending_step_up_id: str | None = None
        self._recorded_pcm16 = bytearray()
        self._started_monotonic = time.monotonic()

    @property
    def is_agent_speaking(self) -> bool:
        return self.state == "speaking"

    async def _set_state(self, new_state: VoiceAgentState, **extra: Any) -> None:
        self.state = new_state
        await self.emit(
            {
                "type": "session.state",
                "session_id": str(self.session_id),
                "state": new_state,
                "grant_status": self.grant_status,
                **extra,
            }
        )

    async def trigger_barge_in(self, *, reason: str = "vad_voice_detected") -> dict[str, Any]:
        """Execute 5-stage <80 ms barge-in interruption and truncate history to ``text_spoken``."""
        t0 = time.monotonic()
        # Stage 1: Immediate transport playback flush (<80 ms budget)
        await self.emit(
            {
                "type": "audio.clear",
                "session_id": str(self.session_id),
                "reason": reason,
                "latency_budget_ms": 80,
            }
        )

        # Stage 2: Cancel active LLM / TTS streaming task
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
            try:
                await self._active_turn_task
            except asyncio.CancelledError:
                pass
            self._active_turn_task = None

        # Stage 3: Truncate the last assistant turn strictly to what was actually spoken
        spoken_text = " ".join(s.strip() for s in self._current_spoken_segments if s.strip()).strip()
        if self.turns and self.turns[-1].get("role") == "agent" and not self.turns[-1].get("barge_in_finalized"):
            self.turns[-1]["text_spoken"] = spoken_text
            self.turns[-1]["text"] = spoken_text or "[Interrupted]"
            self.turns[-1]["barge_in_truncated"] = True
            self.turns[-1]["barge_in_finalized"] = True
        elif spoken_text or self._current_full_response:
            self.turns.append(
                {
                    "role": "agent",
                    "text": spoken_text or "[Interrupted]",
                    "text_spoken": spoken_text,
                    "full_planned_length": len(self._current_full_response),
                    "barge_in_truncated": True,
                    "barge_in_finalized": True,
                    "at": datetime.now(UTC).isoformat(),
                }
            )
        self._current_spoken_segments.clear()
        self._current_full_response = ""

        # Stage 4: Update telemetry and transition immediately to listening
        self.barge_in_count += 1
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        await self._set_state("listening", barge_in_count=self.barge_in_count, flush_ms=elapsed_ms)

        # Stage 5: Persist updated encrypted session state
        await self._persist_progress()
        return {
            "barge_in_count": self.barge_in_count,
            "text_spoken": spoken_text,
            "flush_ms": elapsed_ms,
        }

    def issue_dtmf_step_up_challenge(self, expected_code: str) -> str:
        """Register an out-of-band / keypad OTP challenge without storing plaintext digits."""
        clean = "".join(ch for ch in expected_code if ch.isdigit())
        if len(clean) < 4:
            raise ValueError("Step-up verification code must contain at least 4 digits")
        salt = secrets.token_hex(8)
        digest = hashlib.sha256(f"{salt}:{clean}".encode()).hexdigest()
        self._pending_step_up_challenge_hash = f"{salt}${digest}"
        self._pending_step_up_id = f"stepup_{uuid.uuid4().hex[:12]}"
        self._dtmf_buffer.clear()
        self.grant_status = "step_up_pending"
        return self._pending_step_up_id

    async def handle_dtmf(
        self,
        digit: str,
        *,
        on_verified_mint_grant: Callable[[], Awaitable[str]] | None = None,
    ) -> dict[str, Any]:
        """Capture keypad digits in an isolated buffer that NEVER touches STT or LLM prompts.

        ``#`` submits the accumulated digits against any active step-up challenge;
        ``*`` clears the buffer. Digits themselves are never echoed in events or logs.
        """
        clean = (digit or "").strip()
        if not clean or clean not in {"0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "*", "#"}:
            return {"accepted": False, "reason": "invalid_dtmf_symbol"}

        if clean == "*":
            self._dtmf_buffer.clear()
            await self.emit({"type": "dtmf.cleared", "session_id": str(self.session_id)})
            return {"accepted": True, "action": "cleared", "buffered_count": 0}

        if clean != "#":
            if len(self._dtmf_buffer) < 16:
                self._dtmf_buffer.append(clean)
            await self.emit(
                {
                    "type": "dtmf.captured",
                    "session_id": str(self.session_id),
                    "buffered_count": len(self._dtmf_buffer),
                }
            )
            return {"accepted": True, "action": "buffered", "buffered_count": len(self._dtmf_buffer)}

        # '#' submits the isolated buffer
        submitted = "".join(self._dtmf_buffer)
        self._dtmf_buffer.clear()
        if not self._pending_step_up_challenge_hash:
            return {"accepted": True, "action": "no_active_challenge", "verified": False}

        salt, expected_digest = self._pending_step_up_challenge_hash.split("$", 1)
        actual_digest = hashlib.sha256(f"{salt}:{submitted}".encode()).hexdigest()
        if not hmac.compare_digest(actual_digest, expected_digest):
            await self.emit(
                {
                    "type": "grantex.step_up",
                    "session_id": str(self.session_id),
                    "status": "verification_failed",
                }
            )
            return {"accepted": True, "action": "submitted", "verified": False}

        self._pending_step_up_challenge_hash = None
        new_token = (
            await on_verified_mint_grant() if on_verified_mint_grant is not None else f"verified:{self.session_id}"
        )
        await self.complete_grantex_step_up(new_token)
        return {"accepted": True, "action": "submitted", "verified": True, "grant_status": self.grant_status}

    async def complete_grantex_step_up(self, grant_token: str) -> None:
        """Hot-swap a verified Grantex delegated token into the live session without dropping audio."""
        if not grant_token or not grant_token.strip():
            raise ValueError("grant_token must be non-empty")
        self.grant_token = grant_token.strip()
        self.grant_status = "verified"
        self._pending_step_up_challenge_hash = None
        await self.emit(
            {
                "type": "grantex.step_up",
                "session_id": str(self.session_id),
                "status": "verified",
                "grant_status": "verified",
            }
        )
        if self.state == "step_up":
            await self._set_state("listening")
        await self._persist_progress()

    async def feed_pcm16(self, pcm16_bytes: bytes, *, interim_transcript: str = "") -> list[str]:
        """Feed 16 kHz mono 16-bit PCM frames into VAD; trigger barge-in or turn execution automatically."""
        if not pcm16_bytes:
            return []
        if len(self._recorded_pcm16) < 20 * 1024 * 1024:
            self._recorded_pcm16.extend(pcm16_bytes)

        vad_events = self.vad.process_pcm16(
            pcm16_bytes,
            is_agent_speaking=self.is_agent_speaking,
            interim_transcript=interim_transcript,
        )
        emitted_kinds: list[str] = []
        for ev in vad_events:
            emitted_kinds.append(ev.kind)
            if ev.kind == "barge_in":
                await self.trigger_barge_in(reason="vad_sustained_speech")
            elif ev.kind == "speech_started":
                await self.emit(
                    {
                        "type": "vad.speech_started",
                        "session_id": str(self.session_id),
                        "rms_db": round(ev.rms_db, 2),
                    }
                )
            elif ev.kind == "confirmed_eot" and ev.utterance_pcm16:
                await self.start_audio_turn(ev.utterance_pcm16)
        return emitted_kinds

    async def start_audio_turn(self, utterance_pcm16: bytes) -> None:
        """Launch a cancellable turn task so incoming barge-in frames can abort playback mid-sentence."""
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
            try:
                await self._active_turn_task
            except asyncio.CancelledError:
                pass
        self._active_turn_task = asyncio.create_task(self.process_utterance_pcm16(utterance_pcm16))

    async def _execute_governed_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Execute a tool call from S2S Realtime through ToolGateway + Grantex authority checks."""
        authorized = {str(t) for t in (self.agent_config.get("authorized_tools") or [])}
        if tool_name not in authorized:
            return {"status": "denied", "error": f"Tool {tool_name!r} is not authorized for this agent"}
        if self.grant_status != "verified" and tool_name not in UNVERIFIED_CALLER_ALLOWED_SCOPES:
            await self._set_state("step_up", required_tool=tool_name)
            await self.emit(
                {
                    "type": "grantex.step_up",
                    "session_id": str(self.session_id),
                    "status": "required",
                    "tool": tool_name,
                }
            )
            return {
                "status": "step_up_required",
                "message": "Caller identity step-up verification is required before executing this action.",
            }

        await self._set_state("tool_calling", tool=tool_name)
        from core.tool_gateway.gateway import ToolGateway

        gateway = ToolGateway()
        execute_fn = getattr(gateway, "execute", None)
        if callable(execute_fn):
            res = await execute_fn(
                tool_name=tool_name,
                arguments=args,
                tenant_id=str(self.tenant_id),
                agent_id=str(self.agent_config.get("agent_id") or "voice-agent"),
                grant_token=self.grant_token,
            )
            return res if isinstance(res, dict) else {"result": res}
        return {"status": "unsupported", "tool": tool_name}

    async def process_utterance_pcm16(self, utterance_pcm16: bytes) -> dict[str, Any]:
        """Process one complete caller utterance end-to-end under the configured engine mode."""
        turn_started = time.monotonic()
        await self._set_state("thinking")

        if self.engine_mode == "s2s_realtime":
            adapter = await resolve_realtime_s2s_adapter(
                self.tenant_id,
                preferred_provider=self.realtime_provider,
            )
            if adapter is not None:
                s2s_out = await adapter.execute_audio_turn(
                    tenant_id=self.tenant_id,
                    agent_config=self.agent_config,
                    pcm16_bytes=utterance_pcm16,
                    language=self.language,
                    grant_token=self.grant_token,
                    grant_verified=(self.grant_status == "verified"),
                    tool_executor=self._execute_governed_tool,
                )
                redacted_in, redactions_in = speech_redaction.redact_text(s2s_out.transcript_in)
                redacted_out, _ = speech_redaction.redact_text(s2s_out.response_text)
                await self.emit(
                    {
                        "type": "transcript.final",
                        "session_id": str(self.session_id),
                        "role": "user",
                        "text": redacted_in,
                        "redacted": redactions_in,
                    }
                )
                return await self._deliver_agent_response(
                    user_text=redacted_in,
                    redactions=redactions_in,
                    agent_text=redacted_out,
                    pre_synthesized_chunks=s2s_out.audio_chunks,
                    tool_calls=s2s_out.tool_calls,
                    turn_started=turn_started,
                )

        # Governed Cascaded Engine: STT -> Pre-LLM Spoken PII Redaction -> LangGraph -> Streaming TTS
        wav_bytes = wrap_pcm16_as_wav(utterance_pcm16, sample_rate=16000)
        stt_res = await transcribe_audio(
            self.tenant_id,
            wav_bytes,
            filename="utterance.wav",
            declared_mime_type="audio/wav",
            language=self.language,
            engine=self.stt_engine,
        )
        effective_lang = stt_res.language if (self.language == "auto_detect" and stt_res.language) else self.language
        raw_user_text = stt_res.text.strip()
        if not raw_user_text:
            await self._set_state("listening")
            return {"status": "empty_utterance"}

        return await self.process_text_turn(
            raw_user_text,
            detected_language=effective_lang,
            turn_started=turn_started,
        )

    async def process_text_turn(
        self,
        raw_user_text: str,
        *,
        detected_language: str | None = None,
        turn_started: float | None = None,
    ) -> dict[str, Any]:
        """Execute a governed text/transcribed turn with pre-LLM redaction, >600 ms filler, and streaming TTS."""
        t0 = turn_started if turn_started is not None else time.monotonic()
        effective_lang = detected_language or ("en-IN" if self.language == "auto_detect" else self.language)

        # Pre-LLM spoken sensitive data redaction (Hindi/Indic/English cards, OTP, CVV, PIN, Aadhaar, PAN, GSTIN)
        redacted_user_text, redacted_items = speech_redaction.redact_text(raw_user_text)
        await self.emit(
            {
                "type": "transcript.final",
                "session_id": str(self.session_id),
                "role": "user",
                "text": redacted_user_text,
                "language": effective_lang,
                "redacted": redacted_items,
            }
        )
        await self._set_state("thinking")

        filler_task: asyncio.Task[None] | None = None
        if self.filler_delay_seconds > 0:
            filler_task = asyncio.create_task(self._maybe_emit_filler(effective_lang))

        try:
            run_result = await self._invoke_langgraph_agent(redacted_user_text, effective_lang)
        finally:
            if filler_task is not None and not filler_task.done():
                filler_task.cancel()
                try:
                    await filler_task
                except asyncio.CancelledError:
                    pass

        status = str(run_result.get("status") or "failed")
        tool_calls = list(run_result.get("tool_calls") or [])

        if status == "hitl_triggered":
            hitl_reason = str(run_result.get("hitl_reason") or "supervisor review")
            hitl_id = str(run_result.get("hitl_item_id") or run_result.get("run_id") or "")
            ref_suffix = f" Reference {hitl_id[:8]}." if hitl_id else ""
            confirmation = (
                f"I have queued this request for {hitl_reason}.{ref_suffix} "
                "Connecting a supervisor if you would like immediate assistance."
            )
            delivered = await self._deliver_agent_response(
                user_text=redacted_user_text,
                redactions=redacted_items,
                agent_text=confirmation,
                turn_started=t0,
                effective_language=effective_lang,
                tool_calls=tool_calls,
                hitl_item_id=hitl_id or None,
            )
            await self._set_state("transferred", hitl_reason=hitl_reason, hitl_item_id=hitl_id or None)
            await self.emit(
                {
                    "type": "hitl.transfer",
                    "session_id": str(self.session_id),
                    "reason": hitl_reason,
                    "hitl_item_id": hitl_id or None,
                }
            )
            await self._persist_progress(status_override="transferred")
            return {**delivered, "status": "hitl_triggered", "hitl_reason": hitl_reason}

        if status == "completed":
            output = run_result.get("output", {})
            if isinstance(output, dict):
                reply_text = str(output.get("response") or output.get("text") or json.dumps(output))
            else:
                reply_text = str(output)
        elif "scope" in str(run_result.get("error") or "").lower() and self.grant_status != "verified":
            await self._set_state("step_up")
            await self.emit(
                {
                    "type": "grantex.step_up",
                    "session_id": str(self.session_id),
                    "status": "required",
                }
            )
            reply_text = (
                "To complete that action, please verify your identity using the approval link sent to you "
                "or enter your verification code followed by the pound key."
            )
        else:
            reply_text = "I wasn't able to complete that request right now. Could you please try again?"

        return await self._deliver_agent_response(
            user_text=redacted_user_text,
            redactions=redacted_items,
            agent_text=reply_text,
            turn_started=t0,
            effective_language=effective_lang,
            tool_calls=tool_calls,
        )

    async def _maybe_emit_filler(self, language: str) -> None:
        await asyncio.sleep(self.filler_delay_seconds)
        phrase = filler_phrase_for_locale(language)
        await self.emit(
            {
                "type": "tool.filler",
                "session_id": str(self.session_id),
                "text": phrase,
                "language": language,
            }
        )

    async def _invoke_langgraph_agent(self, transcript_text: str, language: str) -> dict[str, Any]:
        from core.langgraph.runner import run_agent
        from core.llm.gemini_config import thinking_profile

        cfg = self.agent_config
        authorized_tools = list(cfg.get("authorized_tools") or [])
        if self.grant_status != "verified":
            authorized_tools = [t for t in authorized_tools if str(t) in UNVERIFIED_CALLER_ALLOWED_SCOPES]

        profile = thinking_profile(cfg.get("llm_config"))
        task_input = {
            "action": "voice_conversation",
            "inputs": {"transcript": transcript_text, "language": language},
            "context": {
                "channel": "voice_duplex",
                "session_id": str(self.session_id),
                "transport": self.transport,
                "grant_status": self.grant_status,
            },
        }
        with (
            spend_context.scope(application="voice", tenant_id=str(self.tenant_id)),
            insights_entrypoint("voice"),
        ):
            result = await run_agent(
                agent_id=str(cfg.get("agent_id") or "voice-agent"),
                agent_type=str(cfg.get("agent_type") or "voice"),
                domain=str(cfg.get("domain") or "general"),
                tenant_id=str(self.tenant_id),
                system_prompt=str(cfg.get("system_prompt") or "You are a concise, helpful enterprise voice agent."),
                authorized_tools=authorized_tools,
                task_input=task_input,
                grant_token=self.grant_token,
                thread_id=str(self.thread_id) if self.thread_id else f"voice:{self.session_id}",
                llm_provider=cfg.get("llm_provider") or (cfg.get("llm_config") or {}).get("provider"),
                **({"llm_model": cfg.get("llm_model", ""), **profile} if profile else {}),
            )
        return result if isinstance(result, dict) else {"status": "completed", "output": str(result)}

    async def _deliver_agent_response(
        self,
        *,
        user_text: str,
        redactions: list[dict[str, Any]],
        agent_text: str,
        turn_started: float,
        effective_language: str | None = None,
        pre_synthesized_chunks: list[tuple[bytes, str]] | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        hitl_item_id: str | None = None,
    ) -> dict[str, Any]:
        lang = effective_language or ("en-IN" if self.language == "auto_detect" else self.language)
        speakable = strip_markdown_for_speech(agent_text) or agent_text.strip()
        now_iso = datetime.now(UTC).isoformat()

        self.turns.append(
            {
                "role": "user",
                "text": user_text,
                "language": lang,
                "redacted": redactions,
                "at": now_iso,
            }
        )
        agent_turn_entry: dict[str, Any] = {
            "role": "agent",
            "text": speakable,
            "text_spoken": "",
            "barge_in_truncated": False,
            "tool_calls": tool_calls or [],
            "hitl_item_id": hitl_item_id,
            "at": now_iso,
        }
        self.turns.append(agent_turn_entry)
        self.turn_count += 1

        self._current_spoken_segments = []
        self._current_full_response = speakable
        await self._set_state("speaking")

        first_chunk_ms: int | None = None
        if pre_synthesized_chunks:
            first_chunk_ms = max(1, int(round((time.monotonic() - turn_started) * 1000.0)))
            if self.first_ttfa_ms is None:
                self.first_ttfa_ms = first_chunk_ms
            for idx, (audio_bytes, mime_type) in enumerate(pre_synthesized_chunks):
                await self.emit(
                    {
                        "type": "audio.delta",
                        "session_id": str(self.session_id),
                        "sentence_index": idx,
                        "text_segment": speakable if idx == 0 else "",
                        "mime_type": mime_type,
                        "audio_b64": base64.b64encode(audio_bytes).decode("ascii"),
                        "ttfa_ms": first_chunk_ms if idx == 0 else None,
                    }
                )
            self._current_spoken_segments.append(speakable)
        else:
            preferred_tts = self.tts_engine
            if preferred_tts == "auto" and is_indic_locale(lang):
                preferred_tts = "auto"
            async for chunk in stream_speech_chunks(
                self.tenant_id,
                speakable,
                language=lang,
                engine=preferred_tts,
            ):
                if first_chunk_ms is None:
                    first_chunk_ms = max(1, int(round((time.monotonic() - turn_started) * 1000.0)))
                    if self.first_ttfa_ms is None:
                        self.first_ttfa_ms = first_chunk_ms
                self._current_spoken_segments.append(chunk.text_segment)
                agent_turn_entry["text_spoken"] = " ".join(self._current_spoken_segments).strip()
                await self.emit(
                    {
                        "type": "audio.delta",
                        "session_id": str(self.session_id),
                        "sentence_index": chunk.sentence_index,
                        "text_segment": chunk.text_segment,
                        "mime_type": chunk.mime_type,
                        "engine": chunk.engine,
                        "audio_b64": base64.b64encode(chunk.audio_bytes).decode("ascii"),
                        "ttfa_ms": first_chunk_ms if chunk.sentence_index == 0 else None,
                    }
                )

        spoken_final = " ".join(self._current_spoken_segments).strip() or speakable
        agent_turn_entry["text_spoken"] = spoken_final
        agent_turn_entry["barge_in_finalized"] = True
        self._current_spoken_segments.clear()
        self._current_full_response = ""

        await self.emit(
            {
                "type": "turn.completed",
                "session_id": str(self.session_id),
                "turn_count": self.turn_count,
                "text": spoken_final,
                "ttfa_ms": first_chunk_ms,
            }
        )
        await self._set_state("listening")
        await self._sync_chat_thread_turns(
            user_text=user_text,
            agent_text=spoken_final,
            tool_calls=tool_calls or [],
            hitl_item_id=hitl_item_id,
        )
        await self._persist_progress()
        return {
            "status": "completed",
            "text": spoken_final,
            "ttfa_ms": first_chunk_ms,
            "turn_count": self.turn_count,
        }

    async def _sync_chat_thread_turns(
        self,
        *,
        user_text: str,
        agent_text: str,
        tool_calls: list[dict[str, Any]],
        hitl_item_id: str | None,
    ) -> None:
        """Mirror voice turns into ``chat_messages`` when a ``thread_id`` is attached."""
        if self.thread_id is None or not getattr(settings, "multimedia_chat_enabled", False):
            return
        try:
            from core.chat.service import ChatService

            svc = ChatService()
            await svc.append_message(
                tenant_id=self.tenant_id,
                thread_id=self.thread_id,
                owner_user_id=self.user_id,
                role="user",
                text=user_text,
                voice_session_id=str(self.session_id),
            )
            parsed_hitl_uuid: uuid.UUID | None = None
            if hitl_item_id:
                try:
                    parsed_hitl_uuid = uuid.UUID(hitl_item_id)
                except ValueError:
                    parsed_hitl_uuid = None
            await svc.append_message(
                tenant_id=self.tenant_id,
                thread_id=self.thread_id,
                owner_user_id=self.user_id,
                role="agent",
                text=agent_text,
                agent_name=str(self.agent_config.get("name") or self.agent_config.get("agent_type") or "Voice Agent"),
                domain=str(self.agent_config.get("domain") or "general"),
                tool_calls=tool_calls,
                hitl_item_id=parsed_hitl_uuid,
                voice_session_id=str(self.session_id),
            )
        # enterprise-gate: broad-except-ok reason=optional-chat-thread-mirror-logs-and-does-not-drop-live-voice-call
        except Exception as exc:
            logger.warning("voice_session_thread_sync_failed", error_type=type(exc).__name__)

    async def _persist_progress(
        self,
        *,
        status_override: str | None = None,
        close_session: bool = False,
        media_asset_id: uuid.UUID | None = None,
    ) -> None:
        """Encrypt and persist transcript turns + telemetry to ``voice_sessions`` under tenant RLS."""
        try:
            ciphertext = await encrypt_for_tenant(
                json.dumps(self.turns[-200:], separators=(",", ":")),
                self.tenant_id,
            )
            async with get_tenant_session(self.tenant_id) as db:
                res = await db.execute(
                    select(VoiceSessionRecord).where(
                        VoiceSessionRecord.id == self.session_id,
                        VoiceSessionRecord.tenant_id == self.tenant_id,
                    )
                )
                row = res.scalar_one_or_none()
                if row is None:
                    return
                row.transcript_ciphertext = ciphertext
                row.turn_count = self.turn_count
                row.barge_in_count = self.barge_in_count
                row.grant_status = self.grant_status
                if self.first_ttfa_ms is not None and row.ttfa_ms is None:
                    row.ttfa_ms = self.first_ttfa_ms
                if media_asset_id is not None:
                    row.media_asset_id = media_asset_id
                if status_override:
                    row.status = status_override
                elif close_session:
                    row.status = "closed"
                elif row.status == "open" and self.turn_count > 0:
                    row.status = "active"
                if close_session:
                    row.ended_at = datetime.now(UTC)
                    row.duration_seconds = round(max(0.0, time.monotonic() - self._started_monotonic), 2)
        # enterprise-gate: broad-except-ok reason=voice-telemetry-checkpoint-failure-logged-without-dropping-audio
        except Exception as exc:
            logger.warning("voice_session_persist_failed", error_type=type(exc).__name__)

    async def close(self, *, save_recording_to_vault: bool = False) -> dict[str, Any]:
        """Cancel any in-flight turn, optionally archive recording in MediaVault, and close session."""
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
            try:
                await self._active_turn_task
            except asyncio.CancelledError:
                pass
            self._active_turn_task = None

        stored_asset_id: uuid.UUID | None = None
        if save_recording_to_vault and self._recorded_pcm16 and getattr(settings, "media_vault_enabled", False):
            try:
                from core.media.vault import MediaVault

                wav_recording = wrap_pcm16_as_wav(bytes(self._recorded_pcm16), sample_rate=16000)
                redacted_text = "\n".join(
                    f"{t.get('role')}: {t.get('text_spoken') or t.get('text') or ''}" for t in self.turns
                )
                stored = await MediaVault().store_bytes(
                    tenant_id=self.tenant_id,
                    data=wav_recording,
                    filename=f"voice-session-{self.session_id}.wav",
                    declared_mime="audio/wav",
                    source="voice_session",
                    company_id=self.company_id,
                    uploaded_by_user_id=self.user_id,
                    thread_id=str(self.thread_id) if self.thread_id else None,
                    extracted_text=redacted_text or None,
                    normalize_audio=False,
                )
                stored_asset_id = stored.id
            # enterprise-gate: broad-except-ok reason=optional-vault-recording-archive-does-not-block-session-close
            except Exception as exc:
                logger.warning("voice_session_recording_archive_failed", error_type=type(exc).__name__)

        await self._set_state("closed")
        await self._persist_progress(
            status_override="closed",
            close_session=True,
            media_asset_id=stored_asset_id,
        )
        return {
            "session_id": str(self.session_id),
            "status": "closed",
            "turn_count": self.turn_count,
            "barge_in_count": self.barge_in_count,
            "ttfa_ms": self.first_ttfa_ms,
            "media_asset_id": str(stored_asset_id) if stored_asset_id else None,
        }


def decrypt_session_turns(tenant_id: uuid.UUID, ciphertext: str) -> list[dict[str, Any]]:
    """Decrypt ``VoiceSessionRecord.transcript_ciphertext`` under the tenant KEK."""
    if not ciphertext or not ciphertext.strip():
        return []
    try:
        # tenant_id is verified by caller RLS query; decrypt_for_tenant validates envelope/keyring stamp.
        _ = tenant_id
        plaintext = decrypt_for_tenant(ciphertext)
        parsed = json.loads(plaintext)
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
