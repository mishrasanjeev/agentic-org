# SPDX-License-Identifier: Apache-2.0
"""v0.6.0 sync & async SDK resources: runs, companies, idp, audit,
operator_overrides, webhooks, and prompt_templates.
"""

from __future__ import annotations

import asyncio
import mimetypes
import re
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

try:
    from ._transport import (
        TERMINAL_RUN_STATUSES,
        SSEParser,
        build_hybrid_headers,
        request_async,
        request_sync,
        should_wait_for_202,
        unwrap_completed_run,
    )
    from .errors import AgenticOrgTimeoutError, StreamEvent, araise_for_status_stream, raise_for_status_stream
except ImportError:  # pragma: no cover - standalone module loading fallback
    from agenticorg._transport import (
        TERMINAL_RUN_STATUSES,
        SSEParser,
        build_hybrid_headers,
        request_async,
        request_sync,
        should_wait_for_202,
        unwrap_completed_run,
    )
    from agenticorg.errors import AgenticOrgTimeoutError, StreamEvent, araise_for_status_stream, raise_for_status_stream

_FORBIDDEN_SEGMENT_CHARS = re.compile(r"[/\\?#\x00-\x1f\x7f]")


def _encode_segment(value: str, label: str) -> str:
    if not value or value in {".", ".."} or _FORBIDDEN_SEGMENT_CHARS.search(value):
        raise ValueError(f"Invalid {label}: must be a single non-empty path segment")
    return quote(value, safe="")


def _json_or_empty(resp: httpx.Response) -> Any:
    if resp.status_code == 204 or not resp.content or not resp.content.strip():
        return {}
    return resp.json()


def _retries_for(http: httpx.Client | httpx.AsyncClient) -> tuple[int, float]:
    max_retries = int(getattr(http, "_ao_max_retries", 2))
    base_delay = float(getattr(http, "_ao_retry_base_delay", 0.5))
    return max_retries, base_delay


def _send_sync(http: httpx.Client, method: str, url: str, **kwargs: Any) -> httpx.Response:
    max_retries, base_delay = _retries_for(http)
    return request_sync(http, method, url, max_retries=max_retries, retry_base_delay=base_delay, **kwargs)


