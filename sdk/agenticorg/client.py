"""AgenticOrg SDK client."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

if __package__:
    from ._resources_v06 import (
        _AuditResource,
        _CompaniesResource,
        _IDPResource,
        _OperatorOverridesResource,
        _PromptTemplatesResource,
        _RunsResource,
        _send_sync,
        _WebhooksResource,
    )
    from ._transport import (
        SSEParser,
        build_hybrid_headers,
        is_uuid,
        should_wait_for_202,
        unwrap_completed_run,
    )
    from .errors import StreamEvent, raise_for_status_stream
else:  # pragma: no cover - standalone spec_from_file_location compatibility
    _sdk_parent = str(Path(__file__).resolve().parent.parent)
    if _sdk_parent not in sys.path:
        sys.path.insert(0, _sdk_parent)
    from agenticorg._resources_v06 import (
        _AuditResource,
        _CompaniesResource,
        _IDPResource,
        _OperatorOverridesResource,
        _PromptTemplatesResource,
        _RunsResource,
        _send_sync,
        _WebhooksResource,
    )
    from agenticorg._transport import (
        SSEParser,
        build_hybrid_headers,
        is_uuid,
        should_wait_for_202,
        unwrap_completed_run,
    )
    from agenticorg.errors import StreamEvent, raise_for_status_stream

_CASE_REF_RE = re.compile(r"^case_[0-9a-f]{24}$")
_FORBIDDEN_SEGMENT_CHARS = re.compile(r"[/\\?#\x00-\x1f\x7f]")


def _encode_segment(value: str, label: str) -> str:
    if not value or value in {".", ".."} or _FORBIDDEN_SEGMENT_CHARS.search(value):
        raise ValueError(f"Invalid {label}: must be a single non-empty path segment")
    return quote(value, safe="")


def _json_or_empty(resp: httpx.Response) -> Any:
    if resp.status_code == 204 or not resp.content or not resp.content.strip():
        return {}
    return resp.json()


def _default_date_window(
    start: str | date | None = None,
    end: str | date | None = None,
    days: int = 30,
) -> tuple[str, str]:
    today = datetime.now(UTC).date()
    end_str = end.isoformat() if isinstance(end, date) else (end or today.isoformat())
    start_str = (
        start.isoformat()
        if isinstance(start, date)
        else (start or (today - timedelta(days=days)).isoformat())
    )
    return start_str, end_str


def _parse_sse_data_line(line: str) -> dict[str, Any] | None:
    stripped = line.strip()
    if not stripped.startswith("data:"):
        return None
    raw = stripped[5:].strip()
    if not raw or raw == "[DONE]":
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"data": parsed}
    except json.JSONDecodeError:
        return {"raw": raw}


@dataclass
class AgentRunResult:
    """Canonical response shape for every agent-execution endpoint.

    Mirrors docs/api/agent-run-contract.md. Both /agents/{id}/run (canonical
    already after PR-A) and /a2a/tasks (legacy shape was {id, result:{…}})
    normalize into this single dataclass via :func:`_to_agent_run_result`.
    """

    run_id: str
    status: str  # completed | failed | hitl_triggered | budget_exceeded | queued | running | cancelled | timed_out
    output: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    reasoning_trace: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    runtime: str = ""
    agent_id: str | None = None
    agent_type: str | None = None
    correlation_id: str | None = None
    performance: dict[str, Any] | None = None
    explanation: dict[str, Any] | None = None
    hitl_trigger: str | None = None
    error: str | None = None
    status_url: str | None = None
    stream_url: str | None = None
    cancel_url: str | None = None
    # Raw response dict for power users / legacy fields.
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def is_pending(self) -> bool:
        """Return True when the run handed off to HTTP 202 and is still queued or running."""
        return self.status in {"queued", "running"}


def _to_agent_run_result(payload: dict[str, Any]) -> AgentRunResult:
    """Normalize any agent-run response shape (canonical, legacy, or 202 handoff) into
    :class:`AgentRunResult`.
    """
    run_id = payload.get("run_id") or payload.get("task_id") or payload.get("id") or ""

    if "output" in payload:
        output = payload.get("output") or {}
    else:
        nested = payload.get("result") or {}
        output = nested.get("output") if isinstance(nested, dict) else {} or {}
    if "confidence" in payload:
        confidence = float(payload.get("confidence") or 0.0)
    else:
        nested = payload.get("result") or {}
        confidence = float(nested.get("confidence") or 0.0) if isinstance(nested, dict) else 0.0

    return AgentRunResult(
        run_id=str(run_id),
        status=str(payload.get("status") or ""),
        output=output if isinstance(output, dict) else {},
        confidence=confidence,
        reasoning_trace=list(payload.get("reasoning_trace") or []),
        tool_calls=list(payload.get("tool_calls") or []),
        runtime=str(payload.get("runtime") or ""),
        agent_id=payload.get("agent_id"),
        agent_type=payload.get("agent_type"),
        correlation_id=payload.get("correlation_id"),
        performance=payload.get("performance") or None,
        explanation=payload.get("explanation") or None,
        hitl_trigger=payload.get("hitl_trigger") or None,
        error=payload.get("error") or None,
        status_url=payload.get("status_url") or None,
        stream_url=payload.get("stream_url") or None,
        cancel_url=payload.get("cancel_url") or None,
        raw=payload,
    )


class AgenticOrg:
    """AgenticOrg Python SDK client.

    Usage:
        client = AgenticOrg(api_key="your-key")
        result = client.agents.run(
            "ap_processor", inputs={"invoice_id": "INV-001"},
            company_id="00000000-0000-0000-0000-000000000001",
        )
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        grantex_token: str | None = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        retry_base_delay: float = 0.5,
        transport: httpx.BaseTransport | None = None,
    ):
        self._api_key = api_key or os.getenv("AGENTICORG_API_KEY", "")
        self._base_url = (base_url or os.getenv("AGENTICORG_BASE_URL", "https://app.agenticorg.ai")).rstrip("/")
        self._grantex_token = grantex_token or os.getenv("AGENTICORG_GRANTEX_TOKEN", "")
        self._timeout = timeout

        if not self._api_key and not self._grantex_token:
            raise ValueError(
                "Provide api_key or grantex_token, or set AGENTICORG_API_KEY / AGENTICORG_GRANTEX_TOKEN env var."
            )

        client_kwargs: dict[str, Any] = {
            "base_url": self._base_url,
            "timeout": timeout,
            "headers": self._build_headers(),
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._http = httpx.Client(**client_kwargs)
        self._http._ao_max_retries = max_retries
        self._http._ao_retry_base_delay = retry_base_delay

        self.runs = _RunsResource(self._http)
        self.agents = _AgentsResource(self._http, self.runs)
        self.connectors = _ConnectorsResource(self._http)
        self.sop = _SOPResource(self._http)
        self.a2a = _A2AResource(self._http)
        self.mcp = _MCPResource(self._http, self.runs)
        self.cases = _CasesResource(self._http)
        self.workflows = _WorkflowsResource(self._http)
        self.knowledge = _KnowledgeResource(self._http)
        self.voice = _VoiceResource(self._http)
        self.rpa = _RPAResource(self._http, self.runs)
        self.bridges = _BridgesResource(self._http)
        self.commerce = _CommerceResource(self._http)
        self.media = _MediaResource(self._http)
        self.chat = _ChatResource(self._http, self.runs)
        self.memory = _MemoryResource(self._http)
        self.evals = _EvalsResource(self._http, self.runs)
        self.guardrails = _GuardrailsResource(self._http)
        self.approvals = _ApprovalsResource(self._http)
        self.tool_registry = _ToolRegistryResource(self._http)
        self.spend = _SpendResource(self._http)
        self.agent_teams = _AgentTeamsResource(self._http)
        self.traces = _TracesResource(self._http)
        self.companies = _CompaniesResource(self._http)
        self.idp = _IDPResource(self._http, self.runs)
        self.audit = _AuditResource(self._http)
        self.operator_overrides = _OperatorOverridesResource(self._http)
        self.webhooks = _WebhooksResource(self._http)
        self.prompt_templates = _PromptTemplatesResource(self._http)

    def _build_headers(self) -> dict[str, str]:
        # Let httpx select the content type for each request. A client-level
        # application/json header is also inherited by multipart uploads and
        # prevents httpx from adding the required multipart boundary.
        headers: dict[str, str] = {}
        if self._grantex_token:
            headers["Authorization"] = f"Bearer {self._grantex_token}"
        elif self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def close(self) -> None:
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class _AgentsResource:
    def __init__(self, http: httpx.Client, runs: _RunsResource | None = None):
        self._http = http
        self._runs = runs or _RunsResource(http)

    def list(self, domain: str | None = None) -> list[dict[str, Any]]:
        """List all agents."""
        params = {}
        if domain:
            params["domain"] = domain
        resp = _send_sync(self._http, "GET", "/api/v1/agents", params=params)
        data = resp.json()
        return data.get("items", data) if isinstance(data, dict) else data

    def get(self, agent_id: str) -> dict[str, Any]:
        """Get agent details."""
        resp = _send_sync(self._http, "GET", f"/api/v1/agents/{_encode_segment(agent_id, 'agent_id')}")
        return resp.json()

    def run(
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
        """Run an agent and return the canonical :class:`AgentRunResult`.

        Handles Wave 4 HTTP ``202 Accepted`` handoffs transparently when
        ``wait=True`` (the default unless ``prefer_async=True``). Pass
        ``prefer_async=True`` or ``wait=False`` to receive the pending
        ``AgentRunResult`` immediately and follow it via ``client.runs``.
        """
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
            resp = _send_sync(self._http, "POST", f"/api/v1/agents/{safe_id}/run", json=payload, headers=headers)
        else:
            if not company_id:
                raise ValueError(
                    "company_id is required when running an agent by type "
                    "(POST /a2a/tasks); pass company_id=<company UUID>."
                )
            resp = _send_sync(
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
                final_run = self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return _to_agent_run_result(unwrap_completed_run(final_run))
        return _to_agent_run_result(body)

    def create(self, **kwargs: Any) -> dict[str, Any]:
        """Create a new agent."""
        resp = _send_sync(self._http, "POST", "/api/v1/agents", json=kwargs)
        return resp.json()

    def update(self, agent_id: str, **fields: Any) -> dict[str, Any]:
        """Update an agent configuration (``PATCH /api/v1/agents/{agent_id}``)."""
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = _send_sync(self._http, "PATCH", f"/api/v1/agents/{safe_id}", json=fields)
        return resp.json()

    def delete(self, agent_id: str) -> dict[str, Any]:
        """Delete an agent (``DELETE /api/v1/agents/{agent_id}``)."""
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = _send_sync(self._http, "DELETE", f"/api/v1/agents/{safe_id}")
        return _json_or_empty(resp)

    def pause(self, agent_id: str) -> dict[str, Any]:
        """Pause an agent (``POST /api/v1/agents/{agent_id}/pause``)."""
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = _send_sync(self._http, "POST", f"/api/v1/agents/{safe_id}/pause")
        return _json_or_empty(resp)

    def resume(self, agent_id: str) -> dict[str, Any]:
        """Resume a paused agent (``POST /api/v1/agents/{agent_id}/resume``)."""
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = _send_sync(self._http, "POST", f"/api/v1/agents/{safe_id}/resume")
        return _json_or_empty(resp)

    def retire(self, agent_id: str) -> dict[str, Any]:
        """Retire an agent (``POST /api/v1/agents/{agent_id}/retire``)."""
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = _send_sync(self._http, "POST", f"/api/v1/agents/{safe_id}/retire")
        return _json_or_empty(resp)

    def promote(self, agent_id: str) -> dict[str, Any]:
        """Promote a shadow agent to live (``POST /api/v1/agents/{agent_id}/promote``)."""
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = _send_sync(self._http, "POST", f"/api/v1/agents/{safe_id}/promote")
        return _json_or_empty(resp)

    def generate(
        self,
        description: str,
        *,
        deploy: bool = False,
        company_id: str | None = None,
    ) -> dict[str, Any]:
        """Generate an agent config from a plain-English description.

        If ``deploy`` is true, the API creates the top suggestion as a shadow
        agent. This mirrors ``POST /api/v1/agents/generate``.
        """
        payload: dict[str, Any] = {"description": description, "deploy": deploy}
        if company_id:
            payload["company_id"] = company_id
        resp = _send_sync(self._http, "POST", "/api/v1/agents/generate", json=payload)
        return resp.json()

    def stream(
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
    ) -> Iterator[StreamEvent]:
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
        with self._http.stream(
            "POST",
            f"/api/v1/agents/{safe_id}/run:stream",
            params=params or None,
            json=payload,
            headers=headers,
        ) as resp:
            raise_for_status_stream(resp)
            for line in resp.iter_lines():
                ev = parser.feed_line(line)
                if ev is not None:
                    yield ev
            trailing = parser.flush()
            if trailing is not None:
                yield trailing

    def delegate(self, agent_id: str, **kwargs: Any) -> dict[str, Any]:
        """Configure Grantex delegation from a parent agent to a child agent."""
        safe_id = _encode_segment(agent_id, "agent_id")
        resp = _send_sync(self._http, "POST", f"/api/v1/agents/{safe_id}/delegate", json=kwargs)
        return resp.json()


class _ConnectorsResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def list(self, category: str | None = None) -> list[dict[str, Any]]:
        params = {}
        if category:
            params["category"] = category
        resp = _send_sync(self._http, "GET", "/api/v1/connectors", params=params)
        data = resp.json()
        return data.get("items", data) if isinstance(data, dict) else data

    def get(self, connector_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            f"/api/v1/connectors/{_encode_segment(connector_id, 'connector_id')}"
        )
        return resp.json()

    def health(self, connector_id: str) -> dict[str, Any]:
        """Read the connector's tenant-scoped health state."""
        resp = _send_sync(self._http, "GET",
            f"/api/v1/connectors/{_encode_segment(connector_id, 'connector_id')}/health"
        )
        return resp.json()

    def test(self, connector_id: str) -> dict[str, Any]:
        """Run the backend's explicit connector connection test."""
        resp = _send_sync(self._http, "POST",
            f"/api/v1/connectors/{_encode_segment(connector_id, 'connector_id')}/test"
        )
        return resp.json()


class _SOPResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def parse_text(
        self,
        text: str,
        domain_hint: str = "",
        llm_model: str = "",
    ) -> dict[str, Any]:
        """Parse SOP text and return draft agent config."""
        resp = _send_sync(self._http, "POST",
            "/api/v1/sop/parse-text",
            json={
                "text": text,
                "domain_hint": domain_hint,
                "llm_model": llm_model,
            },
        )
        return resp.json()

    def upload(
        self,
        file_path: str,
        domain_hint: str = "",
    ) -> dict[str, Any]:
        """Upload a PDF/markdown file and parse it."""
        with open(file_path, "rb") as f:
            resp = _send_sync(self._http, "POST",
                "/api/v1/sop/upload",
                files={"file": f},
                data={"domain_hint": domain_hint},
            )
        return resp.json()

    def deploy(self, config: dict[str, Any]) -> dict[str, Any]:
        """Deploy a reviewed SOP config as a shadow agent."""
        resp = _send_sync(self._http, "POST", "/api/v1/sop/deploy", json={"config": config})
        return resp.json()


class _A2AResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def agent_card(self) -> dict[str, Any]:
        """Get the A2A agent discovery card."""
        resp = _send_sync(self._http, "GET", "/api/v1/a2a/agent-card")
        return resp.json()

    def agents(self) -> list[dict[str, Any]]:
        """List available agent types for A2A."""
        resp = _send_sync(self._http, "GET", "/api/v1/a2a/agents")
        return resp.json().get("agents", [])

    def standard_agent_card(self) -> dict[str, Any]:
        """Read the A2A v1 public card; merchant skills require approved access."""
        resp = _send_sync(self._http, "GET", "/.well-known/agent-card.json", headers={"A2A-Version": "1.0"})
        return resp.json()

    def extended_agent_card(self) -> dict[str, Any]:
        """Read the seller card using a merchant-issued buyer credential."""
        resp = _send_sync(self._http, "GET", "/api/v1/a2a/extendedAgentCard", headers={"A2A-Version": "1.0"})
        return resp.json()

    def send_message(
        self, text: str, *, agent_type: str | None = None, company_id: str | None = None,
    ) -> dict[str, Any]:
        """A2A v1 synchronous text turn. Buyer scope comes from the credential."""
        from uuid import uuid4

        metadata = {}
        if agent_type is not None or company_id is not None:
            if not agent_type or not company_id:
                raise ValueError("agent_type and company_id must be provided together")
            metadata = {"agentType": agent_type, "companyId": company_id}
        resp = _send_sync(self._http, "POST",
            "/api/v1/a2a/message:send",
            json={"message": {
                "messageId": str(uuid4()), "role": "ROLE_USER",
                "parts": [{"text": text}], "metadata": metadata,
            }},
            headers={
                "Content-Type": "application/a2a+json",
                "Accept": "application/a2a+json",
                "A2A-Version": "1.0",
            },
        )
        return resp.json()

    def stream_message(
        self, text: str, *, agent_type: str | None = None, company_id: str | None = None
    ) -> Iterator[StreamEvent]:
        """A2A v1 streaming text turn (``POST /api/v1/a2a/message:stream``)."""
        from uuid import uuid4

        metadata = {}
        if agent_type is not None or company_id is not None:
            if not agent_type or not company_id:
                raise ValueError("agent_type and company_id must be provided together")
            metadata = {"agentType": agent_type, "companyId": company_id}
        parser = SSEParser()
        with self._http.stream(
            "POST",
            "/api/v1/a2a/message:stream",
            json={"message": {
                "messageId": str(uuid4()), "role": "ROLE_USER",
                "parts": [{"text": text}], "metadata": metadata,
            }},
            headers={
                "Content-Type": "application/a2a+json",
                "Accept": "text/event-stream",
                "A2A-Version": "1.0",
            },
        ) as resp:
            raise_for_status_stream(resp)
            for line in resp.iter_lines():
                ev = parser.feed_line(line)
                if ev is not None:
                    yield ev
            trailing = parser.flush()
            if trailing is not None:
                yield trailing

    def get_task(self, task_id: str) -> dict[str, Any]:
        """Get an A2A task by ID."""
        resp = _send_sync(self._http, "GET", f"/api/v1/a2a/tasks/{_encode_segment(task_id, 'task_id')}")
        return resp.json()

    def create_buyer_access(
        self, *, merchant_id: str, seller_agent_id: str, buyer_agent_id: str,
        expires_days: int = 7,
    ) -> dict[str, Any]:
        """Tenant admin: mint one revocable credential, returned only once."""
        resp = _send_sync(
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

    def list_buyer_access(self, merchant_id: str) -> dict[str, Any]:
        """List buyer-access grants for a merchant."""
        resp = _send_sync(
            self._http,
            "GET",
            "/api/v1/a2a/commerce/buyer-access",
            params={"merchant_id": merchant_id},
        )
        return resp.json()

    def revoke_buyer_access(self, access_id: str) -> dict[str, Any]:
        resp = _send_sync(
            self._http,
            "DELETE",
            f"/api/v1/a2a/commerce/buyer-access/{_encode_segment(access_id, 'access_id')}",
        )
        return _json_or_empty(resp)


class _MCPResource:
    def __init__(self, http: httpx.Client, runs: _RunsResource | None = None):
        self._http = http
        self._runs = runs or _RunsResource(http)

    def tools(self) -> list[dict[str, Any]]:
        """List MCP tools."""
        resp = _send_sync(self._http, "GET", "/api/v1/mcp/tools")
        return resp.json().get("tools", [])

    def call(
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
        """Call an MCP tool (handles Wave 4 HTTP 202 handoff transparently)."""
        headers = build_hybrid_headers(prefer_async=prefer_async, idempotency_key=idempotency_key)
        resp = _send_sync(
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
                final_run = self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return unwrap_completed_run(final_run)
        return body

    def stream(
        self,
        method: str,
        *,
        params: dict[str, Any] | None = None,
        request_id: str | int = 1,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Send a Streamable HTTP MCP JSON-RPC 2.0 request (``POST /api/v1/mcp/stream``)."""
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        headers = {"Mcp-Session-Id": session_id} if session_id else None
        resp = _send_sync(self._http, "POST", "/api/v1/mcp/stream", json=payload, headers=headers)
        return _json_or_empty(resp)

    def stream_sse(
        self,
        method: str,
        *,
        params: dict[str, Any] | None = None,
        request_id: str | int = 1,
        session_id: str | None = None,
    ) -> Iterator[StreamEvent]:
        """Send a Streamable HTTP MCP JSON-RPC 2.0 request over SSE (``Accept: text/event-stream``)."""
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        headers: dict[str, str] = {"Accept": "text/event-stream"}
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        parser = SSEParser()
        with self._http.stream("POST", "/api/v1/mcp/stream", json=payload, headers=headers) as resp:
            raise_for_status_stream(resp)
            for line in resp.iter_lines():
                ev = parser.feed_line(line)
                if ev is not None:
                    yield ev
            trailing = parser.flush()
            if trailing is not None:
                yield trailing


class _CasesResource:
    """Machine-safe governed-case calls; human decisions remain in the console."""

    def __init__(self, http: httpx.Client):
        self._http = http

    def submit(
        self, application: dict[str, Any], *, purpose: str, policy_id: str | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"application": application, "purpose": purpose}
        if policy_id is not None:
            payload["policy_id"] = policy_id
        resp = _send_sync(self._http, "POST", "/api/v1/governed-cases", json=payload)
        return resp.json()

    def list(self, *, state: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        params: dict[str, Any] = {"limit": limit}
        if state is not None:
            params["state"] = state
        resp = _send_sync(self._http, "GET", "/api/v1/governed-cases", params=params)
        return resp.json()["cases"]

    def get(self, case_ref: str) -> dict[str, Any]:
        if not _CASE_REF_RE.fullmatch(case_ref):
            raise ValueError("case_ref must be a case_ identifier with 24 lowercase hex characters")
        resp = _send_sync(self._http, "GET", f"/api/v1/governed-cases/{quote(case_ref, safe='')}")
        return resp.json()

    def investigate(self, case_ref: str) -> dict[str, Any]:
        if not _CASE_REF_RE.fullmatch(case_ref):
            raise ValueError("case_ref must be a case_ identifier with 24 lowercase hex characters")
        resp = _send_sync(self._http, "POST", f"/api/v1/governed-cases/{quote(case_ref, safe='')}/investigate")
        return resp.json()


class _WorkflowsResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def templates(self, domain: str | None = None) -> list[dict[str, Any]]:
        """List workflow templates, optionally filtered by domain."""
        params = {"domain": domain} if domain else {}
        resp = _send_sync(self._http, "GET", "/api/v1/workflows/templates", params=params)
        data = resp.json()
        return data.get("items", data) if isinstance(data, dict) else data

    def list(
        self,
        *,
        page: int = 1,
        per_page: int = 20,
        company_id: str | None = None,
    ) -> dict[str, Any]:
        """List deployed workflows."""
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if company_id:
            params["company_id"] = company_id
        resp = _send_sync(self._http, "GET", "/api/v1/workflows", params=params)
        return resp.json()

    def generate(self, description: str, *, deploy: bool = False) -> dict[str, Any]:
        """Generate a workflow definition from a natural-language description."""
        resp = _send_sync(self._http, "POST",
            "/api/v1/workflows/generate",
            json={"description": description, "deploy": deploy},
        )
        return resp.json()

    def create(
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
        """Create a workflow definition."""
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
        payload.update({key: value for key, value in optional.items() if value is not None})
        resp = _send_sync(self._http, "POST", "/api/v1/workflows", json=payload)
        return resp.json()

    def get(self, workflow_id: str) -> dict[str, Any]:
        """Get a workflow definition."""
        resp = _send_sync(self._http, "GET",
            f"/api/v1/workflows/{_encode_segment(workflow_id, 'workflow_id')}"
        )
        return resp.json()

    def run(
        self,
        workflow_id: str,
        *,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start a workflow run."""
        resp = _send_sync(self._http, "POST",
            f"/api/v1/workflows/{_encode_segment(workflow_id, 'workflow_id')}/run",
            json={"payload": payload or {}},
        )
        return resp.json()

    def get_run(self, run_id: str) -> dict[str, Any]:
        """Get workflow run status and step outputs."""
        resp = _send_sync(self._http, "GET",
            f"/api/v1/workflows/runs/{_encode_segment(run_id, 'run_id')}"
        )
        return resp.json()

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        """Request cancellation of a workflow run."""
        resp = _send_sync(
            self._http,
            "POST",
            f"/api/v1/workflows/runs/{_encode_segment(run_id, 'run_id')}/cancel",
        )
        return resp.json()

    def list_runs(self, workflow_id: str, *, page: int = 1, per_page: int = 20) -> dict[str, Any]:
        """List runs for a workflow (``GET /api/v1/workflows/{workflow_id}/runs``)."""
        resp = _send_sync(
            self._http,
            "GET",
            f"/api/v1/workflows/{_encode_segment(workflow_id, 'workflow_id')}/runs",
            params={"page": page, "per_page": per_page},
        )
        return resp.json()

    def delete(self, workflow_id: str) -> dict[str, Any]:
        """Delete a workflow (``DELETE /api/v1/workflows/{workflow_id}``)."""
        resp = _send_sync(
            self._http,
            "DELETE",
            f"/api/v1/workflows/{_encode_segment(workflow_id, 'workflow_id')}",
        )
        return _json_or_empty(resp)

    def validate(self, definition: dict[str, Any]) -> dict[str, Any]:
        """Validate a workflow definition (``POST /api/v1/workflows/validate``)."""
        resp = _send_sync(self._http, "POST", "/api/v1/workflows/validate", json={"definition": definition})
        return resp.json()

    def graph(self, workflow_id: str) -> dict[str, Any]:
        """Return the DAG visualization graph for a workflow."""
        resp = _send_sync(
            self._http,
            "GET",
            f"/api/v1/workflows/{_encode_segment(workflow_id, 'workflow_id')}/graph",
        )
        return resp.json()


class _KnowledgeResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def search(self, query: str, *, top_k: int = 5) -> list[dict[str, Any]]:
        """Search the tenant knowledge base."""
        resp = _send_sync(
            self._http,
            "POST",
            "/api/v1/knowledge/search",
            json={"query": query, "top_k": top_k},
        )
        data = resp.json()
        return data.get("results", data) if isinstance(data, dict) else data

    def supported_types(self) -> dict[str, Any]:
        """Return accepted document, image, audio, video, and OCR formats."""
        resp = _send_sync(self._http, "GET", "/api/v1/knowledge/supported-types")
        return resp.json()

    def upload(self, file_path: str, *, duplicate_policy: str = "reject") -> dict[str, Any]:
        """Upload a knowledge document using a real multipart request."""
        if duplicate_policy not in {"reject", "replace", "allow_duplicate"}:
            raise ValueError("duplicate_policy must be reject, replace, or allow_duplicate")
        params = {
            "replace": str(duplicate_policy == "replace").lower(),
            "allow_duplicate": str(duplicate_policy == "allow_duplicate").lower(),
        }
        with open(file_path, "rb") as file_handle:
            resp = _send_sync(
                self._http,
                "POST",
                "/api/v1/knowledge/upload",
                params=params,
                files={"file": file_handle},
            )
        return resp.json()

    def documents(self, *, page: int = 1, per_page: int = 20) -> dict[str, Any]:
        """List tenant knowledge documents and extraction state."""
        resp = _send_sync(
            self._http,
            "GET",
            "/api/v1/knowledge/documents",
            params={"page": page, "per_page": per_page},
        )
        return resp.json()

    def delete(self, document_id: str) -> dict[str, Any]:
        """Delete one tenant knowledge document."""
        resp = _send_sync(
            self._http,
            "DELETE",
            f"/api/v1/knowledge/documents/{_encode_segment(document_id, 'document_id')}",
        )
        return _json_or_empty(resp)

    def health(self) -> dict[str, Any]:
        """Read the public retrieval/OCR backend health summary."""
        resp = _send_sync(self._http, "GET", "/api/v1/knowledge/health")
        return resp.json()

    def stats(self) -> dict[str, Any]:
        """Read tenant knowledge indexing statistics."""
        resp = _send_sync(self._http, "GET", "/api/v1/knowledge/stats")
        return resp.json()


class _VoiceResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def status(self, *, agent_id: str | None = None) -> dict[str, Any]:
        params = {"agent_id": agent_id} if agent_id else None
        resp = _send_sync(self._http, "GET", "/api/v1/voice/status", params=params)
        return resp.json()

    def save_config(self, config: dict[str, Any]) -> dict[str, Any]:
        """Store an admin-reviewed voice configuration; secrets are masked on return."""
        resp = _send_sync(self._http, "POST", "/api/v1/voice/config", json=config)
        return resp.json()

    def test_connection(self, provider: str, credentials: dict[str, Any]) -> dict[str, Any]:
        """Explicitly probe provider credentials without persisting them."""
        resp = _send_sync(self._http, "POST",
            "/api/v1/voice/test-connection",
            json={"provider": provider, "credentials": credentials},
        )
        return resp.json()

    def runtime_health(self, agent_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", "/api/v1/voice/runtime/health", params={"agent_id": agent_id})
        return resp.json()

    def calls(self, agent_id: str, *, limit: int = 25) -> list[dict[str, Any]]:
        resp = _send_sync(self._http, "GET",
            "/api/v1/voice/calls",
            params={"agent_id": agent_id, "limit": limit},
        )
        return resp.json()

    def place_outbound_call(self, *, agent_id: str, to_number: str) -> dict[str, Any]:
        """Place a real outbound call. This can incur provider charges."""
        resp = _send_sync(self._http, "POST",
            "/api/v1/voice/calls/outbound",
            json={"agent_id": agent_id, "to_number": to_number},
        )
        return resp.json()

    def engines(self) -> dict[str, Any]:
        """List available streaming STT/TTS engines and supported locales."""
        resp = _send_sync(self._http, "GET", "/api/v1/voice/engines")
        return resp.json()

    def transcribe(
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
        """Transcribe uploaded audio bytes via ``POST /api/v1/voice/transcribe``."""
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
        resp = _send_sync(self._http, "POST",
            "/api/v1/voice/transcribe",
            files={"file": (filename, content, mime_type)},
            data=data,
        )
        return resp.json()

    def synthesize(
        self,
        text: str,
        *,
        language: str = "en-IN",
        engine: str = "auto",
        voice: str | None = None,
        speaking_rate: float = 1.0,
    ) -> bytes:
        """Synthesize text to audio bytes via ``POST /api/v1/voice/synthesize:stream``."""
        payload: dict[str, Any] = {
            "text": text,
            "language": language,
            "engine": engine,
            "speaking_rate": speaking_rate,
            "response_mode": "audio",
        }
        if voice is not None:
            payload["voice"] = voice
        resp = _send_sync(self._http, "POST", "/api/v1/voice/synthesize:stream", json=payload)
        return resp.content

    def synthesize_stream(
        self,
        text: str,
        *,
        language: str = "en-IN",
        engine: str = "auto",
        voice: str | None = None,
        speaking_rate: float = 1.0,
    ) -> Iterator[StreamEvent]:
        """Synthesize text into sentence-chunked SSE frames via ``POST /api/v1/voice/synthesize:stream``."""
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
        with self._http.stream(
            "POST",
            "/api/v1/voice/synthesize:stream",
            json=payload,
            headers={"Accept": "text/event-stream"},
        ) as resp:
            raise_for_status_stream(resp)
            for line in resp.iter_lines():
                ev = parser.feed_line(line)
                if ev is not None:
                    yield ev
            trailing = parser.flush()
            if trailing is not None:
                yield trailing

    def create_session(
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
        """Create a governed full-duplex voice session (``POST /api/v1/voice/sessions``)."""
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
        resp = _send_sync(self._http, "POST", "/api/v1/voice/sessions", json=payload)
        return resp.json()

    def list_sessions(
        self,
        *,
        agent_id: str | None = None,
        thread_id: str | None = None,
        limit: int = 25,
    ) -> dict[str, Any]:
        """List recent full-duplex voice sessions."""
        params: dict[str, Any] = {"limit": limit}
        if agent_id:
            params["agent_id"] = agent_id
        if thread_id:
            params["thread_id"] = thread_id
        resp = _send_sync(self._http, "GET", "/api/v1/voice/sessions", params=params)
        return resp.json()

    def get_session(self, session_id: str) -> dict[str, Any]:
        """Fetch full-duplex voice session details and turns."""
        resp = _send_sync(self._http, "GET",
            f"/api/v1/voice/sessions/{_encode_segment(session_id, 'session_id')}"
        )
        return resp.json()

    def step_up(
        self,
        session_id: str,
        *,
        action: str,
        expected_dtmf_code: str | None = None,
        grant_token: str | None = None,
    ) -> dict[str, Any]:
        """Initiate DTMF step-up or verify a Grantex grant on an active voice session."""
        payload: dict[str, Any] = {"action": action}
        if expected_dtmf_code is not None:
            payload["expected_dtmf_code"] = expected_dtmf_code
        if grant_token is not None:
            payload["grant_token"] = grant_token
        resp = _send_sync(self._http, "POST",
            f"/api/v1/voice/sessions/{_encode_segment(session_id, 'session_id')}/step-up",
            json=payload,
        )
        return resp.json()

    def close_session(
        self,
        session_id: str,
        *,
        save_recording_to_vault: bool = False,
    ) -> dict[str, Any]:
        """Close an active full-duplex voice session."""
        resp = _send_sync(self._http, "POST",
            f"/api/v1/voice/sessions/{_encode_segment(session_id, 'session_id')}/close",
            json={"save_recording_to_vault": save_recording_to_vault},
        )
        return resp.json()


class _RPAResource:
    def __init__(self, http: httpx.Client, runs: _RunsResource | None = None):
        self._http = http
        self._runs = runs or _RunsResource(http)

    def scripts(self) -> list[dict[str, Any]]:
        resp = _send_sync(self._http, "GET", "/api/v1/rpa/scripts")
        return resp.json()

    def history(self, *, limit: int = 50) -> list[dict[str, Any]]:
        resp = _send_sync(self._http, "GET", "/api/v1/rpa/history", params={"limit": limit})
        return resp.json()

    def run(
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
        """Run an RPA script (handles Wave 4 HTTP 202 handoff transparently)."""
        headers = build_hybrid_headers(prefer_async=prefer_async, idempotency_key=idempotency_key)
        resp = _send_sync(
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
                final_run = self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return unwrap_completed_run(final_run)
        return body


class _BridgesResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def list(self) -> list[dict[str, Any]]:
        resp = _send_sync(self._http, "GET", "/api/v1/bridge/list")
        return resp.json()

    def register(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST", "/api/v1/bridge/register", json=data)
        return resp.json()

    def status(self, bridge_id: str) -> dict[str, Any]:
        resp = _send_sync(
            self._http,
            "GET",
            f"/api/v1/bridge/{_encode_segment(bridge_id, 'bridge_id')}/status",
        )
        return resp.json()

    def deregister(self, bridge_id: str) -> dict[str, Any]:
        resp = _send_sync(
            self._http,
            "DELETE",
            f"/api/v1/bridge/{_encode_segment(bridge_id, 'bridge_id')}",
        )
        return _json_or_empty(resp)

    def route(self, connector_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Route an explicit request to a registered local bridge."""
        resp = _send_sync(
            self._http,
            "POST",
            f"/api/v1/bridge/route/{_encode_segment(connector_type, 'connector_type')}",
            json=payload,
        )
        return resp.json()


class _CommerceResource:
    _PREFIX = "/api/v1/commerce/runtime"

    def __init__(self, http: httpx.Client):
        self._http = http

    def create_onboarding_packet(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST", f"{self._PREFIX}/seller-agents/onboarding-packets", json=data)
        return resp.json()

    def onboarding_packet(self, packet_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            f"{self._PREFIX}/seller-agents/onboarding-packets/{_encode_segment(packet_id, 'packet_id')}"
        )
        return resp.json()

    def configure_shopify(self, data: dict[str, Any]) -> dict[str, Any]:
        """Store Shopify credentials through the server's encrypted connector vault."""
        resp = _send_sync(self._http, "POST", f"{self._PREFIX}/seller-agents/connectors/shopify/credentials", json=data)
        return resp.json()

    def shopify_status(self, merchant_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            f"{self._PREFIX}/seller-agents/connectors/shopify/status",
            params={"merchant_id": merchant_id},
        )
        return resp.json()

    def sync_shopify(self, data: dict[str, Any]) -> dict[str, Any]:
        """Initiate a real read-only Shopify catalog sync."""
        resp = _send_sync(self._http, "POST", f"{self._PREFIX}/seller-agents/shopify/sync", json=data)
        return resp.json()

    def request_grantex_authority(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST", f"{self._PREFIX}/authority/grantex/request", json=data)
        return resp.json()

    def cache_artifacts(self, artifacts: list[dict[str, Any]], *, buyer_agent_id: str | None = None) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST",
            f"{self._PREFIX}/artifacts/cache",
            json={"artifacts": artifacts, "buyer_agent_id": buyer_agent_id},
        )
        return resp.json()

    def ask(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST", f"{self._PREFIX}/buyer-sessions/ask", json=data)
        return resp.json()

    def products(
        self, *, merchant_id: str, seller_agent_id: str | None = None, query: str | None = None
    ) -> dict[str, Any]:
        params = {"merchant_id": merchant_id}
        if seller_agent_id:
            params["seller_agent_id"] = seller_agent_id
        if query:
            params["q"] = query
        resp = _send_sync(self._http, "GET", f"{self._PREFIX}/products", params=params)
        return resp.json()

    def protocol_adapters(
        self,
        *,
        merchant_id: str,
        seller_agent_id: str,
        buyer_agent_id: str | None = None,
    ) -> dict[str, Any]:
        params = {"merchant_id": merchant_id, "seller_agent_id": seller_agent_id}
        if buyer_agent_id:
            params["buyer_agent_id"] = buyer_agent_id
        resp = _send_sync(self._http, "GET", f"{self._PREFIX}/protocol-adapters", params=params)
        return resp.json()

    def protocol_adapter(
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
        resp = _send_sync(self._http, "GET",
            f"{self._PREFIX}/protocol-adapters/{_encode_segment(surface, 'surface')}",
            params=params,
        )
        return resp.json()

    def bridge_surfaces(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", f"{self._PREFIX}/bridges/surfaces")
        return resp.json()

    def verify_mandate_capability(self, data: dict[str, Any]) -> dict[str, Any]:
        """Verify provider-owned mandate capability without executing payment."""
        resp = _send_sync(
            self._http,
            "POST",
            f"{self._PREFIX}/providers/plural-pine/mandate-capability/verify",
            json=data,
        )
        return resp.json()

    def prepare_purchase(self, data: dict[str, Any]) -> dict[str, Any]:
        """Prepare a non-executing purchase handoff."""
        resp = _send_sync(self._http, "POST", f"{self._PREFIX}/purchase/prepare", json=data)
        return resp.json()

    def offline_pos_readiness(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", f"{self._PREFIX}/pos/offline/readiness")
        return resp.json()

    def create_offline_pos_handoff(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST", f"{self._PREFIX}/pos/offline/handoffs", json=data)
        return resp.json()

    def confirm_offline_pos_handoff(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST", f"{self._PREFIX}/pos/offline/confirmations", json=data)
        return resp.json()

    def simulate_offline_pos_confirmation(self, data: dict[str, Any]) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST", f"{self._PREFIX}/pos/offline/simulator/confirm", json=data)
        return resp.json()


class _MediaResource:
    """Tenant-isolated MediaVault operations (``/api/v1/media``)."""

    def __init__(self, http: httpx.Client):
        self._http = http

    def upload(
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
        resp = _send_sync(self._http, "POST",
            "/api/v1/media/uploads",
            files={"file": (filename, content, mime_type)},
            data=data,
        )
        return resp.json()

    def get(self, asset_id: str, *, company_id: str | None = None) -> dict[str, Any]:
        params = {"company_id": company_id} if company_id else None
        resp = _send_sync(self._http, "GET",
            f"/api/v1/media/{_encode_segment(asset_id, 'asset_id')}",
            params=params,
        )
        return resp.json()

    def download(
        self,
        asset_id: str,
        *,
        disposition: str = "attachment",
        company_id: str | None = None,
    ) -> bytes:
        params: dict[str, Any] = {"disposition": disposition}
        if company_id:
            params["company_id"] = company_id
        resp = _send_sync(self._http, "GET",
            f"/api/v1/media/{_encode_segment(asset_id, 'asset_id')}/content",
            params=params,
        )
        return resp.content

    def delete(self, asset_id: str, *, company_id: str | None = None) -> dict[str, Any]:
        params = {"company_id": company_id} if company_id else None
        resp = _send_sync(self._http, "DELETE",
            f"/api/v1/media/{_encode_segment(asset_id, 'asset_id')}",
            params=params,
        )
        return _json_or_empty(resp)


class _ChatResource:
    """Multimedia Chat Workspace threads and queries (``/api/v1/chat``)."""

    def __init__(self, http: httpx.Client, runs: _RunsResource | None = None):
        self._http = http
        self._runs = runs or _RunsResource(http)

    def query(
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
        resp = _send_sync(self._http, "POST", "/api/v1/chat/query", json=payload, headers=headers)
        body = resp.json()
        if resp.status_code == 202 and should_wait_for_202(prefer_async=prefer_async, wait=wait):
            run_id = str(body.get("run_id") or "")
            if run_id:
                final_run = self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return unwrap_completed_run(final_run)
        return body

    def history(self, *, company_id: str = "", agent_id: str = "") -> dict[str, Any]:
        params: dict[str, str] = {}
        if company_id:
            params["company_id"] = company_id
        if agent_id:
            params["agent_id"] = agent_id
        resp = _send_sync(self._http, "GET", "/api/v1/chat/history", params=params or None)
        return resp.json()

    def status(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", "/api/v1/chat/status")
        return resp.json()

    def list_threads(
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
        resp = _send_sync(self._http, "GET", "/api/v1/chat/threads", params=params)
        return resp.json()

    def create_thread(
        self,
        *,
        company_id: str = "",
        agent_id: str = "",
        title: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"company_id": company_id, "agent_id": agent_id}
        if title is not None:
            payload["title"] = title
        resp = _send_sync(self._http, "POST", "/api/v1/chat/threads", json=payload)
        return resp.json()

    def get_thread(self, thread_id: str, *, limit: int = 100) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            f"/api/v1/chat/threads/{_encode_segment(thread_id, 'thread_id')}",
            params={"limit": limit},
        )
        return resp.json()

    def update_thread(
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
        resp = _send_sync(self._http, "PATCH",
            f"/api/v1/chat/threads/{_encode_segment(thread_id, 'thread_id')}",
            json=payload,
        )
        return resp.json()

    def delete_thread(self, thread_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "DELETE",
            f"/api/v1/chat/threads/{_encode_segment(thread_id, 'thread_id')}"
        )
        return _json_or_empty(resp)

    def stream_message(
        self,
        thread_id: str,
        *,
        query: str,
        company_id: str = "",
        agent_id: str = "",
        attachments: list[str] | None = None,
        content_blocks: list[dict[str, Any]] | None = None,
        parent_message_id: str | None = None,
    ) -> Iterator[StreamEvent]:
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
        with self._http.stream(
            "POST",
            f"/api/v1/chat/threads/{_encode_segment(thread_id, 'thread_id')}/messages:stream",
            json=payload,
            headers={"Accept": "text/event-stream"},
        ) as resp:
            raise_for_status_stream(resp)
            for line in resp.iter_lines():
                ev = parser.feed_line(line)
                if ev is not None:
                    yield ev
            trailing = parser.flush()
            if trailing is not None:
                yield trailing


class _MemoryResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def policy(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", "/api/v1/memory/policy")
        return resp.json()

    def recall(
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
        resp = _send_sync(self._http, "GET", "/api/v1/memory", params=params)
        return resp.json()

    def remember(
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
        resp = _send_sync(self._http, "POST", "/api/v1/memory", json=payload)
        return resp.json()

    def erase(self, subject: str, *, agent_id: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"subject": subject}
        if agent_id:
            params["agent_id"] = agent_id
        resp = _send_sync(self._http, "DELETE", "/api/v1/memory", params=params)
        return _json_or_empty(resp)

    def prune(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST", "/api/v1/memory/prune")
        return resp.json()


class _EvalsResource:
    def __init__(self, http: httpx.Client, runs: _RunsResource | None = None):
        self._http = http
        self._runs = runs or _RunsResource(http)

    def summary(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", "/api/v1/evals")
        return resp.json()

    def list_datasets(self, *, include_archived: bool = False) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            "/api/v1/eval-datasets",
            params={"include_archived": include_archived},
        )
        return resp.json()

    def create_dataset(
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
        resp = _send_sync(self._http, "POST", "/api/v1/eval-datasets", json=payload)
        return resp.json()

    def get_dataset(self, dataset_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            f"/api/v1/eval-datasets/{_encode_segment(dataset_id, 'dataset_id')}"
        )
        return resp.json()

    def add_dataset_version(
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
        resp = _send_sync(self._http, "POST",
            f"/api/v1/eval-datasets/{_encode_segment(dataset_id, 'dataset_id')}/versions",
            json=payload,
        )
        return resp.json()

    def archive_dataset(self, dataset_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "DELETE",
            f"/api/v1/eval-datasets/{_encode_segment(dataset_id, 'dataset_id')}"
        )
        return _json_or_empty(resp)

    def run_dataset(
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
        resp = _send_sync(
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
                final_run = self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return unwrap_completed_run(final_run)
        return body

    def list_runs(self, dataset_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            f"/api/v1/eval-datasets/{_encode_segment(dataset_id, 'dataset_id')}/runs"
        )
        return resp.json()

    def compare_models(
        self, dataset_id: str, *, version: int | None = None
    ) -> dict[str, Any]:
        params = {"version": version} if version is not None else None
        resp = _send_sync(self._http, "GET",
            f"/api/v1/eval-datasets/{_encode_segment(dataset_id, 'dataset_id')}/compare",
            params=params,
        )
        return resp.json()

    def get_run(self, run_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            f"/api/v1/eval-runs/{_encode_segment(run_id, 'run_id')}"
        )
        return resp.json()


class _GuardrailsResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def status(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", "/api/v1/guardrails/status")
        return resp.json()

    def list_rules(self, *, include_disabled: bool = False) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            "/api/v1/guardrails/rules",
            params={"include_disabled": include_disabled},
        )
        return resp.json()

    def evaluate(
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
        resp = _send_sync(self._http, "POST", "/api/v1/guardrails/evaluate", json=payload)
        return resp.json()

    def check(
        self,
        text: str,
        *,
        stage: str | None = None,
        direction: str = "input",
        agent_id: str | None = None,
        use_case: str | None = None,
        risk_tier: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate guardrails for text (alias for :meth:`evaluate`)."""
        return self.evaluate(
            text,
            stage=stage or direction,
            agent_id=agent_id,
            use_case=use_case,
            risk_tier=risk_tier,
        )

    def content_safety_check(
        self, text: str, *, config: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"text": text}
        if config is not None:
            payload["config"] = config
        resp = _send_sync(self._http, "POST", "/api/v1/content-safety/check", json=payload)
        return resp.json()


class _ApprovalsResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def list(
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
        resp = _send_sync(self._http, "GET", "/api/v1/approvals", params=params)
        return resp.json()

    def list_pending(
        self,
        *,
        domain: str | None = None,
        priority: str | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> dict[str, Any]:
        return self.list(
            status="pending",
            domain=domain,
            priority=priority,
            page=page,
            per_page=per_page,
        )

    def decide(
        self,
        hitl_id: str,
        *,
        decision: str,
        notes: str = "",
    ) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST",
            f"/api/v1/approvals/{_encode_segment(hitl_id, 'hitl_id')}/decide",
            json={"decision": decision, "notes": notes},
        )
        return resp.json()


class _ToolRegistryResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def list(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", "/api/v1/tools/registry")
        return resp.json()

    def register(self, registration: dict[str, Any]) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST", "/api/v1/tools/registry", json=registration)
        return resp.json()

    def check(self, name: str, params: dict[str, Any]) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST",
            "/api/v1/tools/registry/check",
            params={"name": name},
            json={"params": params},
        )
        return resp.json()

    def upsert_http_tool(self, name: str, config: dict[str, Any]) -> dict[str, Any]:
        resp = _send_sync(self._http, "PUT",
            f"/api/v1/tools/registry-http/{_encode_segment(name, 'name')}",
            json=config,
        )
        return resp.json()

    def get_http_tool(self, name: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            f"/api/v1/tools/registry-http/{_encode_segment(name, 'name')}"
        )
        return resp.json()

    def invoke_http_tool(self, name: str, params: dict[str, Any]) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST",
            f"/api/v1/tools/registry-http/{_encode_segment(name, 'name')}/invoke",
            json={"params": params},
        )
        return resp.json()

    def import_openapi(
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
        resp = _send_sync(self._http, "POST", "/api/v1/tools/registry-openapi/import", json=payload)
        return resp.json()


class _SpendResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def status(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", "/api/v1/spend/status")
        return resp.json()

    def coverage(
        self,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
    ) -> dict[str, Any]:
        start_str, end_str = _default_date_window(start, end)
        resp = _send_sync(self._http, "GET",
            "/api/v1/spend/coverage",
            params={"start": start_str, "end": end_str},
        )
        return resp.json()

    def rollups(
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
        params: dict[str, Any] = {"start": start_str, "end": end_str, "group_by": group_by}
        if provider:
            params["provider"] = provider
        if usage_type:
            params["usage_type"] = usage_type
        if org_node_id:
            params["org_node_id"] = org_node_id
        resp = _send_sync(self._http, "GET", "/api/v1/spend/rollups", params=params)
        return resp.json()

    def gate(self, period: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", "/api/v1/spend/gate", params={"period": period})
        return resp.json()


class _AgentTeamsResource:
    def __init__(self, http: httpx.Client):
        self._http = http

    def list(self, *, domain: str | None = None) -> dict[str, Any]:
        params = {"domain": domain} if domain else None
        resp = _send_sync(self._http, "GET", "/api/v1/agent-teams", params=params)
        return resp.json()

    def get(self, team_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            f"/api/v1/agent-teams/{_encode_segment(team_id, 'team_id')}"
        )
        return resp.json()

    def create(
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
        resp = _send_sync(self._http, "POST", "/api/v1/agent-teams", json=payload)
        return resp.json()


class _TracesResource:
    """Encrypted diagnostic Trace Vault (``/api/v1/traces/vault``)."""

    def __init__(self, http: httpx.Client):
        self._http = http

    def store(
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
        resp = _send_sync(self._http, "POST", "/api/v1/traces/vault", json=body)
        return resp.json()

    def get(self, run_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET",
            f"/api/v1/traces/vault/{_encode_segment(run_id, 'run_id')}"
        )
        return resp.json()

    def delete(self, run_id: str) -> dict[str, Any]:
        resp = _send_sync(self._http, "DELETE",
            f"/api/v1/traces/vault/{_encode_segment(run_id, 'run_id')}"
        )
        return _json_or_empty(resp)

