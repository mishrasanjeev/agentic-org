# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Native provider wire contracts. Credentials and callback bodies never enter logs."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

MAX_BODY_BYTES = 256 * 1024
MAX_TEXT = 8_000


class _BotUrlFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Telegram requires its token in the URL; httpx logs request URLs at INFO.
        record.msg = re.sub(r"(https://api\.telegram\.org/bot)[^/\s]+", r"\1[redacted]", record.getMessage())
        record.args = ()
        return True


logging.getLogger("httpx").addFilter(_BotUrlFilter())


class ChannelError(ValueError):
    """Safe error code, never a provider response or credential."""


@dataclass(frozen=True)
class Message:
    event_id: str
    sender: str
    text: str
    media_ref: dict[str, str] | None = None


CATALOG: dict[str, dict[str, Any]] = {
    "messenger": {
        "label": "Meta Messenger",
        "fields": ["app_secret", "access_token", "verify_token", "receiver_id", "api_version"],
        "guide": "https://developers.facebook.com/docs/messenger-platform/getting-started/",
        "reply": True,
        "identity_link": True,
    },
    "whatsapp": {
        "label": "WhatsApp Cloud API",
        "fields": ["app_secret", "access_token", "verify_token", "receiver_id", "api_version"],
        "guide": "https://developers.facebook.com/docs/whatsapp/cloud-api/get-started",
        "reply": True,
        "identity_link": True,
    },
    "telegram": {
        "label": "Telegram",
        "fields": ["access_token", "webhook_secret"],
        "guide": "https://core.telegram.org/bots/tutorial",
        "reply": True,
        "identity_link": True,
    },
    "viber": {
        "label": "Viber",
        "fields": ["access_token"],
        "guide": "https://developers.viber.com/docs/api/rest-bot-api/",
        "reply": True,
        "identity_link": True,
    },
    "mailgun": {
        "label": "Inbound email (Mailgun)",
        "fields": ["signing_key", "receiver_id"],
        "guide": "https://documentation.mailgun.com/docs/mailgun/user-manual/receive-forward-store/",
        "reply": False,
        "identity_link": False,
    },
    "signed_webhook": {
        "label": "Other channel / signed gateway",
        "fields": ["webhook_secret"],
        "guide": "/docs/channel-workflows",
        "reply": False,
        "identity_link": True,
    },
}


def validate_credentials(provider: str, credentials: dict[str, str]) -> dict[str, str]:
    descriptor = CATALOG.get(provider)
    if not descriptor:
        raise ChannelError("unsupported_provider")
    fields = descriptor["fields"]
    if set(credentials) != set(fields):
        raise ChannelError("credential_fields_mismatch")
    cleaned = {name: value.strip() for name, value in credentials.items()}
    if any(not value or len(value) > 4096 for value in cleaned.values()):
        raise ChannelError("credentials_incomplete")
    if provider in {"messenger", "whatsapp"}:
        if not cleaned["receiver_id"].isdigit() or not re.fullmatch(r"v\d{1,2}\.\d{1,2}", cleaned["api_version"]):
            raise ChannelError("invalid_meta_receiver_or_version")
    if provider == "telegram":
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", cleaned["access_token"]):
            raise ChannelError("invalid_bot_token_format")
        if not re.fullmatch(r"[A-Za-z0-9_-]{24,256}", cleaned["webhook_secret"]):
            raise ChannelError("webhook_secret_requires_24_to_256_url_safe_characters")
    if provider == "signed_webhook" and len(cleaned["webhook_secret"]) < 24:
        raise ChannelError("webhook_secret_requires_at_least_24_characters")
    return cleaned


def _verify_digest(secret: str, body: bytes, provided: str, prefix: str = "") -> None:
    expected = prefix + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not provided or not hmac.compare_digest(provided.encode(), expected.encode()):
        raise ChannelError("invalid_signature")


def _check_age(timestamp: str, now: float, maximum: int) -> None:
    try:
        age = now - float(timestamp)
    except ValueError as exc:
        raise ChannelError("invalid_timestamp") from exc
    if not math.isfinite(age):
        raise ChannelError("invalid_timestamp")
    if age < -60 or age > maximum:
        raise ChannelError("stale_signature")