async def _send_async(http: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> httpx.Response:
    max_retries, base_delay = _retries_for(http)
    return await request_async(http, method, url, max_retries=max_retries, retry_base_delay=base_delay, **kwargs)


# ---------------------------------------------------------------------------
# Sync Resources
# ---------------------------------------------------------------------------


class _RunsResource:
    """Durable hybrid run status, replayable SSE stream, cancellation, and wait."""

    def __init__(self, http: httpx.Client) -> None:
        self._http = http

    def get(self, run_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(run_id, "run_id")
        resp = _send_sync(self._http, "GET", f"/api/v1/runs/{safe_id}")
        return resp.json()

    def stream(
        self,
        run_id: str,
        *,
        last_event_id: str | None = None,
        after: str | None = None,
    ) -> Iterator[StreamEvent]:
        safe_id = _encode_segment(run_id, "run_id")
        params: dict[str, str] = {}
        if after:
            params["after"] = after
        headers: dict[str, str] = {"Accept": "text/event-stream"}
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        parser = SSEParser()
        with self._http.stream(
            "GET",
            f"/api/v1/runs/{safe_id}/stream",
            params=params or None,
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

    def cancel(self, run_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(run_id, "run_id")
        resp = _send_sync(self._http, "POST", f"/api/v1/runs/{safe_id}/cancel")
        return resp.json()

    def wait(
        self,
        run_id: str,
        *,
        timeout: float = 300.0,
        poll_interval: float = 1.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.0, timeout)
        interval = max(0.05, poll_interval)
        while True:
            state = self.get(run_id)
            if str(state.get("status") or "") in TERMINAL_RUN_STATUSES:
                return state
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgenticOrgTimeoutError(
                    f"Timed out waiting for durable run {run_id!r} after {timeout:.1f}s "
                    f"(last status: {state.get('status')!r})"
                )
            time.sleep(min(interval, remaining))


class _CompaniesResource:
    """Tenant company management (``/api/v1/companies``)."""

    def __init__(self, http: httpx.Client) -> None:
        self._http = http

    def list(
        self,
        *,
        page: int = 1,
        per_page: int = 20,
        industry: str | None = None,
        is_active: bool | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if industry is not None:
            params["industry"] = industry
        if is_active is not None:
            params["is_active"] = is_active
        if search is not None:
            params["search"] = search
        resp = _send_sync(self._http, "GET", "/api/v1/companies", params=params)
        return resp.json()

    def get(self, company_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(company_id, "company_id")
        resp = _send_sync(self._http, "GET", f"/api/v1/companies/{safe_id}")
        return resp.json()

    def create(self, *, name: str, pan: str, **extra: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": name, "pan": pan, **extra}
        resp = _send_sync(self._http, "POST", "/api/v1/companies", json=payload)
        return resp.json()

    def update(self, company_id: str, **fields: Any) -> dict[str, Any]:
        safe_id = _encode_segment(company_id, "company_id")
        resp = _send_sync(self._http, "PATCH", f"/api/v1/companies/{safe_id}", json=fields)
        return resp.json()

    def delete(self, company_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(company_id, "company_id")
        resp = _send_sync(self._http, "DELETE", f"/api/v1/companies/{safe_id}")
        return _json_or_empty(resp)


class _IDPResource:
    """Intelligent Document Processing (``/api/v1/idp``) with Wave 4 hybrid 202 support."""

    def __init__(self, http: httpx.Client, runs: _RunsResource) -> None:
        self._http = http
        self._runs = runs

    def analyse(
        self,
        file_path: str,
        *,
        ocr: bool = True,
        with_words: bool = False,
        store: bool = False,
        content_type: str | None = None,
        prefer_async: bool = False,
        wait: bool | None = None,
        wait_timeout: float = 300.0,
        poll_interval: float = 1.0,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        path = Path(file_path)
        guessed = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        raw_bytes = path.read_bytes()
        headers = build_hybrid_headers(prefer_async=prefer_async, idempotency_key=idempotency_key)
        resp = _send_sync(
            self._http,
            "POST",
            "/api/v1/idp/analyse",
            params={"ocr": ocr, "with_words": with_words, "store": store},
            files={"file": (path.name, raw_bytes, guessed)},
            headers=headers,
        )
        payload = resp.json()
        if resp.status_code == 202 and should_wait_for_202(prefer_async=prefer_async, wait=wait):
            run_id = str(payload.get("run_id") or "")
            if run_id:
                final_run = self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return unwrap_completed_run(final_run)
        return payload

    def document_types(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", "/api/v1/idp/document-types")
        return resp.json()

    def documents(self, *, status: str | None = None, limit: int = 50) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if status is not None:
            params["status"] = status
        resp = _send_sync(self._http, "GET", "/api/v1/idp/documents", params=params)
        return resp.json()

    def get_document(self, document_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(document_id, "document_id")
        resp = _send_sync(self._http, "GET", f"/api/v1/idp/documents/{safe_id}")
        return resp.json()

    def classify_text(self, text: str, **extra: Any) -> dict[str, Any]:
        resp = _send_sync(self._http, "POST", "/api/v1/idp/classify-text", json={"text": text, **extra})
        return resp.json()


class _AuditResource:
    """Tenant audit trail, hash chain verification, and grant enforcement logs (``/api/v1/audit``)."""

    def __init__(self, http: httpx.Client) -> None:
        self._http = http

    def list(
        self,
        *,
        event_type: str | None = None,
        agent_id: str | None = None,
        company_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if event_type is not None:
            params["event_type"] = event_type
        if agent_id is not None:
            params["agent_id"] = agent_id
        if company_id is not None:
            params["company_id"] = company_id
        if date_from is not None:
            params["date_from"] = date_from
        if date_to is not None:
            params["date_to"] = date_to
        resp = _send_sync(self._http, "GET", "/api/v1/audit", params=params)
        return resp.json()

    def chain(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", "/api/v1/audit/chain")
        return resp.json()

    def verify_chain(
        self,
        *,
        from_seq: int | None = None,
        limit: int | None = None,
        expected_seq: int | None = None,
        expected_hash: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if from_seq is not None:
            params["from_seq"] = from_seq
        if limit is not None:
            params["limit"] = limit
        if expected_seq is not None:
            params["expected_seq"] = expected_seq
        if expected_hash is not None:
            params["expected_hash"] = expected_hash
        resp = _send_sync(self._http, "GET", "/api/v1/audit/chain/verify", params=params or None)
        return resp.json()

    def enforce(
        self,
        *,
        result: str | None = None,
        agent_id: str | None = None,
        connector: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if result is not None:
            params["result"] = result
        if agent_id is not None:
            params["agent_id"] = agent_id
        if connector is not None:
            params["connector"] = connector
        if date_from is not None:
            params["date_from"] = date_from
        if date_to is not None:
            params["date_to"] = date_to
        resp = _send_sync(self._http, "GET", "/api/v1/audit/enforce", params=params)
        return resp.json()


class _OperatorOverridesResource:
    """Operator overrides for emergency pause/throttle governance (``/api/v1/operator-overrides``)."""

    def __init__(self, http: httpx.Client) -> None:
        self._http = http

    def list(self, *, include_released: bool = False) -> dict[str, Any]:
        resp = _send_sync(
            self._http,
            "GET",
            "/api/v1/operator-overrides",
            params={"include_released": include_released},
        )
        return resp.json()

    def status(self) -> dict[str, Any]:
        resp = _send_sync(self._http, "GET", "/api/v1/operator-overrides/status")
        return resp.json()

    def create(
        self,
        *,
        target_kind: str,
        reason: str,
        target_id: str | None = None,
        mode: str | None = None,
        limit_per_minute: int | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"target_kind": target_kind, "reason": reason}
        if target_id is not None:
            payload["target_id"] = target_id
        if mode is not None:
            payload["mode"] = mode
        if limit_per_minute is not None:
            payload["limit_per_minute"] = limit_per_minute
        if expires_at is not None:
            payload["expires_at"] = expires_at
        resp = _send_sync(self._http, "POST", "/api/v1/operator-overrides", json=payload)
        return resp.json()

    def release(self, override_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(override_id, "override_id")
        resp = _send_sync(self._http, "POST", f"/api/v1/operator-overrides/{safe_id}/release")
        return resp.json()


class _WebhooksResource:
    """Configured inbound webhook receivers (``/api/v1/webhooks``)."""

    def __init__(self, http: httpx.Client) -> None:
        self._http = http

    def list(self) -> Any:
        resp = _send_sync(self._http, "GET", "/api/v1/webhooks")
        return resp.json()


class _PromptTemplatesResource:
    """Versioned prompt templates, history, rendering, and rollback (``/api/v1/prompt-templates``)."""

    def __init__(self, http: httpx.Client) -> None:
        self._http = http

    def list(self, *, agent_type: str | None = None, domain: str | None = None) -> Any:
        params: dict[str, str] = {}
        if agent_type is not None:
            params["agent_type"] = agent_type
        if domain is not None:
            params["domain"] = domain
        resp = _send_sync(self._http, "GET", "/api/v1/prompt-templates", params=params or None)
        return resp.json()

    def get(self, template_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(template_id, "template_id")
        resp = _send_sync(self._http, "GET", f"/api/v1/prompt-templates/{safe_id}")
        return resp.json()

    def create(
        self,
        *,
        name: str,
        agent_type: str,
        domain: str,
        template_text: str,
        variables: Sequence[str] | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": name,
            "agent_type": agent_type,
            "domain": domain,
            "template_text": template_text,
        }
        if variables is not None:
            payload["variables"] = list(variables)
        if description is not None:
            payload["description"] = description
        resp = _send_sync(self._http, "POST", "/api/v1/prompt-templates", json=payload)
        return resp.json()

    def update(
        self,
        template_id: str,
        *,
        name: str | None = None,
        template_text: str | None = None,
        variables: Sequence[str] | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        safe_id = _encode_segment(template_id, "template_id")
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if template_text is not None:
            payload["template_text"] = template_text
        if variables is not None:
            payload["variables"] = list(variables)
        if description is not None:
            payload["description"] = description
        resp = _send_sync(self._http, "PUT", f"/api/v1/prompt-templates/{safe_id}", json=payload)
        return resp.json()

    def delete(self, template_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(template_id, "template_id")
        resp = _send_sync(self._http, "DELETE", f"/api/v1/prompt-templates/{safe_id}")
        return _json_or_empty(resp)

    def history(self, template_id: str, *, limit: int = 20) -> Any:
        safe_id = _encode_segment(template_id, "template_id")
        resp = _send_sync(self._http, "GET", f"/api/v1/prompt-templates/{safe_id}/history", params={"limit": limit})
        return resp.json()

    def render(self, template_id: str, values: dict[str, Any] | None = None) -> dict[str, Any]:
        safe_id = _encode_segment(template_id, "template_id")
        resp = _send_sync(
            self._http,
            "POST",
            f"/api/v1/prompt-templates/{safe_id}/render",
            json={"values": values or {}},
        )
        return resp.json()

    def rollback(self, template_id: str, *, history_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(template_id, "template_id")
        resp = _send_sync(
            self._http,
            "POST",
            f"/api/v1/prompt-templates/{safe_id}/rollback",
            params={"history_id": history_id},
        )
        return resp.json()


# ---------------------------------------------------------------------------
# Async Resources
# ---------------------------------------------------------------------------


class _AsyncRunsResource:
    """Async durable hybrid run status, replayable SSE stream, cancellation, and wait."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def get(self, run_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(run_id, "run_id")
        resp = await _send_async(self._http, "GET", f"/api/v1/runs/{safe_id}")
        return resp.json()

    async def stream(
        self,
        run_id: str,
        *,
        last_event_id: str | None = None,
        after: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        safe_id = _encode_segment(run_id, "run_id")
        params: dict[str, str] = {}
        if after:
            params["after"] = after
        headers: dict[str, str] = {"Accept": "text/event-stream"}
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        parser = SSEParser()
        async with self._http.stream(
            "GET",
            f"/api/v1/runs/{safe_id}/stream",
            params=params or None,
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

    async def cancel(self, run_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(run_id, "run_id")
        resp = await _send_async(self._http, "POST", f"/api/v1/runs/{safe_id}/cancel")
        return resp.json()

    async def wait(
        self,
        run_id: str,
        *,
        timeout: float = 300.0,
        poll_interval: float = 1.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.0, timeout)
        interval = max(0.05, poll_interval)
        while True:
            state = await self.get(run_id)
            if str(state.get("status") or "") in TERMINAL_RUN_STATUSES:
                return state
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgenticOrgTimeoutError(
                    f"Timed out waiting for durable run {run_id!r} after {timeout:.1f}s "
                    f"(last status: {state.get('status')!r})"
                )
            await asyncio.sleep(min(interval, remaining))


class _AsyncCompaniesResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(
        self,
        *,
        page: int = 1,
        per_page: int = 20,
        industry: str | None = None,
        is_active: bool | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if industry is not None:
            params["industry"] = industry
        if is_active is not None:
            params["is_active"] = is_active
        if search is not None:
            params["search"] = search
        resp = await _send_async(self._http, "GET", "/api/v1/companies", params=params)
        return resp.json()

    async def get(self, company_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(company_id, "company_id")
        resp = await _send_async(self._http, "GET", f"/api/v1/companies/{safe_id}")
        return resp.json()

    async def create(self, *, name: str, pan: str, **extra: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": name, "pan": pan, **extra}
        resp = await _send_async(self._http, "POST", "/api/v1/companies", json=payload)
        return resp.json()

    async def update(self, company_id: str, **fields: Any) -> dict[str, Any]:
        safe_id = _encode_segment(company_id, "company_id")
        resp = await _send_async(self._http, "PATCH", f"/api/v1/companies/{safe_id}", json=fields)
        return resp.json()

    async def delete(self, company_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(company_id, "company_id")
        resp = await _send_async(self._http, "DELETE", f"/api/v1/companies/{safe_id}")
        return _json_or_empty(resp)


class _AsyncIDPResource:
    def __init__(self, http: httpx.AsyncClient, runs: _AsyncRunsResource) -> None:
        self._http = http
        self._runs = runs

    async def analyse(
        self,
        file_path: str,
        *,
        ocr: bool = True,
        with_words: bool = False,
        store: bool = False,
        content_type: str | None = None,
        prefer_async: bool = False,
        wait: bool | None = None,
        wait_timeout: float = 300.0,
        poll_interval: float = 1.0,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        path = Path(file_path)
        guessed = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        raw_bytes = await asyncio.to_thread(path.read_bytes)
        headers = build_hybrid_headers(prefer_async=prefer_async, idempotency_key=idempotency_key)
        resp = await _send_async(
            self._http,
            "POST",
            "/api/v1/idp/analyse",
            params={"ocr": ocr, "with_words": with_words, "store": store},
            files={"file": (path.name, raw_bytes, guessed)},
            headers=headers,
        )
        payload = resp.json()
        if resp.status_code == 202 and should_wait_for_202(prefer_async=prefer_async, wait=wait):
            run_id = str(payload.get("run_id") or "")
            if run_id:
                final_run = await self._runs.wait(run_id, timeout=wait_timeout, poll_interval=poll_interval)
                return unwrap_completed_run(final_run)
        return payload

    async def document_types(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/idp/document-types")
        return resp.json()

    async def documents(self, *, status: str | None = None, limit: int = 50) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if status is not None:
            params["status"] = status
        resp = await _send_async(self._http, "GET", "/api/v1/idp/documents", params=params)
        return resp.json()

    async def get_document(self, document_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(document_id, "document_id")
        resp = await _send_async(self._http, "GET", f"/api/v1/idp/documents/{safe_id}")
        return resp.json()

    async def classify_text(self, text: str, **extra: Any) -> dict[str, Any]:
        resp = await _send_async(self._http, "POST", "/api/v1/idp/classify-text", json={"text": text, **extra})
        return resp.json()


class _AsyncAuditResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(
        self,
        *,
        event_type: str | None = None,
        agent_id: str | None = None,
        company_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if event_type is not None:
            params["event_type"] = event_type
        if agent_id is not None:
            params["agent_id"] = agent_id
        if company_id is not None:
            params["company_id"] = company_id
        if date_from is not None:
            params["date_from"] = date_from
        if date_to is not None:
            params["date_to"] = date_to
        resp = await _send_async(self._http, "GET", "/api/v1/audit", params=params)
        return resp.json()

    async def chain(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/audit/chain")
        return resp.json()

    async def verify_chain(
        self,
        *,
        from_seq: int | None = None,
        limit: int | None = None,
        expected_seq: int | None = None,
        expected_hash: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if from_seq is not None:
            params["from_seq"] = from_seq
        if limit is not None:
            params["limit"] = limit
        if expected_seq is not None:
            params["expected_seq"] = expected_seq
        if expected_hash is not None:
            params["expected_hash"] = expected_hash
        resp = await _send_async(self._http, "GET", "/api/v1/audit/chain/verify", params=params or None)
        return resp.json()

    async def enforce(
        self,
        *,
        result: str | None = None,
        agent_id: str | None = None,
        connector: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if result is not None:
            params["result"] = result
        if agent_id is not None:
            params["agent_id"] = agent_id
        if connector is not None:
            params["connector"] = connector
        if date_from is not None:
            params["date_from"] = date_from
        if date_to is not None:
            params["date_to"] = date_to
        resp = await _send_async(self._http, "GET", "/api/v1/audit/enforce", params=params)
        return resp.json()


class _AsyncOperatorOverridesResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(self, *, include_released: bool = False) -> dict[str, Any]:
        resp = await _send_async(
            self._http,
            "GET",
            "/api/v1/operator-overrides",
            params={"include_released": include_released},
        )
        return resp.json()

    async def status(self) -> dict[str, Any]:
        resp = await _send_async(self._http, "GET", "/api/v1/operator-overrides/status")
        return resp.json()

    async def create(
        self,
        *,
        target_kind: str,
        reason: str,
        target_id: str | None = None,
        mode: str | None = None,
        limit_per_minute: int | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"target_kind": target_kind, "reason": reason}
        if target_id is not None:
            payload["target_id"] = target_id
        if mode is not None:
            payload["mode"] = mode
        if limit_per_minute is not None:
            payload["limit_per_minute"] = limit_per_minute
        if expires_at is not None:
            payload["expires_at"] = expires_at
        resp = await _send_async(self._http, "POST", "/api/v1/operator-overrides", json=payload)
        return resp.json()

    async def release(self, override_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(override_id, "override_id")
        resp = await _send_async(self._http, "POST", f"/api/v1/operator-overrides/{safe_id}/release")
        return resp.json()


class _AsyncWebhooksResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(self) -> Any:
        resp = await _send_async(self._http, "GET", "/api/v1/webhooks")
        return resp.json()


class _AsyncPromptTemplatesResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list(self, *, agent_type: str | None = None, domain: str | None = None) -> Any:
        params: dict[str, str] = {}
        if agent_type is not None:
            params["agent_type"] = agent_type
        if domain is not None:
            params["domain"] = domain
        resp = await _send_async(self._http, "GET", "/api/v1/prompt-templates", params=params or None)
        return resp.json()

    async def get(self, template_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(template_id, "template_id")
        resp = await _send_async(self._http, "GET", f"/api/v1/prompt-templates/{safe_id}")
        return resp.json()

    async def create(
        self,
        *,
        name: str,
        agent_type: str,
        domain: str,
        template_text: str,
        variables: Sequence[str] | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": name,
            "agent_type": agent_type,
            "domain": domain,
            "template_text": template_text,
        }
        if variables is not None:
            payload["variables"] = list(variables)
        if description is not None:
            payload["description"] = description
        resp = await _send_async(self._http, "POST", "/api/v1/prompt-templates", json=payload)
        return resp.json()

    async def update(
        self,
        template_id: str,
        *,
        name: str | None = None,
        template_text: str | None = None,
        variables: Sequence[str] | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        safe_id = _encode_segment(template_id, "template_id")
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if template_text is not None:
            payload["template_text"] = template_text
        if variables is not None:
            payload["variables"] = list(variables)
        if description is not None:
            payload["description"] = description
        resp = await _send_async(self._http, "PUT", f"/api/v1/prompt-templates/{safe_id}", json=payload)
        return resp.json()

    async def delete(self, template_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(template_id, "template_id")
        resp = await _send_async(self._http, "DELETE", f"/api/v1/prompt-templates/{safe_id}")
        return _json_or_empty(resp)

    async def history(self, template_id: str, *, limit: int = 20) -> Any:
        safe_id = _encode_segment(template_id, "template_id")
        resp = await _send_async(
            self._http,
            "GET",
            f"/api/v1/prompt-templates/{safe_id}/history",
            params={"limit": limit},
        )
        return resp.json()

    async def render(self, template_id: str, values: dict[str, Any] | None = None) -> dict[str, Any]:
        safe_id = _encode_segment(template_id, "template_id")
        resp = await _send_async(
            self._http,
            "POST",
            f"/api/v1/prompt-templates/{safe_id}/render",
            json={"values": values or {}},
        )
        return resp.json()

    async def rollback(self, template_id: str, *, history_id: str) -> dict[str, Any]:
        safe_id = _encode_segment(template_id, "template_id")
        resp = await _send_async(
            self._http,
            "POST",
            f"/api/v1/prompt-templates/{safe_id}/rollback",
            params={"history_id": history_id},
        )
        return resp.json()
