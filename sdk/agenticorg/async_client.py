# SPDX-License-Identifier: Apache-2.0
"""Asynchronous AgenticOrg Python SDK client with full v0.6.0 resource parity."""

from __future__ import annotations

import asyncio
import mimetypes
import os
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx

from ._resources_v06 import (
    _AsyncAuditResource,
    _AsyncCompaniesResource,
    _AsyncIDPResource,
    _AsyncOperatorOverridesResource,
    _AsyncPromptTemplatesResource,
    _AsyncRunsResource,
    _AsyncWebhooksResource,
    _send_async,
)
from ._transport import (
    SSEParser,
    build_hybrid_headers,
    is_uuid,
    should_wait_for_202,
    unwrap_completed_run,
)
from .client import (
    _CASE_REF_RE,
    AgentRunResult,
    _default_date_window,
    _encode_segment,
    _json_or_empty,
    _to_agent_run_result,
)
from .errors import StreamEvent, araise_for_status_stream


class _AsyncAgentsResource:
    def __init__(self, http: httpx.AsyncClient, runs: _AsyncRunsResource | None = None) -> None:
        self._http = http
        self._runs = runs or _AsyncRunsResource(http)

    async def list(self, domain: str | None = None) -> list[dict[str, Any]]:
        params = {"domain": domain} if domain else {}
        resp = await _send_async(self._http, "GET", "/api/v1/agents", params=params)
        data = resp.json()
        return data.get("items", data) if isinstance(data, dict) else data

    async def get(self, agent_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",
            f"/api/v1/agents/{_encode_segment(agent_id, 'agent_id')}",
        )
        return resp.json()

    async def run(
        self,
        agent_id_or_type: str,
        *,
        action: str = "process",
        inputs: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        company_id: str | None = None,
        prefer_async: bool = False,
        wait: bool | None = None,
        wait_timeout: float = 300.0,
        poll_interval: float = 1.0,
        idempotency_key: str | None = None,
    ) -> AgentRunResult:
        payload: dict[str, Any] = {
            "action": action,
            "inputs": inputs or {},
            "context": context or {},
        }
        if company_id:
            payload["company_id"] = company_id
        headers = build_hybrid_headers(prefer_async=prefer_async, idempotency_key=idempotency_key)
        if is_uuid(agent_id_or_type):
            safe_id = _encode_segment(agent_id_or_type, "agent_id")
            resp = await _send_async(
                self._http,
                "POST",
                f"/api/v1/agents/{safe_id}/run",
                json=payload,
                headers=headers,
            )
        else:
            if not company_id:
                raise ValueError(
                    "company_id is required when running an agent by type "
                    "(POST /a2a/tasks); pass company_id=<company UUID>."
                )
            resp = await _send_async(
                self._http,
                "POST",
                "/api/v1/a2a/tasks",
                json={"agent_type": agent_id_or_type, **payload},
                headers=headers,
            )
        body = resp.json()
        if resp.status_code == 202 and should_wait_for_202(prefer_async=prefer_async, wait=wait):
            run_id = str(body.get("run_id") or "")
            if run_id:
                final_run = await self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return _to_agent_run_result(unwrap_completed_run(final_run))
        return _to_agent_run_result(body)

    async def create(self, **kwargs: Any) -> dict[str, Any]:
        resp = await _send_async(self._http, "POST", "/api/v1/agents", json=kwargs)
        return resp.json()

    async def update(self, agent_id: str, **fields: Any) -> dict[str, Any]:
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = await _send_async(self._http, "PATCH", f"/api/v1/agents/{safe_id}", json=fields)
        return resp.json()

    async def delete(self, agent_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = await _send_async(self._http, "DELETE", f"/api/v1/agents/{safe_id}")
        return _json_or_empty(resp)

    async def pause(self, agent_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = await _send_async(self._http, "POST", f"/api/v1/agents/{safe_id}/pause")
        return _json_or_empty(resp)

    async def resume(self, agent_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = await _send_async(self._http, "POST", f"/api/v1/agents/{safe_id}/resume")
        return _json_or_empty(resp)

    async def retire(self, agent_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = await _send_async(self._http, "POST", f"/api/v1/agents/{safe_id}/retire")
        return _json_or_empty(resp)

    async def promote(self, agent_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = await _send_async(self._http, "POST", f"/api/v1/agents/{safe_id}/promote")
        return _json_or_empty(resp)

    async def generate(
        self,
        description: str,
        *,
        deploy: bool = False,
        company_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"description": description, "deploy": deploy}
        if company_id:
            payload["company_id"] = company_id
        resp = await _send_async(self._http, "POST", "/api/v1/agents/generate", json=payload)
        return resp.json()

    async def stream(
        self,
        agent_id: str,
        *,
        action: str = "process",
        inputs: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        company_id: str | None = None,
        replay_run_id: str | None = None,
        after_seq: int | None = None,
        last_event_id: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream W3C SSE events preserving ``event``, ``id``, and ``data``."""
        payload: dict[str, Any] = {
            "action": action,
            "inputs": inputs or {},
            "context": context or {},
        }
        if company_id:
            payload["company_id"] = company_id
        params: dict[str, Any] = {}
        if replay_run_id:
            params["replay_run_id"] = replay_run_id
        if after_seq is not None:
            params["after_seq"] = after_seq
        headers = {"Accept": "text/event-stream"}
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        safe_id = _encode_segment(agent_id, "agent_id")
        parser = SSEParser()
        async with self._http.stream(
            "POST",
            f"/api/v1/agents/{safe_id}/run:stream",
            params=params or None,
            json=payload,
            headers=headers,
        ) as resp:
            await araise_for_status_stream(resp)
            async for line in resp.aiter_lines():
                ev = parser.feed_line(line)
                if ev is not None:
                    yield ev
            trailing = parser.flush()
            if trailing is not None:
                yield trailing

    async def delegate(self, agent_id: str, **kwargs: Any) -> dict[str, Any]:
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = await _send_async(self._http, "POST", f"/api/v1/agents/{safe_id}/delegate", json=kwargs)
        return resp.json()


class _AsyncConnectorsResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(self, category: str | None = None) -> list[dict[str, Any]]:
        params = {"category": category} if category else {}
        resp = await _send_async(self._http, "GET", "/api/v1/connectors", params=params)
        data = resp.json()
        return data.get("items", data) if isinstance(data, dict) else data

    async def get(self, connector_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",
            f"/api/v1/connectors/{_encode_segment(connector_id, 'connector_id')}",
        )
        return resp.json()

    async def health(self, connector_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",
            f"/api/v1/connectors/{_encode_segment(connector_id, 'connector_id')}/health",
        )
        return resp.json()

    async def test(self, connector_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",
            f"/api/v1/connectors/{_encode_segment(connector_id, 'connector_id')}/test",
        )
        return resp.json()


class _AsyncSOPResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def parse_text(
        self,
        text: str,
        domain_hint: str = "",
        llm_model: str = "",
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",
            "/api/v1/sop/parse-text",
            json={"text": text, "domain_hint": domain_hint, "llm_model": llm_model},
        )
        return resp.json()

    async def upload(self, file_path: str, domain_hint: str = "") -> dict[str, Any]:
        path = Path(file_path)
        raw_bytes = await asyncio.to_thread(path.read_bytes)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        resp = await _send_async(
            self._http,
            "POST",
            "/api/v1/sop/upload",
            files={"file": (path.name, raw_bytes, content_type)},
            data={"domain_hint": domain_hint},
        )
        return resp.json()

    async def deploy(self, config: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(self._http, "POST", "/api/v1/sop/deploy", json={"config": config})
        return resp.json()


class _AsyncA2AResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def agent_card(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/a2a/agent-card")
        return resp.json()

    async def agents(self) -> list[dict[str, Any]]:
        resp = await _send_async(self._http, "GET", "/api/v1/a2a/agents")
        return resp.json().get("agents", [])

    async def standard_agent_card(self) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            "/.well-known/agent-card.json", headers={"A2A-Version": "1.0"}
        )
        return resp.json()

    async def extended_agent_card(self) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            "/api/v1/a2a/extendedAgentCard", headers={"A2A-Version": "1.0"}
        )
        return resp.json()

    async def send_message(
        self,
        text: str,
        *,
        agent_type: str | None = None,
        company_id: str | None = None,
    ) -> dict[str, Any]:
        metadata: dict[str, str] = {}
        if agent_type is not None or company_id is not None:
            if not agent_type or not company_id:
                raise ValueError("agent_type and company_id must be provided together")
            metadata = {"agentType": agent_type, "companyId": company_id}
        resp = await _send_async(
            self._http,
            "POST",

            "/api/v1/a2a/message:send",
            json={
                "message": {
                    "messageId": str(uuid4()),
                    "role": "ROLE_USER",
                    "parts": [{"text": text}],
                    "metadata": metadata,
                }
            },
            headers={
                "Content-Type": "application/a2a+json",
                "Accept": "application/a2a+json",
                "A2A-Version": "1.0",
            },
        )
        return resp.json()

    async def stream_message(
        self,
        text: str,
        *,
        agent_type: str | None = None,
        company_id: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        metadata: dict[str, str] = {}
        if agent_type is not None or company_id is not None:
            if not agent_type or not company_id:
                raise ValueError("agent_type and company_id must be provided together")
            metadata = {"agentType": agent_type, "companyId": company_id}
        parser = SSEParser()
        async with self._http.stream(
            "POST",
            "/api/v1/a2a/message:stream",
            json={
                "message": {
                    "messageId": str(uuid4()),
                    "role": "ROLE_USER",
                    "parts": [{"text": text}],
                    "metadata": metadata,
                }
            },
            headers={
                "Content-Type": "application/a2a+json",
                "Accept": "text/event-stream",
                "A2A-Version": "1.0",
            },
        ) as resp:
            await araise_for_status_stream(resp)
            async for line in resp.aiter_lines():
                ev = parser.feed_line(line)
                if ev is not None:
                    yield ev
            trailing = parser.flush()
            if trailing is not None:
                yield trailing

    async def get_task(self, task_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",
            f"/api/v1/a2a/tasks/{_encode_segment(task_id, 'task_id')}",
        )
        return resp.json()

    async def create_buyer_access(
        self,
        *,
        merchant_id: str,
        seller_agent_id: str,
        buyer_agent_id: str,
        expires_days: int = 7,
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",
            "/api/v1/a2a/commerce/buyer-access",
            json={
                "merchant_id": merchant_id,
                "seller_agent_id": seller_agent_id,
                "buyer_agent_id": buyer_agent_id,
                "expires_days": expires_days,
            },
        )
        return resp.json()

    async def list_buyer_access(self, merchant_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",
            "/api/v1/a2a/commerce/buyer-access",
            params={"merchant_id": merchant_id},
        )
        return resp.json()

    async def revoke_buyer_access(self, access_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "DELETE",
            f"/api/v1/a2a/commerce/buyer-access/{_encode_segment(access_id, 'access_id')}",
        )
        return _json_or_empty(resp)


class _AsyncMCPResource:
    def __init__(self, http: httpx.AsyncClient, runs: _AsyncRunsResource | None = None) -> None:
        self._http = http
        self._runs = runs or _AsyncRunsResource(http)

    async def tools(self) -> list[dict[str, Any]]:
        resp = await _send_async(self._http, "GET", "/api/v1/mcp/tools")
        return resp.json().get("tools", [])

    async def call(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        prefer_async: bool = False,
        wait: bool | None = None,
        wait_timeout: float = 300.0,
        poll_interval: float = 1.0,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = build_hybrid_headers(prefer_async=prefer_async, idempotency_key=idempotency_key)
        resp = await _send_async(
            self._http,
            "POST",
            "/api/v1/mcp/call",
            json={"name": tool_name, "arguments": arguments or {}},
            headers=headers,
        )
        body = resp.json()
        if resp.status_code == 202 and should_wait_for_202(prefer_async=prefer_async, wait=wait):
            run_id = str(body.get("run_id") or "")
            if run_id:
                final_run = await self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return unwrap_completed_run(final_run)
        return body

    async def stream(
        self,
        method: str,
        *,
        params: dict[str, Any] | None = None,
        request_id: str | int = 1,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        headers = {"Mcp-Session-Id": session_id} if session_id else None
        resp = await _send_async(self._http, "POST", "/api/v1/mcp/stream", json=payload, headers=headers)
        return _json_or_empty(resp)

    async def stream_sse(
        self,
        method: str,
        *,
        params: dict[str, Any] | None = None,
        request_id: str | int = 1,
        session_id: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        headers: dict[str, str] = {"Accept": "text/event-stream"}
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        parser = SSEParser()
        async with self._http.stream("POST", "/api/v1/mcp/stream", json=payload, headers=headers) as resp:
            await araise_for_status_stream(resp)
            async for line in resp.aiter_lines():
                ev = parser.feed_line(line)
                if ev is not None:
                    yield ev
            trailing = parser.flush()
            if trailing is not None:
                yield trailing


class _AsyncCasesResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def submit(
        self,
        application: dict[str, Any],
        *,
        purpose: str,
        policy_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"application": application, "purpose": purpose}
        if policy_id is not None:
            payload["policy_id"] = policy_id
        resp = await _send_async(self._http, "POST", "/api/v1/governed-cases", json=payload)
        return resp.json()

    async def list(
        self, *, state: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        params: dict[str, Any] = {"limit": limit}
        if state is not None:
            params["state"] = state
        resp = await _send_async(self._http, "GET", "/api/v1/governed-cases", params=params)
        return resp.json()["cases"]

    async def get(self, case_ref: str) -> dict[str, Any]:
        if not _CASE_REF_RE.fullmatch(case_ref):
            raise ValueError(
                "case_ref must be a case_ identifier with 24 lowercase hex characters"
            )
        resp = await _send_async(self._http, "GET", f"/api/v1/governed-cases/{quote(case_ref, safe='')}")
        return resp.json()

    async def investigate(self, case_ref: str) -> dict[str, Any]:
        if not _CASE_REF_RE.fullmatch(case_ref):
            raise ValueError(
                "case_ref must be a case_ identifier with 24 lowercase hex characters"
            )
        resp = await _send_async(
            self._http,
            "POST",

            f"/api/v1/governed-cases/{quote(case_ref, safe='')}/investigate"
        )
        return resp.json()


class _AsyncWorkflowsResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def templates(self, domain: str | None = None) -> list[dict[str, Any]]:
        params = {"domain": domain} if domain else {}
        resp = await _send_async(self._http, "GET", "/api/v1/workflows/templates", params=params)
        data = resp.json()
        return data.get("items", data) if isinstance(data, dict) else data

    async def list(
        self,
        *,
        page: int = 1,
        per_page: int = 20,
        company_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if company_id:
            params["company_id"] = company_id
        resp = await _send_async(self._http, "GET", "/api/v1/workflows", params=params)
        return resp.json()

    async def generate(self, description: str, *, deploy: bool = False) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            "/api/v1/workflows/generate",
            json={"description": description, "deploy": deploy},
        )
        return resp.json()

    async def create(
        self,
        *,
        name: str,
        definition: dict[str, Any],
        version: str = "1.0",
        description: str | None = None,
        domain: str | None = None,
        trigger_type: str | None = None,
        trigger_config: dict[str, Any] | None = None,
        replan_on_failure: bool = False,
        company_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": name,
            "version": version,
            "definition": definition,
            "replan_on_failure": replan_on_failure,
        }
        optional = {
            "description": description,
            "domain": domain,
            "trigger_type": trigger_type,
            "trigger_config": trigger_config,
            "company_id": company_id,
        }
        payload.update({k: v for k, v in optional.items() if v is not None})
        resp = await _send_async(self._http, "POST", "/api/v1/workflows", json=payload)
        return resp.json()

    async def get(self, workflow_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/workflows/{_encode_segment(workflow_id, 'workflow_id')}"
        )
        return resp.json()

    async def run(
        self, workflow_id: str, *, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"/api/v1/workflows/{_encode_segment(workflow_id, 'workflow_id')}/run",
            json={"payload": payload or {}},
        )
        return resp.json()

    async def get_run(self, run_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/workflows/runs/{_encode_segment(run_id, 'run_id')}"
        )
        return resp.json()

    async def cancel_run(self, run_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",
            f"/api/v1/workflows/runs/{_encode_segment(run_id, 'run_id')}/cancel",
        )
        return resp.json()

    async def list_runs(self, workflow_id: str, *, page: int = 1, per_page: int = 20) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",
            f"/api/v1/workflows/{_encode_segment(workflow_id, 'workflow_id')}/runs",
            params={"page": page, "per_page": per_page},
        )
        return resp.json()

    async def delete(self, workflow_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "DELETE",
            f"/api/v1/workflows/{_encode_segment(workflow_id, 'workflow_id')}",
        )
        return _json_or_empty(resp)

    async def validate(self, definition: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",
            "/api/v1/workflows/validate",
            json={"definition": definition},
        )
        return resp.json()

    async def graph(self, workflow_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",
            f"/api/v1/workflows/{_encode_segment(workflow_id, 'workflow_id')}/graph",
        )
        return resp.json()


class _AsyncKnowledgeResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def search(self, query: str, *, top_k: int = 5) -> list[dict[str, Any]]:
        resp = await _send_async(
            self._http,
            "POST",
            "/api/v1/knowledge/search",
            json={"query": query, "top_k": top_k},
        )
        data = resp.json()
        return data.get("results", data) if isinstance(data, dict) else data

    async def supported_types(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/knowledge/supported-types")
        return resp.json()

    async def upload(
        self, file_path: str, *, duplicate_policy: str = "reject"
    ) -> dict[str, Any]:
        if duplicate_policy not in {"reject", "replace", "allow_duplicate"}:
            raise ValueError("duplicate_policy must be reject, replace, or allow_duplicate")
        params = {
            "replace": str(duplicate_policy == "replace").lower(),
            "allow_duplicate": str(duplicate_policy == "allow_duplicate").lower(),
        }
        path = Path(file_path)
        raw_bytes = await asyncio.to_thread(path.read_bytes)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        resp = await _send_async(
            self._http,
            "POST",
            "/api/v1/knowledge/upload",
            params=params,
            files={"file": (path.name, raw_bytes, content_type)},
        )
        return resp.json()

    async def documents(self, *, page: int = 1, per_page: int = 20) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            "/api/v1/knowledge/documents",
            params={"page": page, "per_page": per_page},
        )
        return resp.json()

    async def delete(self, document_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "DELETE",

            f"/api/v1/knowledge/documents/{_encode_segment(document_id, 'document_id')}"
        )
        return _json_or_empty(resp)

    async def health(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/knowledge/health")
        return resp.json()

    async def stats(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/knowledge/stats")
        return resp.json()


class _AsyncVoiceResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def status(self, *, agent_id: str | None = None) -> dict[str, Any]:
        params = {"agent_id": agent_id} if agent_id else None
        resp = await _send_async(self._http, "GET", "/api/v1/voice/status", params=params)
        return resp.json()

    async def save_config(self, config: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(self._http, "POST", "/api/v1/voice/config", json=config)
        return resp.json()

    async def test_connection(
        self, provider: str, credentials: dict[str, Any]
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            "/api/v1/voice/test-connection",
            json={"provider": provider, "credentials": credentials},
        )
        return resp.json()

    async def runtime_health(self, agent_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            "/api/v1/voice/runtime/health", params={"agent_id": agent_id}
        )
        return resp.json()

    async def calls(self, agent_id: str, *, limit: int = 25) -> list[dict[str, Any]]:
        resp = await _send_async(
            self._http,
            "GET",

            "/api/v1/voice/calls",
            params={"agent_id": agent_id, "limit": limit},
        )
        return resp.json()

    async def place_outbound_call(
        self, *, agent_id: str, to_number: str
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            "/api/v1/voice/calls/outbound",
            json={"agent_id": agent_id, "to_number": to_number},
        )
        return resp.json()

    async def engines(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/voice/engines")
        return resp.json()

    async def transcribe(
        self,
        *,
        filename: str,
        content: bytes,
        mime_type: str = "audio/wav",
        language: str = "en-IN",
        engine: str = "auto",
        store_in_vault: bool = False,
        company_id: str | None = None,
        thread_id: str | None = None,
        keyterms: str | None = None,
    ) -> dict[str, Any]:
        data: dict[str, str] = {
            "language": language,
            "engine": engine,
            "store_in_vault": str(store_in_vault).lower(),
        }
        if company_id:
            data["company_id"] = company_id
        if thread_id:
            data["thread_id"] = thread_id
        if keyterms:
            data["keyterms"] = keyterms
        resp = await _send_async(
            self._http,
            "POST",

            "/api/v1/voice/transcribe",
            files={"file": (filename, content, mime_type)},
            data=data,
        )
        return resp.json()

    async def synthesize(
        self,
        text: str,
        *,
        language: str = "en-IN",
        engine: str = "auto",
        voice: str | None = None,
        speaking_rate: float = 1.0,
    ) -> bytes:
        payload: dict[str, Any] = {
            "text": text,
            "language": language,
            "engine": engine,
            "speaking_rate": speaking_rate,
            "response_mode": "audio",
        }
        if voice is not None:
            payload["voice"] = voice
        resp = await _send_async(self._http, "POST", "/api/v1/voice/synthesize:stream", json=payload)
        return resp.content

    async def synthesize_stream(
        self,
        text: str,
        *,
        language: str = "en-IN",
        engine: str = "auto",
        voice: str | None = None,
        speaking_rate: float = 1.0,
    ) -> AsyncIterator[StreamEvent]:
        payload: dict[str, Any] = {
            "text": text,
            "language": language,
            "engine": engine,
            "speaking_rate": speaking_rate,
            "response_mode": "sse",
        }
        if voice is not None:
            payload["voice"] = voice
        parser = SSEParser()
        async with self._http.stream(
            "POST",
            "/api/v1/voice/synthesize:stream",
            json=payload,
            headers={"Accept": "text/event-stream"},
        ) as resp:
            await araise_for_status_stream(resp)
            async for line in resp.aiter_lines():
                ev = parser.feed_line(line)
                if ev is not None:
                    yield ev
            trailing = parser.flush()
            if trailing is not None:
                yield trailing

    async def create_session(
        self,
        *,
        agent_id: str | None = None,
        thread_id: str | None = None,
        company_id: str | None = None,
        engine_mode: str = "cascaded_governed",
        realtime_provider: str | None = None,
        transport: str = "websocket",
        language: str | None = None,
        locale: str | None = None,
        stt_engine: str = "auto",
        tts_engine: str = "auto",
    ) -> dict[str, Any]:
        resolved_transport = "websocket" if transport == "ws" else transport
        payload: dict[str, Any] = {
            "engine_mode": engine_mode,
            "transport": resolved_transport,
            "language": language or locale or "en-IN",
            "stt_engine": stt_engine,
            "tts_engine": tts_engine,
        }
        if agent_id:
            payload["agent_id"] = agent_id
        if thread_id:
            payload["thread_id"] = thread_id
        if company_id:
            payload["company_id"] = company_id
        if realtime_provider:
            payload["realtime_provider"] = realtime_provider
        resp = await _send_async(self._http, "POST", "/api/v1/voice/sessions", json=payload)
        return resp.json()

    async def list_sessions(
        self,
        *,
        agent_id: str | None = None,
        thread_id: str | None = None,
        limit: int = 25,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if agent_id:
            params["agent_id"] = agent_id
        if thread_id:
            params["thread_id"] = thread_id
        resp = await _send_async(self._http, "GET", "/api/v1/voice/sessions", params=params)
        return resp.json()

    async def get_session(self, session_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/voice/sessions/{_encode_segment(session_id, 'session_id')}"
        )
        return resp.json()

    async def step_up(
        self,
        session_id: str,
        *,
        action: str,
        expected_dtmf_code: str | None = None,
        grant_token: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"action": action}
        if expected_dtmf_code is not None:
            payload["expected_dtmf_code"] = expected_dtmf_code
        if grant_token is not None:
            payload["grant_token"] = grant_token
        resp = await _send_async(
            self._http,
            "POST",

            f"/api/v1/voice/sessions/{_encode_segment(session_id, 'session_id')}/step-up",
            json=payload,
        )
        return resp.json()

    async def close_session(
        self,
        session_id: str,
        *,
        save_recording_to_vault: bool = False,
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"/api/v1/voice/sessions/{_encode_segment(session_id, 'session_id')}/close",
            json={"save_recording_to_vault": save_recording_to_vault},
        )
        return resp.json()


class _AsyncRPAResource:
    def __init__(self, http: httpx.AsyncClient, runs: _AsyncRunsResource | None = None) -> None:
        self._http = http
        self._runs = runs or _AsyncRunsResource(http)

    async def scripts(self) -> list[dict[str, Any]]:
        resp = await _send_async(self._http, "GET", "/api/v1/rpa/scripts")
        return resp.json()

    async def history(self, *, limit: int = 50) -> list[dict[str, Any]]:
        resp = await _send_async(self._http, "GET", "/api/v1/rpa/history", params={"limit": limit})
        return resp.json()

    async def run(
        self,
        script_id: str,
        *,
        params: dict[str, Any] | None = None,
        prefer_async: bool = False,
        wait: bool | None = None,
        wait_timeout: float = 300.0,
        poll_interval: float = 1.0,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = build_hybrid_headers(prefer_async=prefer_async, idempotency_key=idempotency_key)
        resp = await _send_async(
            self._http,
            "POST",
            f"/api/v1/rpa/scripts/{_encode_segment(script_id, 'script_id')}/run",
            json={"params": params or {}},
            headers=headers,
        )
        body = resp.json()
        if resp.status_code == 202 and should_wait_for_202(prefer_async=prefer_async, wait=wait):
            run_id = str(body.get("run_id") or "")
            if run_id:
                final_run = await self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return unwrap_completed_run(final_run)
        return body


class _AsyncBridgesResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(self) -> list[dict[str, Any]]:
        resp = await _send_async(self._http, "GET", "/api/v1/bridge/list")
        return resp.json()

    async def register(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(self._http, "POST", "/api/v1/bridge/register", json=data)
        return resp.json()

    async def status(self, bridge_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/bridge/{_encode_segment(bridge_id, 'bridge_id')}/status"
        )
        return resp.json()

    async def deregister(self, bridge_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "DELETE",

            f"/api/v1/bridge/{_encode_segment(bridge_id, 'bridge_id')}"
        )
        return _json_or_empty(resp)

    async def route(
        self, connector_type: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"/api/v1/bridge/route/{_encode_segment(connector_type, 'connector_type')}",
            json=payload,
        )
        return resp.json()


class _AsyncCommerceResource:
    _PREFIX = "/api/v1/commerce/runtime"

    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def create_onboarding_packet(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"{self._PREFIX}/seller-agents/onboarding-packets", json=data
        )
        return resp.json()

    async def onboarding_packet(self, packet_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"{self._PREFIX}/seller-agents/onboarding-packets/{_encode_segment(packet_id, 'packet_id')}"
        )
        return resp.json()

    async def configure_shopify(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"{self._PREFIX}/seller-agents/connectors/shopify/credentials", json=data
        )
        return resp.json()

    async def shopify_status(self, merchant_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"{self._PREFIX}/seller-agents/connectors/shopify/status",
            params={"merchant_id": merchant_id},
        )
        return resp.json()

    async def sync_shopify(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"{self._PREFIX}/seller-agents/shopify/sync", json=data
        )
        return resp.json()

    async def request_grantex_authority(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"{self._PREFIX}/authority/grantex/request", json=data
        )
        return resp.json()

    async def cache_artifacts(
        self, artifacts: list[dict[str, Any]], *, buyer_agent_id: str | None = None
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"{self._PREFIX}/artifacts/cache",
            json={"artifacts": artifacts, "buyer_agent_id": buyer_agent_id},
        )
        return resp.json()

    async def ask(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"{self._PREFIX}/buyer-sessions/ask", json=data
        )
        return resp.json()

    async def products(
        self,
        *,
        merchant_id: str,
        seller_agent_id: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        params = {"merchant_id": merchant_id}
        if seller_agent_id:
            params["seller_agent_id"] = seller_agent_id
        if query:
            params["q"] = query
        resp = await _send_async(self._http, "GET", f"{self._PREFIX}/products", params=params)
        return resp.json()

    async def protocol_adapters(
        self,
        *,
        merchant_id: str,
        seller_agent_id: str,
        buyer_agent_id: str | None = None,
    ) -> dict[str, Any]:
        params = {"merchant_id": merchant_id, "seller_agent_id": seller_agent_id}
        if buyer_agent_id:
            params["buyer_agent_id"] = buyer_agent_id
        resp = await _send_async(
            self._http,
            "GET",

            f"{self._PREFIX}/protocol-adapters", params=params
        )
        return resp.json()

    async def protocol_adapter(
        self,
        surface: str,
        *,
        merchant_id: str,
        seller_agent_id: str,
        buyer_agent_id: str | None = None,
    ) -> dict[str, Any]:
        params = {"merchant_id": merchant_id, "seller_agent_id": seller_agent_id}
        if buyer_agent_id:
            params["buyer_agent_id"] = buyer_agent_id
        resp = await _send_async(
            self._http,
            "GET",

            f"{self._PREFIX}/protocol-adapters/{_encode_segment(surface, 'surface')}",
            params=params,
        )
        return resp.json()

    async def bridge_surfaces(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", f"{self._PREFIX}/bridges/surfaces")
        return resp.json()

    async def verify_mandate_capability(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"{self._PREFIX}/providers/plural-pine/mandate-capability/verify", json=data
        )
        return resp.json()

    async def prepare_purchase(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(self._http, "POST", f"{self._PREFIX}/purchase/prepare", json=data)
        return resp.json()

    async def offline_pos_readiness(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", f"{self._PREFIX}/pos/offline/readiness")
        return resp.json()

    async def create_offline_pos_handoff(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"{self._PREFIX}/pos/offline/handoffs", json=data
        )
        return resp.json()

    async def confirm_offline_pos_handoff(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"{self._PREFIX}/pos/offline/confirmations", json=data
        )
        return resp.json()

    async def simulate_offline_pos_confirmation(
        self, data: dict[str, Any]
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"{self._PREFIX}/pos/offline/simulator/confirm", json=data
        )
        return resp.json()


class _AsyncMediaResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def upload(
        self,
        *,
        filename: str,
        content: bytes,
        mime_type: str = "application/octet-stream",
        source: str = "chat_upload",
        company_id: str | None = None,
        thread_id: str | None = None,
        normalize_audio: bool = False,
    ) -> dict[str, Any]:
        data: dict[str, str] = {
            "source": source,
            "normalize_audio": str(normalize_audio).lower(),
        }
        if company_id:
            data["company_id"] = company_id
        if thread_id:
            data["thread_id"] = thread_id
        resp = await _send_async(
            self._http,
            "POST",

            "/api/v1/media/uploads",
            files={"file": (filename, content, mime_type)},
            data=data,
        )
        return resp.json()

    async def get(self, asset_id: str, *, company_id: str | None = None) -> dict[str, Any]:
        params = {"company_id": company_id} if company_id else None
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/media/{_encode_segment(asset_id, 'asset_id')}",
            params=params,
        )
        return resp.json()

    async def download(
        self,
        asset_id: str,
        *,
        disposition: str = "attachment",
        company_id: str | None = None,
    ) -> bytes:
        params: dict[str, Any] = {"disposition": disposition}
        if company_id:
            params["company_id"] = company_id
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/media/{_encode_segment(asset_id, 'asset_id')}/content",
            params=params,
        )
        return resp.content

    async def delete(
        self, asset_id: str, *, company_id: str | None = None
    ) -> dict[str, Any]:
        params = {"company_id": company_id} if company_id else None
        resp = await _send_async(
            self._http,
            "DELETE",

            f"/api/v1/media/{_encode_segment(asset_id, 'asset_id')}",
            params=params,
        )
        return _json_or_empty(resp)


class _AsyncChatResource:
    def __init__(self, http: httpx.AsyncClient, runs: _AsyncRunsResource | None = None) -> None:
        self._http = http
        self._runs = runs or _AsyncRunsResource(http)

    async def query(
        self,
        query: str,
        *,
        company_id: str = "",
        agent_id: str = "",
        thread_id: str = "",
        attachments: list[str] | None = None,
        content_blocks: list[dict[str, Any]] | None = None,
        prefer_async: bool = False,
        wait: bool | None = None,
        wait_timeout: float = 300.0,
        poll_interval: float = 1.0,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "query": query,
            "company_id": company_id,
            "agent_id": agent_id,
            "thread_id": thread_id,
        }
        if attachments is not None:
            payload["attachments"] = attachments
        if content_blocks is not None:
            payload["content_blocks"] = content_blocks
        headers = build_hybrid_headers(prefer_async=prefer_async, idempotency_key=idempotency_key)
        resp = await _send_async(self._http, "POST", "/api/v1/chat/query", json=payload, headers=headers)
        body = resp.json()
        if resp.status_code == 202 and should_wait_for_202(prefer_async=prefer_async, wait=wait):
            run_id = str(body.get("run_id") or "")
            if run_id:
                final_run = await self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return unwrap_completed_run(final_run)
        return body

    async def history(self, *, company_id: str = "", agent_id: str = "") -> dict[str, Any]:
        params: dict[str, str] = {}
        if company_id:
            params["company_id"] = company_id
        if agent_id:
            params["agent_id"] = agent_id
        resp = await _send_async(self._http, "GET", "/api/v1/chat/history", params=params or None)
        return resp.json()

    async def status(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/chat/status")
        return resp.json()

    async def list_threads(
        self,
        *,
        company_id: str = "",
        agent_id: str = "",
        search: str = "",
        include_archived: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "include_archived": include_archived,
            "limit": limit,
        }
        if company_id:
            params["company_id"] = company_id
        if agent_id:
            params["agent_id"] = agent_id
        if search:
            params["search"] = search
        resp = await _send_async(self._http, "GET", "/api/v1/chat/threads", params=params)
        return resp.json()

    async def create_thread(
        self,
        *,
        company_id: str = "",
        agent_id: str = "",
        title: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"company_id": company_id, "agent_id": agent_id}
        if title is not None:
            payload["title"] = title
        resp = await _send_async(self._http, "POST", "/api/v1/chat/threads", json=payload)
        return resp.json()

    async def get_thread(self, thread_id: str, *, limit: int = 100) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/chat/threads/{_encode_segment(thread_id, 'thread_id')}",
            params={"limit": limit},
        )
        return resp.json()

    async def update_thread(
        self,
        thread_id: str,
        *,
        title: str | None = None,
        pinned: bool | None = None,
        archived: bool | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if pinned is not None:
            payload["pinned"] = pinned
        if archived is not None:
            payload["archived"] = archived
        resp = await _send_async(
            self._http,
            "PATCH",

            f"/api/v1/chat/threads/{_encode_segment(thread_id, 'thread_id')}",
            json=payload,
        )
        return resp.json()

    async def delete_thread(self, thread_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "DELETE",

            f"/api/v1/chat/threads/{_encode_segment(thread_id, 'thread_id')}"
        )
        return _json_or_empty(resp)

    async def stream_message(
        self,
        thread_id: str,
        *,
        query: str,
        company_id: str = "",
        agent_id: str = "",
        attachments: list[str] | None = None,
        content_blocks: list[dict[str, Any]] | None = None,
        parent_message_id: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        payload: dict[str, Any] = {
            "query": query,
            "company_id": company_id,
            "agent_id": agent_id,
        }
        if attachments is not None:
            payload["attachments"] = attachments
        if content_blocks is not None:
            payload["content_blocks"] = content_blocks
        if parent_message_id is not None:
            payload["parent_message_id"] = parent_message_id
        parser = SSEParser()
        async with self._http.stream(
            "POST",
            f"/api/v1/chat/threads/{_encode_segment(thread_id, 'thread_id')}/messages:stream",
            json=payload,
            headers={"Accept": "text/event-stream"},
        ) as resp:
            await araise_for_status_stream(resp)
            async for line in resp.aiter_lines():
                ev = parser.feed_line(line)
                if ev is not None:
                    yield ev
            trailing = parser.flush()
            if trailing is not None:
                yield trailing


class _AsyncMemoryResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def policy(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/memory/policy")
        return resp.json()

    async def recall(
        self,
        subject: str,
        *,
        query: str | None = None,
        agent_id: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"subject": subject, "limit": limit}
        if query:
            params["q"] = query
        if agent_id:
            params["agent_id"] = agent_id
        resp = await _send_async(self._http, "GET", "/api/v1/memory", params=params)
        return resp.json()

    async def remember(
        self,
        *,
        subject: str,
        content: str,
        kind: str = "fact",
        importance: int = 3,
        agent_id: str | None = None,
        retention_days: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "subject": subject,
            "content": content,
            "kind": kind,
            "importance": importance,
        }
        if agent_id is not None:
            payload["agent_id"] = agent_id
        if retention_days is not None:
            payload["retention_days"] = retention_days
        resp = await _send_async(self._http, "POST", "/api/v1/memory", json=payload)
        return resp.json()

    async def erase(
        self, subject: str, *, agent_id: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"subject": subject}
        if agent_id:
            params["agent_id"] = agent_id
        resp = await _send_async(self._http, "DELETE", "/api/v1/memory", params=params)
        return _json_or_empty(resp)

    async def prune(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "POST", "/api/v1/memory/prune")
        return resp.json()


class _AsyncEvalsResource:
    def __init__(self, http: httpx.AsyncClient, runs: _AsyncRunsResource | None = None) -> None:
        self._http = http
        self._runs = runs or _AsyncRunsResource(http)

    async def summary(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/evals")
        return resp.json()

    async def list_datasets(self, *, include_archived: bool = False) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            "/api/v1/eval-datasets",
            params={"include_archived": include_archived},
        )
        return resp.json()

    async def create_dataset(
        self,
        *,
        name: str,
        cases: list[dict[str, Any]],
        description: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": name, "cases": cases}
        if description is not None:
            payload["description"] = description
        if note is not None:
            payload["note"] = note
        resp = await _send_async(self._http, "POST", "/api/v1/eval-datasets", json=payload)
        return resp.json()

    async def get_dataset(self, dataset_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/eval-datasets/{_encode_segment(dataset_id, 'dataset_id')}"
        )
        return resp.json()

    async def add_dataset_version(
        self,
        dataset_id: str,
        *,
        cases: list[dict[str, Any]],
        note: str | None = None,
        expected_latest: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"cases": cases}
        if note is not None:
            payload["note"] = note
        if expected_latest is not None:
            payload["expected_latest"] = expected_latest
        resp = await _send_async(
            self._http,
            "POST",

            f"/api/v1/eval-datasets/{_encode_segment(dataset_id, 'dataset_id')}/versions",
            json=payload,
        )
        return resp.json()

    async def archive_dataset(self, dataset_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "DELETE",

            f"/api/v1/eval-datasets/{_encode_segment(dataset_id, 'dataset_id')}"
        )
        return _json_or_empty(resp)

    async def run_dataset(
        self,
        dataset_id: str,
        *,
        model: str,
        version: int | None = None,
        system: str | None = None,
        agent_id: str | None = None,
        max_tokens: int | None = None,
        offset: int = 0,
        limit: int = 25,
        judges: list[str] | None = None,
        judge_model: str | None = None,
        prompt_label: str | None = None,
        store: bool = True,
        prefer_async: bool = False,
        wait: bool | None = None,
        wait_timeout: float = 300.0,
        poll_interval: float = 1.0,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "offset": offset,
            "limit": limit,
            "store": store,
        }
        if version is not None:
            payload["version"] = version
        if system is not None:
            payload["system"] = system
        if agent_id is not None:
            payload["agent_id"] = agent_id
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if judges is not None:
            payload["judges"] = judges
        if judge_model is not None:
            payload["judge_model"] = judge_model
        if prompt_label is not None:
            payload["prompt_label"] = prompt_label
        headers = build_hybrid_headers(prefer_async=prefer_async, idempotency_key=idempotency_key)
        resp = await _send_async(
            self._http,
            "POST",
            f"/api/v1/eval-datasets/{_encode_segment(dataset_id, 'dataset_id')}/run",
            json=payload,
            headers=headers,
        )
        body = resp.json()
        if resp.status_code == 202 and should_wait_for_202(prefer_async=prefer_async, wait=wait):
            run_id = str(body.get("run_id") or "")
            if run_id:
                final_run = await self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return unwrap_completed_run(final_run)
        return body

    async def list_runs(self, dataset_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/eval-datasets/{_encode_segment(dataset_id, 'dataset_id')}/runs"
        )
        return resp.json()

    async def compare_models(
        self, dataset_id: str, *, version: int | None = None
    ) -> dict[str, Any]:
        params = {"version": version} if version is not None else None
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/eval-datasets/{_encode_segment(dataset_id, 'dataset_id')}/compare",
            params=params,
        )
        return resp.json()

    async def get_run(self, run_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/eval-runs/{_encode_segment(run_id, 'run_id')}"
        )
        return resp.json()


class _AsyncGuardrailsResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def status(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/guardrails/status")
        return resp.json()

    async def list_rules(self, *, include_disabled: bool = False) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            "/api/v1/guardrails/rules",
            params={"include_disabled": include_disabled},
        )
        return resp.json()

    async def evaluate(
        self,
        text: str,
        *,
        stage: str = "input",
        agent_id: str | None = None,
        use_case: str | None = None,
        risk_tier: str | None = None,
        context: list[str] | None = None,
        user_input: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"stage": stage, "text": text}
        if agent_id is not None:
            payload["agent_id"] = agent_id
        if use_case is not None:
            payload["use_case"] = use_case
        if risk_tier is not None:
            payload["risk_tier"] = risk_tier
        if context is not None:
            payload["context"] = context
        if user_input is not None:
            payload["user_input"] = user_input
        resp = await _send_async(self._http, "POST", "/api/v1/guardrails/evaluate", json=payload)
        return resp.json()

    async def check(
        self,
        text: str,
        *,
        stage: str | None = None,
        direction: str = "input",
        agent_id: str | None = None,
        use_case: str | None = None,
        risk_tier: str | None = None,
    ) -> dict[str, Any]:
        return await self.evaluate(
            text,
            stage=stage or direction,
            agent_id=agent_id,
            use_case=use_case,
            risk_tier=risk_tier,
        )

    async def content_safety_check(
        self, text: str, *, config: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"text": text}
        if config is not None:
            payload["config"] = config
        resp = await _send_async(self._http, "POST", "/api/v1/content-safety/check", json=payload)
        return resp.json()


class _AsyncApprovalsResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(
        self,
        *,
        status: str | None = None,
        domain: str | None = None,
        priority: str | None = None,
        include_expired: bool = False,
        page: int = 1,
        per_page: int = 20,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "include_expired": include_expired,
            "page": page,
            "per_page": per_page,
        }
        if status is not None:
            params["status"] = status
        if domain is not None:
            params["domain"] = domain
        if priority is not None:
            params["priority"] = priority
        resp = await _send_async(self._http, "GET", "/api/v1/approvals", params=params)
        return resp.json()

    async def list_pending(
        self,
        *,
        domain: str | None = None,
        priority: str | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> dict[str, Any]:
        return await self.list(
            status="pending",
            domain=domain,
            priority=priority,
            page=page,
            per_page=per_page,
        )

    async def decide(
        self,
        hitl_id: str,
        *,
        decision: str,
        notes: str = "",
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"/api/v1/approvals/{_encode_segment(hitl_id, 'hitl_id')}/decide",
            json={"decision": decision, "notes": notes},
        )
        return resp.json()


class _AsyncToolRegistryResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/tools/registry")
        return resp.json()

    async def register(self, registration: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(self._http, "POST", "/api/v1/tools/registry", json=registration)
        return resp.json()

    async def check(self, name: str, params: dict[str, Any]) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            "/api/v1/tools/registry/check",
            params={"name": name},
            json={"params": params},
        )
        return resp.json()

    async def upsert_http_tool(
        self, name: str, config: dict[str, Any]
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "PUT",

            f"/api/v1/tools/registry-http/{_encode_segment(name, 'name')}",
            json=config,
        )
        return resp.json()

    async def get_http_tool(self, name: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/tools/registry-http/{_encode_segment(name, 'name')}"
        )
        return resp.json()

    async def invoke_http_tool(
        self, name: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "POST",

            f"/api/v1/tools/registry-http/{_encode_segment(name, 'name')}/invoke",
            json={"params": params},
        )
        return resp.json()

    async def import_openapi(
        self,
        spec: dict[str, Any],
        *,
        name_prefix: str = "custom_http",
        base_url_override: str | None = None,
        auth_header: str = "",
        auth_secret: str = "",
        hmac_signing_secret: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "spec": spec,
            "name_prefix": name_prefix,
            "auth_header": auth_header,
            "auth_secret": auth_secret,
            "hmac_signing_secret": hmac_signing_secret,
        }
        if base_url_override is not None:
            payload["base_url_override"] = base_url_override
        resp = await _send_async(self._http, "POST", "/api/v1/tools/registry-openapi/import", json=payload)
        return resp.json()


class _AsyncSpendResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def status(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/spend/status")
        return resp.json()

    async def coverage(
        self,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
    ) -> dict[str, Any]:
        start_str, end_str = _default_date_window(start, end)
        resp = await _send_async(
            self._http,
            "GET",

            "/api/v1/spend/coverage",
            params={"start": start_str, "end": end_str},
        )
        return resp.json()

    async def rollups(
        self,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
        group_by: str = "provider",
        provider: str | None = None,
        usage_type: str | None = None,
        org_node_id: str | None = None,
    ) -> dict[str, Any]:
        start_str, end_str = _default_date_window(start, end)
        params: dict[str, Any] = {
            "start": start_str,
            "end": end_str,
            "group_by": group_by,
        }
        if provider:
            params["provider"] = provider
        if usage_type:
            params["usage_type"] = usage_type
        if org_node_id:
            params["org_node_id"] = org_node_id
        resp = await _send_async(self._http, "GET", "/api/v1/spend/rollups", params=params)
        return resp.json()

    async def gate(self, period: str) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/spend/gate", params={"period": period})
        return resp.json()


class _AsyncAgentTeamsResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(self, *, domain: str | None = None) -> dict[str, Any]:
        params = {"domain": domain} if domain else None
        resp = await _send_async(self._http, "GET", "/api/v1/agent-teams", params=params)
        return resp.json()

    async def get(self, team_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/agent-teams/{_encode_segment(team_id, 'team_id')}"
        )
        return resp.json()

    async def create(
        self,
        *,
        name: str,
        domain: str | None = None,
        routing_rules: Any = None,
        members: Any = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": name,
            "routing_rules": list(routing_rules or []),
            "members": list(members or []),
        }
        if domain is not None:
            payload["domain"] = domain
        resp = await _send_async(self._http, "POST", "/api/v1/agent-teams", json=payload)
        return resp.json()


class _AsyncTracesResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def store(
        self,
        *,
        run_id: str,
        payload: dict[str, Any],
        agent_id: str | None = None,
        failure_code: str = "",
        retention_days: int = 30,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "run_id": run_id,
            "payload": payload,
            "failure_code": failure_code,
            "retention_days": retention_days,
        }
        if agent_id is not None:
            body["agent_id"] = agent_id
        resp = await _send_async(self._http, "POST", "/api/v1/traces/vault", json=body)
        return resp.json()

    async def get(self, run_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",

            f"/api/v1/traces/vault/{_encode_segment(run_id, 'run_id')}"
        )
        return resp.json()

    async def delete(self, run_id: str) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "DELETE",

            f"/api/v1/traces/vault/{_encode_segment(run_id, 'run_id')}"
        )
        return _json_or_empty(resp)


class AsyncAgenticOrg:
    """Async AgenticOrg Python SDK client with full v0.6.0 resource parity."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        grantex_token: str | None = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        retry_base_delay: float = 0.5,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key or os.getenv("AGENTICORG_API_KEY", "")
        self._base_url = (
            base_url or os.getenv("AGENTICORG_BASE_URL", "https://app.agenticorg.ai")
        ).rstrip("/")
        self._grantex_token = grantex_token or os.getenv("AGENTICORG_GRANTEX_TOKEN", "")
        if not self._api_key and not self._grantex_token:
            raise ValueError(
                "Provide api_key or grantex_token, or set AGENTICORG_API_KEY / AGENTICORG_GRANTEX_TOKEN env var."
            )
        token = self._grantex_token or self._api_key
        client_kwargs: dict[str, Any] = {
            "base_url": self._base_url,
            "timeout": timeout,
            "headers": {"Authorization": f"Bearer {token}"},
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._http = httpx.AsyncClient(**client_kwargs)
        self._http._ao_max_retries = max_retries
        self._http._ao_retry_base_delay = retry_base_delay

        self.runs = _AsyncRunsResource(self._http)
        self.agents = _AsyncAgentsResource(self._http, self.runs)
        self.connectors = _AsyncConnectorsResource(self._http)
        self.sop = _AsyncSOPResource(self._http)
        self.a2a = _AsyncA2AResource(self._http)
        self.mcp = _AsyncMCPResource(self._http, self.runs)
        self.cases = _AsyncCasesResource(self._http)
        self.workflows = _AsyncWorkflowsResource(self._http)
        self.knowledge = _AsyncKnowledgeResource(self._http)
        self.voice = _AsyncVoiceResource(self._http)
        self.rpa = _AsyncRPAResource(self._http, self.runs)
        self.bridges = _AsyncBridgesResource(self._http)
        self.commerce = _AsyncCommerceResource(self._http)
        self.media = _AsyncMediaResource(self._http)
        self.chat = _AsyncChatResource(self._http, self.runs)
        self.memory = _AsyncMemoryResource(self._http)
        self.evals = _AsyncEvalsResource(self._http, self.runs)
        self.guardrails = _AsyncGuardrailsResource(self._http)
        self.approvals = _AsyncApprovalsResource(self._http)
        self.tool_registry = _AsyncToolRegistryResource(self._http)
        self.spend = _AsyncSpendResource(self._http)
        self.agent_teams = _AsyncAgentTeamsResource(self._http)
        self.traces = _AsyncTracesResource(self._http)
        self.companies = _AsyncCompaniesResource(self._http)
        self.idp = _AsyncIDPResource(self._http, self.runs)
        self.audit = _AsyncAuditResource(self._http)
        self.operator_overrides = _AsyncOperatorOverridesResource(self._http)
        self.webhooks = _AsyncWebhooksResource(self._http)
        self.prompt_templates = _AsyncPromptTemplatesResource(self._http)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> AsyncAgenticOrg:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()