def _message(event_id: Any, sender: Any, text: Any, media_ref: dict[str, str] | None = None) -> Message:
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        raise ChannelError("unsupported_message_or_text_limit")
    if not isinstance(sender, (str, int)) or not isinstance(event_id, (str, int)):
        raise ChannelError("missing_message_identity")
    if not str(sender) or not str(event_id) or len(str(sender)) > 255 or len(str(event_id)) > 255:
        raise ChannelError("invalid_message_identity")
    return Message(str(event_id), str(sender), text.strip(), media_ref)


def _channel_media_enabled() -> bool:
    from core.config import settings

    return bool(getattr(settings, "channel_media_enabled", False))


def _is_trusted_meta_cdn_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (
        host.endswith(".fbcdn.net")
        or host.endswith(".fbsbx.com")
        or host.endswith(".whatsapp.net")
    )


def decode_messages(
    provider: str,
    credentials: dict[str, str],
    headers: dict[str, str],
    body: bytes,
    *,
    now: float | None = None,
    email_form: dict[str, str] | None = None,
) -> list[Message]:
    """Authenticate first, normalize text (and opt-in voice notes when AGENTICORG_CHANNEL_MEDIA_ENABLED is on)."""
    if len(body) > MAX_BODY_BYTES:
        raise ChannelError("body_too_large")
    now = time.time() if now is None else now
    if provider == "mailgun":
        # Mailgun routes sign timestamp+token, NOT the email body. Email From is
        # not a verified user identity, so these messages always require review.
        try:
            form = (
                email_form
                if email_form is not None
                else {k: values[0] for k, values in parse_qs(body.decode(), keep_blank_values=True).items()}
            )
        except UnicodeDecodeError as exc:
            raise ChannelError("invalid_payload") from exc
        timestamp, token = form.get("timestamp", ""), form.get("token", "")
        _verify_digest(credentials["signing_key"], (timestamp + token).encode(), form.get("signature", ""))
        _check_age(timestamp, now, 900)
        if form.get("recipient", "").lower() != credentials["receiver_id"].lower():
            raise ChannelError("receiver_mismatch")
        return [_message(token, form.get("sender"), form.get("stripped-text") or form.get("body-plain"))]
    if provider in {"messenger", "whatsapp"}:
        _verify_digest(credentials["app_secret"], body, headers.get("x-hub-signature-256", ""), "sha256=")
    elif provider == "viber":
        _verify_digest(credentials["access_token"], body, headers.get("x-viber-content-signature", ""))
    elif provider == "telegram":
        if not hmac.compare_digest(
            headers.get("x-telegram-bot-api-secret-token", "").encode(), credentials["webhook_secret"].encode()
        ):
            raise ChannelError("invalid_signature")
    elif provider == "signed_webhook":
        timestamp = headers.get("x-agenticorg-timestamp", "")
        _verify_digest(
            credentials["webhook_secret"], timestamp.encode() + b"." + body, headers.get("x-agenticorg-signature", "")
        )
        _check_age(timestamp, now, 300)
    else:
        raise ChannelError("unsupported_provider")
    media_ok = _channel_media_enabled()
    try:
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ChannelError("invalid_payload")
        if provider == "signed_webhook":
            return [_message(data.get("event_id"), data.get("sender_id"), data.get("text"))]
        if provider == "telegram":
            item = data.get("message") or {}
            if not item or item.get("chat", {}).get("type") != "private":
                return []
            if item.get("text"):
                # A group chat id does not identify a human and must never inherit one.
                if str(item.get("from", {}).get("id")) != str(item.get("chat", {}).get("id")):
                    raise ChannelError("sender_mismatch")
                return [_message(data.get("update_id"), item["from"]["id"], item["text"])]
            voice_obj = (item.get("voice") or item.get("audio")) if media_ok else None
            if isinstance(voice_obj, dict) and isinstance(voice_obj.get("file_id"), str):
                if str(item.get("from", {}).get("id")) != str(item.get("chat", {}).get("id")):
                    raise ChannelError("sender_mismatch")
                file_id = voice_obj["file_id"].strip()
                if file_id and len(file_id) <= 255:
                    caption = str(item.get("caption") or "").strip() or "[Voice note]"
                    return [
                        _message(
                            data.get("update_id"),
                            item["from"]["id"],
                            caption,
                            {
                                "provider": "telegram",
                                "file_id": file_id,
                                "mime_type": str(voice_obj.get("mime_type") or "audio/ogg")[:64],
                            },
                        )
                    ]
            return []
        if provider == "viber":
            if data.get("event") != "message" or data.get("message", {}).get("type") != "text":
                return []
            return [_message(data.get("message_token"), data.get("sender", {}).get("id"), data["message"]["text"])]
        messages = []
        for entry in data.get("entry", []):
            if provider == "messenger":
                if str(entry.get("id")) != credentials["receiver_id"]:
                    raise ChannelError("receiver_mismatch")
                for item in entry.get("messaging", []):
                    msg = item.get("message", {})
                    if msg.get("is_echo"):
                        continue
                    if msg.get("text"):
                        if str(item.get("recipient", {}).get("id")) != credentials["receiver_id"]:
                            raise ChannelError("receiver_mismatch")
                        messages.append(_message(msg.get("mid"), item.get("sender", {}).get("id"), msg["text"]))
                    elif media_ok and isinstance(msg.get("attachments"), list):
                        for att in msg["attachments"]:
                            att_url = str((att.get("payload") or {}).get("url") or "").strip()
                            if att.get("type") == "audio" and _is_trusted_meta_cdn_url(att_url):
                                if str(item.get("recipient", {}).get("id")) != credentials["receiver_id"]:
                                    raise ChannelError("receiver_mismatch")
                                messages.append(
                                    _message(
                                        msg.get("mid"),
                                        item.get("sender", {}).get("id"),
                                        "[Voice note]",
                                        {
                                            "provider": "messenger",
                                            "url": att_url,
                                            "mime_type": "audio/mp4",
                                        },
                                    )
                                )
                                break
            else:
                for change in entry.get("changes", []):
                    value = change.get("value", {})
                    if str(value.get("metadata", {}).get("phone_number_id")) != credentials["receiver_id"]:
                        raise ChannelError("receiver_mismatch")
                    for item in value.get("messages", []):
                        if item.get("type") == "text":
                            messages.append(
                                _message(item.get("id"), item.get("from"), item.get("text", {}).get("body"))
                            )
                        elif media_ok and item.get("type") in {"audio", "voice"}:
                            audio_obj = item.get("audio") or item.get("voice") or {}
                            media_id = str(audio_obj.get("id") or "").strip()
                            if media_id and len(media_id) <= 255:
                                messages.append(
                                    _message(
                                        item.get("id"),
                                        item.get("from"),
                                        "[Voice note]",
                                        {
                                            "provider": "whatsapp",
                                            "file_id": media_id,
                                            "mime_type": str(audio_obj.get("mime_type") or "audio/ogg")[:64],
                                        },
                                    )
                                )
        if len(messages) > 50:
            raise ChannelError("batch_too_large")
        return messages
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ChannelError("invalid_payload") from exc


