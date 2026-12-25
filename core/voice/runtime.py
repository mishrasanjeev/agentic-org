"""Provider-neutral helpers for the production voice call runtime."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

import httpx
from twilio.request_validator import RequestValidator

TERMINAL_CALL_STATUSES = frozenset({"completed", "busy", "failed", "no_answer", "cancelled"})


def build_twilio_signature(*, url: str, params: dict[str, str], auth_token: str) -> str:
    """Build the signature required by Twilio's webhook protocol."""
    return RequestValidator(auth_token).compute_signature(url, params)


def verify_twilio_signature(*, url: str, params: dict[str, str], signature: str, auth_token: str) -> bool:
    """Verify a Twilio webhook with the provider-maintained validator."""
    if not signature or not auth_token or not url.startswith("https://"):
        return False
    return RequestValidator(auth_token).validate(url, params, signature.strip())


def build_conversation_twiml(*, action_url: str, prompt: str, language: str = "en-IN") -> str:
    """Build escaped TwiML that speaks one turn and waits for speech."""
    response = ET.Element("Response")
    gather = ET.SubElement(
        response,
        "Gather",
        {
            "input": "speech",
            "action": action_url,
            "method": "POST",
            "speechTimeout": "auto",
            "timeout": "5",
            "language": language,
        },
    )
    say = ET.SubElement(gather, "Say", {"language": language})
    say.text = prompt[:4000]
    redirect = ET.SubElement(response, "Redirect", {"method": "POST"})
    redirect.text = action_url
    return ET.tostring(response, encoding="unicode", xml_declaration=True)


def build_hangup_twiml(message: str, language: str = "en-IN") -> str:
    """Build an escaped terminal TwiML response."""
    response = ET.Element("Response")
    say = ET.SubElement(response, "Say", {"language": language})
    say.text = message[:4000]
    ET.SubElement(response, "Hangup")
    return ET.tostring(response, encoding="unicode", xml_declaration=True)


def build_stream_twiml(
    *,
    stream_ws_url: str,
    welcome_prompt: str | None = None,
    language: str = "en-IN",
    custom_parameters: dict[str, str] | None = None,
) -> str:
    """Build escaped TwiML that opens a bidirectional Twilio Media Stream WebSocket."""
    response = ET.Element("Response")
    if welcome_prompt:
        say = ET.SubElement(response, "Say", {"language": language})
        say.text = welcome_prompt[:1000]
    connect = ET.SubElement(response, "Connect")
    stream = ET.SubElement(connect, "Stream", {"url": stream_ws_url})
    for key, val in (custom_parameters or {}).items():
        ET.SubElement(stream, "Parameter", {"name": str(key)[:64], "value": str(val)[:512]})
    return ET.tostring(response, encoding="unicode", xml_declaration=True)


def build_redirect_poll_twiml(
    *,
    poll_url: str,
    message: str | None = None,
    pause_seconds: int = 2,
    language: str = "en-IN",
) -> str:
    """Build escaped TwiML that keeps a caller on the line while polling a durable run."""
    response = ET.Element("Response")
    if message:
        say = ET.SubElement(response, "Say", {"language": language})
        say.text = message[:1000]
    ET.SubElement(response, "Pause", {"length": str(max(1, min(pause_seconds, 10)))})
    redirect = ET.SubElement(response, "Redirect", {"method": "POST"})
    redirect.text = poll_url
    return ET.tostring(response, encoding="unicode", xml_declaration=True)


async def create_twilio_call(
    *,
    account_sid: str,
    auth_token: str,
    to_number: str,
    from_number: str,
    voice_url: str,
    status_callback_url: str,
) -> dict[str, Any]:
    """Create a real outbound Twilio call and return its provider record."""
    endpoint = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Calls.json"
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            endpoint,
            auth=(account_sid, auth_token),
            data={
                "To": to_number,
                "From": from_number,
                "Url": voice_url,
                "Method": "POST",
                "StatusCallback": status_callback_url,
                "StatusCallbackMethod": "POST",
                "StatusCallbackEvent": "initiated ringing answered completed",
            },
        )
    if response.status_code >= 400:
        raise RuntimeError(f"Twilio call creation failed with HTTP {response.status_code}")
    payload = response.json()
    call_sid = str(payload.get("sid") or "")
    if not call_sid:
        raise RuntimeError("Twilio call creation response did not include a call SID")
    return payload
