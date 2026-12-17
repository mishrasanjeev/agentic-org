# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Outbound A2A v1 Interop Client with SSRF DNS Pinning & SSE Streaming (``core/a2a/outbound_client.py``).

Enables governed AgenticOrg agents and workflows to discover external A2A v1
peer Agent Cards (``/.well-known/agent-card.json``), exchange multi-turn
``task_id`` messages carrying ``TextPart``, ``FilePart``, and ``DataPart``
payloads, and consume ``message:stream`` SSE streams safely under SSRF guards.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from core.security.egress import build_pinned_async_transport, validate_public_url_async

A2A_PROTOCOL_VERSION = "1.0"


class OutboundA2AError(RuntimeError):
    """Raised when an outbound A2A v1 discovery or message call fails validation or HTTP transport."""


def build_text_part(text: str) -> dict[str, Any]:
    return {"text": str(text)}


def build_file_part(
    *, uri: str | None = None, data_b64: str | None = None, mime_type: str = "application/octet-stream", name: str = ""
) -> dict[str, Any]:
    file_obj: dict[str, Any] = {"mimeType": mime_type}
    if name:
        file_obj["name"] = name
    if uri:
        file_obj["uri"] = uri
    if data_b64:
        file_obj["bytes"] = data_b64
    return {"file": file_obj}


def build_data_part(data: dict[str, Any]) -> dict[str, Any]:
    return {"data": dict(data)}


class OutboundA2AClient:
    """Async A2A v1 client enforcing HTTPS + DNS-pinned SSRF protection on every call."""

    def __init__(
        self,
        base_url: str,
        *,
        bearer_token: str = "",
        timeout_s: float = 30.0,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._bearer_token = bearer_token.strip()
        self._timeout_s = max(1.0, min(120.0, float(timeout_s)))

    def _headers(self, *, accept: str = "application/json") -> dict[str, str]:
        hdrs = {
            "A2A-Version": A2A_PROTOCOL_VERSION,
            "Accept": accept,
            "Content-Type": "application/json",
            "User-Agent": "AgenticOrgA2AClient/1.0",
        }
        if self._bearer_token:
            hdrs["Authorization"] = f"Bearer {self._bearer_token}"
        return hdrs

    async def discover_agent_card(self) -> dict[str, Any]:
        card_url = f"{self._base_url}/.well-known/agent-card.json"
        validated = await validate_public_url_async(card_url, allowed_schemes=("https",), require_dns=True)
        async with httpx.AsyncClient(
            timeout=self._timeout_s,
            follow_redirects=False,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.get(validated.url, headers=self._headers())
        if resp.status_code >= 400:
            raise OutboundA2AError(f"Agent card discovery failed with HTTP {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict) or not data.get("name"):
            raise OutboundA2AError("Peer returned malformed A2A Agent Card")
        return data

    async def send_message(
        self,
        parts: list[dict[str, Any]],
        *,
        task_id: str | None = None,
        context_id: str | None = None,
        endpoint_path: str = "/api/v1/a2a/message:send",
    ) -> dict[str, Any]:
        target_url = f"{self._base_url}/{endpoint_path.lstrip('/')}"
        validated = await validate_public_url_async(target_url, allowed_schemes=("https",), require_dns=True)
        message_obj: dict[str, Any] = {
            "messageId": f"msg_{uuid.uuid4().hex[:20]}",
            "role": "ROLE_USER",
            "parts": parts,
        }
        if task_id:
            message_obj["taskId"] = task_id
        if context_id:
            message_obj["contextId"] = context_id

        async with httpx.AsyncClient(
            timeout=self._timeout_s,
            follow_redirects=False,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                validated.url,
                headers=self._headers(),
                json={"message": message_obj},
            )
        if resp.status_code >= 400:
            raise OutboundA2AError(f"A2A message:send failed with HTTP {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict):
            raise OutboundA2AError("Malformed A2A message:send response")
        return data

    async def stream_message(
        self,
        parts: list[dict[str, Any]],
        *,
        task_id: str | None = None,
        endpoint_path: str = "/api/v1/a2a/message:stream",
    ) -> AsyncIterator[dict[str, Any]]:
        target_url = f"{self._base_url}/{endpoint_path.lstrip('/')}"
        validated = await validate_public_url_async(target_url, allowed_schemes=("https",), require_dns=True)
        message_obj: dict[str, Any] = {
            "messageId": f"msg_{uuid.uuid4().hex[:20]}",
            "role": "ROLE_USER",
            "parts": parts,
        }
        if task_id:
            message_obj["taskId"] = task_id

        async with (
            httpx.AsyncClient(
                timeout=self._timeout_s,
                follow_redirects=False,
                transport=build_pinned_async_transport(require_dns=True),
            ) as client,
            client.stream(
                "POST",
                validated.url,
                headers=self._headers(accept="text/event-stream"),
                json={"message": message_obj},
            ) as resp,
        ):
            if resp.status_code >= 400:
                raise OutboundA2AError(f"A2A message:stream failed with HTTP {resp.status_code}")
            async for line in resp.aiter_lines():
                stripped = line.strip()
                if stripped.startswith("data:"):
                    raw_json = stripped[5:].strip()
                    if raw_json and raw_json != "[DONE]":
                        parsed = json.loads(raw_json)
                        if isinstance(parsed, dict):
                            yield parsed