MAX_CHANNEL_AUDIO_BYTES = 16 * 1024 * 1024


async def download_channel_audio(
    provider: str,
    credentials: dict[str, str],
    media_ref: dict[str, str],
) -> tuple[bytes, str]:
    """Download an authenticated inbound voice note strictly from the provider's official media host."""
    from core.security.egress import build_pinned_async_transport

    declared_mime = str(media_ref.get("mime_type") or "audio/ogg").split(";", 1)[0].strip() or "audio/ogg"
    transport = build_pinned_async_transport(require_dns=True)
    try:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=False, transport=transport) as client:
            if provider == "telegram":
                file_id = str(media_ref.get("file_id") or "").strip()
                if not file_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", file_id):
                    raise ChannelError("invalid_media_reference")
                meta_resp = await client.post(
                    f"https://api.telegram.org/bot{credentials['access_token']}/getFile",
                    json={"file_id": file_id},
                )
                meta_json = meta_resp.json() if meta_resp.status_code == 200 else {}
                file_path = str((meta_json.get("result") or {}).get("file_path") or "").strip().lstrip("/")
                if not file_path or ".." in file_path:
                    raise ChannelError("provider_media_unavailable")
                dl_resp = await client.get(
                    f"https://api.telegram.org/file/bot{credentials['access_token']}/{file_path}"
                )
            elif provider == "whatsapp":
                file_id = str(media_ref.get("file_id") or "").strip()
                if not file_id or not re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", file_id):
                    raise ChannelError("invalid_media_reference")
                auth_headers = {"Authorization": f"Bearer {credentials['access_token']}"}
                meta_resp = await client.get(
                    f"https://graph.facebook.com/{credentials['api_version']}/{file_id}",
                    headers=auth_headers,
                )
                meta_json = meta_resp.json() if meta_resp.status_code == 200 else {}
                dl_url = str(meta_json.get("url") or "").strip()
                if not _is_trusted_meta_cdn_url(dl_url):
                    raise ChannelError("provider_media_unavailable")
                dl_resp = await client.get(dl_url, headers=auth_headers)
            elif provider == "messenger":
                dl_url = str(media_ref.get("url") or "").strip()
                if not _is_trusted_meta_cdn_url(dl_url):
                    raise ChannelError("invalid_media_reference")
                dl_resp = await client.get(dl_url)
            else:
                raise ChannelError("unsupported_media_provider")

            if dl_resp.status_code != 200 or not dl_resp.content:
                raise ChannelError("provider_media_unavailable")
            if len(dl_resp.content) > MAX_CHANNEL_AUDIO_BYTES:
                raise ChannelError("media_too_large")
            resp_ct = (dl_resp.headers.get("content-type") or "").split(";", 1)[0].strip()
            effective_mime = resp_ct if resp_ct.startswith("audio/") else declared_mime
            return bytes(dl_resp.content), effective_mime
    except (httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, ChannelError):
            raise
        raise ChannelError("provider_media_unavailable") from exc


