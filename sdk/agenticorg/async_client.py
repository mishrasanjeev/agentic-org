# SPDX-License-Identifier: Apache-2.0
"""Asynchronous AgenticOrg Python SDK client with SSE streaming, MediaVault, Voice, Memory, Evals, and Spend."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .client import AgentRunResult, _encode_segment, _to_agent_run_result


class _AsyncAgentsResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(self, domain: str | None = None) -> list[dict[str, Any]]:
        params = {"domain": domain} if domain else {}
        resp = await self._http.get("/api/v1/agents", params=params)
        resp.raise_for_status()
        data = resp.json()
        return data.get("items", data) if isinstance(data, dict) else data

    async def run(
        self,
        agent_id: str,
        *,
        action: str = "process",
        inputs: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        company_id: str | None = None,
    ) -> AgentRunResult:
        payload: dict[str, Any] = {
            "action": action,
            "inputs": inputs or {},
            "context": context or {},
        }
        if company_id:
            payload["company_id"] = company_id
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = await self._http.post(f"/api/v1/agents/{safe_id}/run", json=payload)
        resp.raise_for_status()
        return _to_agent_run_result(resp.json())

    async def stream(
        self,
        agent_id: str,
        *,
        action: str = "process",
        inputs: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        company_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream SSE events (``token.delta``, ``tool.start``, ``citation.added``, ``run.completed``)."""
        payload: dict[str, Any] = {
            "action": action,
            "inputs": inputs or {},
            "context": context or {},
        }
        if company_id:
            payload["company_id"] = company_id
        safe_id = _encode_segment(agent_id, "agent_id")
        async with self._http.stream(
            "POST",
            f"/api/v1/agents/{safe_id}/run:stream",
            json=payload,
            headers={"Accept": "text/event-stream"},
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                stripped = line.strip()
                if stripped.startswith("data:"):
                    raw = stripped[5:].strip()
                    if raw and raw != "[DONE]":
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            yield parsed


class _AsyncMediaResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def upload(
        self, *, filename: str, content: bytes, mime_type: str = "application/octet-stream"
    ) -> dict[str, Any]:
        resp = await self._http.post(
            "/api/v1/media/upload",
            files={"file": (filename, content, mime_type)},
        )
        resp.raise_for_status()
        return resp.json()

    async def get(self, asset_id: str) -> dict[str, Any]:
        resp = await self._http.get(f"/api/v1/media/{_encode_segment(asset_id, 'asset_id')}")
        resp.raise_for_status()
        return resp.json()


class _AsyncVoiceResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def create_session(
        self,
        *,
        agent_id: str,
        engine_mode: str = "cascaded_governed",
        locale: str = "en-IN",
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "agent_id": agent_id,
            "engine_mode": engine_mode,
            "locale": locale,
        }
        if thread_id:
            payload["thread_id"] = thread_id
        resp = await self._http.post("/api/v1/voice/sessions", json=payload)
        resp.raise_for_status()
        return resp.json()


class _AsyncMemoryResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def recall(self, subject: str, *, query: str | None = None, limit: int = 10) -> dict[str, Any]:
        params: dict[str, Any] = {"subject": subject, "limit": limit}
        if query:
            params["q"] = query
        resp = await self._http.get("/api/v1/memory", params=params)
        resp.raise_for_status()
        return resp.json()

    async def remember(self, *, subject: str, content: str, kind: str = "fact", importance: int = 3) -> dict[str, Any]:
        resp = await self._http.post(
            "/api/v1/memory",
            json={"subject": subject, "content": content, "kind": kind, "importance": importance},
        )
        resp.raise_for_status()
        return resp.json()

    async def erase(self, subject: str) -> dict[str, Any]:
        resp = await self._http.delete("/api/v1/memory", params={"subject": subject})
        resp.raise_for_status()
        return resp.json()


class _AsyncEvalsResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list_datasets(self) -> dict[str, Any]:
        resp = await self._http.get("/api/v1/evals/datasets")
        resp.raise_for_status()
        return resp.json()


class _AsyncGuardrailsResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def check(self, text: str, *, direction: str = "input") -> dict[str, Any]:
        resp = await self._http.post("/api/v1/guardrails/check", json={"text": text, "direction": direction})
        resp.raise_for_status()
        return resp.json()


class _AsyncApprovalsResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list_pending(self) -> dict[str, Any]:
        resp = await self._http.get("/api/v1/hitl/queue")
        resp.raise_for_status()
        return resp.json()


class _AsyncToolRegistryResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(self) -> dict[str, Any]:
        resp = await self._http.get("/api/v1/tools/registry")
        resp.raise_for_status()
        return resp.json()

    async def upsert_http_tool(self, name: str, config: dict[str, Any]) -> dict[str, Any]:
        resp = await self._http.put(f"/api/v1/tools/registry-http/{_encode_segment(name, 'name')}", json=config)
        resp.raise_for_status()
        return resp.json()


class _AsyncSpendResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def status(self) -> dict[str, Any]:
        resp = await self._http.get("/api/v1/spend/status")
        resp.raise_for_status()
        return resp.json()

    async def coverage(self) -> dict[str, Any]:
        resp = await self._http.get("/api/v1/spend/coverage")
        resp.raise_for_status()
        return resp.json()


class AsyncAgenticOrg:
    """Async AgenticOrg Python SDK client."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        grantex_token: str | None = None,
        timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key or os.getenv("AGENTICORG_API_KEY", "")
        self._base_url = (base_url or os.getenv("AGENTICORG_BASE_URL", "https://app.agenticorg.ai")).rstrip("/")
        self._grantex_token = grantex_token or os.getenv("AGENTICORG_GRANTEX_TOKEN", "")
        if not self._api_key and not self._grantex_token:
            raise ValueError(
                "Provide api_key or grantex_token, or set AGENTICORG_API_KEY / AGENTICORG_GRANTEX_TOKEN env var."
            )
        token = self._grantex_token or self._api_key
        self._http = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout,
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
        )
        self.agents = _AsyncAgentsResource(self._http)
        self.media = _AsyncMediaResource(self._http)
        self.voice = _AsyncVoiceResource(self._http)
        self.memory = _AsyncMemoryResource(self._http)
        self.evals = _AsyncEvalsResource(self._http)
        self.guardrails = _AsyncGuardrailsResource(self._http)
        self.approvals = _AsyncApprovalsResource(self._http)
        self.tool_registry = _AsyncToolRegistryResource(self._http)
        self.spend = _AsyncSpendResource(self._http)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> AsyncAgenticOrg:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()
