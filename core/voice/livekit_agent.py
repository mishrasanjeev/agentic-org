"""Channel-neutral voice bridge into the AgenticOrg agent runner.

This module provides a ``VoiceAgentWorker`` that:
1. Receives transcribed text from a provider webhook or optional worker.
2. Dispatches it to the AgenticOrg LangGraph agent runner.
3. Returns the agent's text response for TTS synthesis.

The supported Twilio webhook runtime does not require LiveKit. Optional
LiveKit imports remain guarded so this module is safe without that SDK.
"""

from __future__ import annotations

import uuid
from typing import Any

import structlog

from core.insights.context import entrypoint as insights_entrypoint
from core.spend import context as spend_context

logger = structlog.get_logger()

# ---------------------------------------------------------------------------
# Guarded LiveKit imports
# ---------------------------------------------------------------------------
try:
    from livekit.agents import (  # type: ignore[import-not-found]
        AutoSubscribe,
        JobContext,
        WorkerOptions,
        cli,
    )

    _LIVEKIT_AVAILABLE = True
except ImportError:
    _LIVEKIT_AVAILABLE = False
    AutoSubscribe = None  # type: ignore[assignment,misc]
    JobContext = None  # type: ignore[assignment,misc]
    WorkerOptions = None  # type: ignore[assignment,misc]
    cli = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# VoiceAgentWorker
# ---------------------------------------------------------------------------
class VoiceAgentWorker:
    """Bridge between voice sessions and AgenticOrg agent execution.

    Parameters
    ----------
    agent_config : dict
        Agent configuration containing at minimum ``agent_id``, ``agent_type``,
        ``domain``, ``tenant_id``, ``system_prompt``, ``authorized_tools``.
    grant_token : str
        Grantex JWT for scope enforcement on tool calls.
    """

    def __init__(
        self,
        agent_config: dict[str, Any],
        grant_token: str = "",
        thread_id: str | None = None,
    ) -> None:
        self.agent_config = agent_config
        self.grant_token = grant_token
        self._thread_id = thread_id

    async def handle_call(
        self,
        session: Any,
        user_text: str,
    ) -> str:
        """Process a single voice turn.

        Receives transcribed text from STT, runs the AgenticOrg agent,
        and returns text for TTS synthesis.

        Parameters
        ----------
        session : Any
            A provider call/session identifier or optional worker session.
        user_text : str
            Transcribed speech from the caller.

        Returns
        -------
        str
            Agent response text to be synthesized via TTS.
        """
        from core.langgraph.runner import run_agent

        cfg = self.agent_config
        from core.llm.gemini_config import thinking_profile

        profile = thinking_profile(cfg.get("llm_config"))

        if isinstance(session, str) and session.strip():
            resolved_session_id = session.strip()
        else:
            resolved_session_id = (
                str(getattr(session, "id", None) or getattr(session, "sid", None) or "").strip()
                or f"voice-{uuid.uuid4()}"
            )

        task_input = {
            "action": "voice_conversation",
            "inputs": {"transcript": user_text},
            "context": {"channel": "voice", "session_id": resolved_session_id},
        }

        with (
            spend_context.scope(application="voice", tenant_id=cfg.get("tenant_id") or None),
            insights_entrypoint("voice"),
        ):
            result = await run_agent(
                agent_id=cfg.get("agent_id", "voice-agent"),
                agent_type=cfg.get("agent_type", "voice"),
                domain=cfg.get("domain", "general"),
                tenant_id=cfg.get("tenant_id", ""),
                system_prompt=cfg.get("system_prompt", "You are a helpful voice assistant."),
                authorized_tools=cfg.get("authorized_tools", []),
                task_input=task_input,
                grant_token=self.grant_token,
                thread_id=self._thread_id,
                # Pinned provider from the agent row (bug sheet 2026-09-14 #31);
                # None keeps model-name inference for legacy configs.
                llm_provider=cfg.get("llm_provider") or (cfg.get("llm_config") or {}).get("provider"),
                **({"llm_model": cfg.get("llm_model", ""), **profile} if profile else {}),
            )

        # Persist thread for multi-turn conversations
        if "thread_id" in result:
            self._thread_id = result["thread_id"]

        status = result.get("status", "failed")
        if status == "completed":
            output = result.get("output", {})
            if isinstance(output, dict):
                return output.get("response", output.get("text", str(output)))
            return str(output)

        if status == "hitl_triggered":
            reason = str(result.get("hitl_reason") or "supervisor review")
            ref_id = str(result.get("hitl_item_id") or result.get("run_id") or "")
            ref_text = f" Reference {ref_id[:8]}." if ref_id else ""
            return f"I have queued that request for {reason}.{ref_text} A supervisor will review it shortly."

        error = result.get("error", "I encountered an error processing your request.")
        logger.warning(
            "voice_agent_error",
            status=status,
            error=error,
            agent_id=cfg.get("agent_id"),
        )
        return "I'm sorry, I wasn't able to process that. Could you try again?"

    @staticmethod
    def is_available() -> bool:
        """Return True if livekit-agents SDK is installed."""
        return _LIVEKIT_AVAILABLE


def livekit_webrtc_configured() -> bool:
    """Return True when LiveKit SFU URL and signing credentials are configured."""
    from core.config import settings

    return bool(
        str(getattr(settings, "livekit_url", "") or "").strip()
        and str(getattr(settings, "livekit_api_key", "") or "").strip()
        and str(getattr(settings, "livekit_api_secret", "") or "").strip()
    )


def mint_livekit_room_token(
    *,
    session_id: str,
    tenant_id: str,
    participant_identity: str,
    agent_id: str | None = None,
    thread_id: str | None = None,
    ttl_seconds: int = 900,
) -> dict[str, Any] | None:
    """Mint an RFC 7519 HS256 LiveKit room access token bound to tenant, user, and voice session."""
    import json
    import time

    import jwt

    from core.config import settings

    if not livekit_webrtc_configured():
        return None

    now = int(time.time())
    room_name = f"ao-voice-{tenant_id[:8]}-{session_id}"
    metadata = json.dumps(
        {
            "tenant_id": tenant_id,
            "session_id": session_id,
            "agent_id": agent_id,
            "thread_id": thread_id,
        },
        separators=(",", ":"),
    )
    claims: dict[str, Any] = {
        "iss": str(getattr(settings, "livekit_api_key", "") or "").strip(),
        "sub": participant_identity,
        "iat": now,
        "nbf": now,
        "exp": now + max(60, min(3600, ttl_seconds)),
        "jti": f"{session_id}:{now}",
        "metadata": metadata,
        "video": {
            "roomJoin": True,
            "room": room_name,
            "canPublish": True,
            "canSubscribe": True,
            "canPublishData": True,
        },
    }
    encoded_jwt = jwt.encode(
        claims,
        str(getattr(settings, "livekit_api_secret", "") or "").strip(),
        algorithm="HS256",
    )
    return {
        "url": str(getattr(settings, "livekit_url", "") or "").strip(),
        "room": room_name,
        "token": encoded_jwt,
        "expires_at": claims["exp"],
    }