async def send_audio_reply(
    provider: str,
    credentials: dict[str, str],
    sender: str,
    audio_bytes: bytes,
    mime_type: str = "audio/mpeg",
) -> None:
    """Send a synthesized audio reply back to the authenticated Telegram or WhatsApp sender."""
    ext = "wav" if "wav" in mime_type else ("ogg" if "ogg" in mime_type else "mp3")
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
            if provider == "telegram":
                url = f"https://api.telegram.org/bot{credentials['access_token']}/sendAudio"
                resp = await client.post(
                    url,
                    data={"chat_id": sender, "title": "Agent Voice Reply"},
                    files={"audio": (f"reply.{ext}", audio_bytes, mime_type)},
                )
                body = resp.json() if 200 <= resp.status_code < 300 else {}
                if not isinstance(body, dict) or body.get("ok") is not True:
                    raise ChannelError("provider_audio_reply_rejected")
            elif provider == "whatsapp":
                base = f"https://graph.facebook.com/{credentials['api_version']}/{credentials['receiver_id']}"
                headers = {"Authorization": f"Bearer {credentials['access_token']}"}
                up_resp = await client.post(
                    f"{base}/media",
                    headers=headers,
                    data={"messaging_product": "whatsapp", "type": mime_type},
                    files={"file": (f"reply.{ext}", audio_bytes, mime_type)},
                )
                up_json = up_resp.json() if 200 <= up_resp.status_code < 300 else {}
                media_id = up_json.get("id") if isinstance(up_json, dict) else None
                if not isinstance(media_id, str) or not media_id:
                    raise ChannelError("provider_audio_reply_rejected")
                msg_resp = await client.post(
                    f"{base}/messages",
                    headers=headers,
                    json={
                        "messaging_product": "whatsapp",
                        "to": sender,
                        "type": "audio",
                        "audio": {"id": media_id},
                    },
                )
                if not 200 <= msg_resp.status_code < 300:
                    raise ChannelError("provider_audio_reply_rejected")
            else:
                raise ChannelError("native_audio_reply_not_supported")
    except (httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, ChannelError):
            raise
        raise ChannelError("provider_audio_reply_unconfirmed") from exc


async def send_reply(provider: str, credentials: dict[str, str], sender: str, text: str) -> None:
    """One reply attempt to the authenticated sender, never arbitrary hosts or unsolicited contacts."""
    text = text[:2000]
    headers: dict[str, str] = {}
    if provider == "telegram":
        url = f"https://api.telegram.org/bot{credentials['access_token']}/sendMessage"
        payload: dict[str, Any] = {"chat_id": sender, "text": text}
    elif provider == "viber":
        url = "https://chatapi.viber.com/pa/send_message"
        headers = {"X-Viber-Auth-Token": credentials["access_token"]}
        payload = {"receiver": sender, "min_api_version": 1, "type": "text", "text": text, "sender": {"name": "Agent"}}
    elif provider in {"messenger", "whatsapp"}:
        base = f"https://graph.facebook.com/{credentials['api_version']}"
        headers = {"Authorization": f"Bearer {credentials['access_token']}"}
        if provider == "messenger":
            url = f"{base}/{credentials['receiver_id']}/messages"
            payload = {"recipient": {"id": sender}, "messaging_type": "RESPONSE", "message": {"text": text}}
        else:
            url = f"{base}/{credentials['receiver_id']}/messages"
            payload = {"messaging_product": "whatsapp", "to": sender, "type": "text", "text": {"body": text}}
    else:
        raise ChannelError("native_reply_not_supported")
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            response = await client.post(url, headers=headers, json=payload)
            if not 200 <= response.status_code < 300:
                raise ChannelError("provider_reply_rejected")
            result = response.json()
            if not isinstance(result, dict):
                raise ChannelError("provider_reply_unconfirmed")
            if (provider == "telegram" and result.get("ok") is not True) or (
                provider == "viber" and result.get("status") != 0
            ):
                raise ChannelError("provider_reply_rejected")
            if provider == "messenger" and not isinstance(result.get("message_id"), str):
                raise ChannelError("provider_reply_unconfirmed")
            if provider == "whatsapp":
                messages = result.get("messages")
                if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict):
                    raise ChannelError("provider_reply_unconfirmed")
                if not isinstance(messages[0].get("id"), str):
                    raise ChannelError("provider_reply_unconfirmed")
    except (httpx.HTTPError, ValueError) as exc:
        # A timeout may have delivered the message. Never retry a reply blindly.
        raise ChannelError("provider_reply_unconfirmed") from exc


async def connect_telegram(credentials: dict[str, str], callback_url: str) -> str:
    """Register this binding only; never replace another application's bot webhook."""
    try:
        parsed = urlsplit(callback_url)
        port = parsed.port
    except ValueError as exc:
        raise ChannelError("public_https_callback_required") from exc
    host = parsed.hostname or ""
    try:
        private_host = not ipaddress.ip_address(host).is_global
    except ValueError:
        private_host = host == "localhost" or host.endswith((".localhost", ".local"))
    if (
        parsed.scheme != "https"
        or not host
        or private_host
        or parsed.username
        or parsed.password
        or port not in {None, 443}
        or parsed.query
        or parsed.fragment
    ):
        raise ChannelError("public_https_callback_required")
    base = f"https://api.telegram.org/bot{credentials['access_token']}"
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:

            async def call(method: str, payload: dict[str, Any] | None = None) -> Any:
                response = await client.post(f"{base}/{method}", json=payload or {})
                data = response.json()
                if response.status_code != 200 or not isinstance(data, dict) or data.get("ok") is not True:
                    raise ChannelError("telegram_setup_rejected")
                return data.get("result")

            bot = await call("getMe")
            if not isinstance(bot, dict) or bot.get("is_bot") is not True:
                raise ChannelError("telegram_bot_identity_unconfirmed")
            username = bot.get("username")
            if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
                raise ChannelError("telegram_bot_identity_unconfirmed")
            existing = await call("getWebhookInfo")
            if not isinstance(existing, dict) or not isinstance(existing.get("url"), str):
                raise ChannelError("telegram_webhook_state_unconfirmed")
            if existing["url"] not in {"", callback_url}:
                raise ChannelError("telegram_bot_connected_elsewhere")
            # Telegram Bot API setWebhook: retain pending updates and authenticate callbacks with secret_token.
            accepted = await call(
                "setWebhook",
                {"url": callback_url, "secret_token": credentials["webhook_secret"], "allowed_updates": ["message"]},
            )
            if accepted is not True:
                raise ChannelError("telegram_webhook_state_unconfirmed")
            current = await call("getWebhookInfo")
            if not isinstance(current, dict) or current.get("url") != callback_url:
                raise ChannelError("telegram_webhook_state_unconfirmed")
            return username
    except (httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, ChannelError):
            raise
        # Do not expose Telegram's token-bearing URL or raw error response.
        raise ChannelError("telegram_setup_unconfirmed") from exc
