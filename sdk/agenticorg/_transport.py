# SPDX-License-Identifier: Apache-2.0
"""Retry/backoff transport helpers, W3C SSE parser, and Wave 4 hybrid-run helpers."""

from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from typing import Any

import httpx

try:
    from .errors import AgenticOrgTimeoutError, StreamEvent, parse_retry_after, raise_for_status
except ImportError:  # pragma: no cover - standalone module loading fallback
    from agenticorg.errors import AgenticOrgTimeoutError, StreamEvent, parse_retry_after, raise_for_status

TERMINAL_RUN_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled", "timed_out"})
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 502, 503, 504})
_IDEMPOTENT_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})
_MAX_RETRY_DELAY_SECONDS: float = 10.0


def is_uuid(value: str) -> bool:
    """Return True only when ``value`` is a canonical UUID string."""
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        return False
    return str(parsed) == value.lower()


def _has_idempotency_key(headers: dict[str, str] | None) -> bool:
    if not headers:
        return False
    for key, val in headers.items():
        if key.lower() == "idempotency-key" and str(val).strip():
            return True
    return False


def can_retry(method: str, headers: dict[str, str] | None = None) -> bool:
    """Only retry idempotent reads or mutations carrying an explicit Idempotency-Key."""
    return method.upper() in _IDEMPOTENT_METHODS or _has_idempotency_key(headers)


def compute_retry_delay(
    attempt: int,
    *,
    retry_after: float | None = None,
    base_delay: float = 0.5,
    max_delay: float = _MAX_RETRY_DELAY_SECONDS,
) -> float:
    if retry_after is not None:
        return min(max(0.0, retry_after), max_delay)
    backoff = min(max_delay, base_delay * (2**attempt))
    jitter = random.uniform(0.0, min(0.25, backoff * 0.25))
    return float(min(max_delay, backoff + jitter))


def build_hybrid_headers(
    *,
    prefer_async: bool = False,
    idempotency_key: str | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str] | None:
    headers: dict[str, str] = dict(extra or {})
    if prefer_async:
        headers["Prefer"] = "respond-async"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers or None


def should_wait_for_202(*, prefer_async: bool, wait: bool | None) -> bool:
    """Default to auto-waiting on 202 unless caller explicitly asked for prefer_async."""
    if wait is not None:
        return bool(wait)
    return not prefer_async


def unwrap_completed_run(run_payload: dict[str, Any]) -> dict[str, Any]:
    """Unwrap ``result`` from a completed ``GET /api/v1/runs/{run_id}`` payload."""
    if run_payload.get("status") == "completed" and isinstance(run_payload.get("result"), dict):
        unwrapped = dict(run_payload["result"])
        if "run_id" not in unwrapped and run_payload.get("run_id"):
            unwrapped["run_id"] = run_payload["run_id"]
        return unwrapped
    return run_payload


def request_sync(
    http: httpx.Client,
    method: str,
    url: str,
    *,
    max_retries: int = 2,
    retry_base_delay: float = 0.5,
    **kwargs: Any,
) -> httpx.Response:
    """Send a synchronous HTTP request with safe retries and typed SDK errors."""
    headers = kwargs.get("headers")
    retries = max(0, max_retries) if can_retry(method, headers) else 0
    attempt = 0
    while True:
        try:
            resp = http.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            if attempt < retries:
                time.sleep(compute_retry_delay(attempt, base_delay=retry_base_delay))
                attempt += 1
                continue
            raise AgenticOrgTimeoutError(str(exc), request=getattr(exc, "request", None)) from exc
        except httpx.TransportError:
            if attempt < retries:
                time.sleep(compute_retry_delay(attempt, base_delay=retry_base_delay))
                attempt += 1
                continue
            raise

        if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < retries:
            retry_after = parse_retry_after(resp.headers.get("retry-after"))
            resp.close()
            time.sleep(compute_retry_delay(attempt, retry_after=retry_after, base_delay=retry_base_delay))
            attempt += 1
            continue

        raise_for_status(resp)
        return resp


async def request_async(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_retries: int = 2,
    retry_base_delay: float = 0.5,
    **kwargs: Any,
) -> httpx.Response:
    """Send an async HTTP request with safe retries and typed SDK errors."""
    headers = kwargs.get("headers")
    retries = max(0, max_retries) if can_retry(method, headers) else 0
    attempt = 0
    while True:
        try:
            resp = await http.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            if attempt < retries:
                await asyncio.sleep(compute_retry_delay(attempt, base_delay=retry_base_delay))
                attempt += 1
                continue
            raise AgenticOrgTimeoutError(str(exc), request=getattr(exc, "request", None)) from exc
        except httpx.TransportError:
            if attempt < retries:
                await asyncio.sleep(compute_retry_delay(attempt, base_delay=retry_base_delay))
                attempt += 1
                continue
            raise

        if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < retries:
            retry_after = parse_retry_after(resp.headers.get("retry-after"))
            await resp.aclose()
            await asyncio.sleep(compute_retry_delay(attempt, retry_after=retry_after, base_delay=retry_base_delay))
            attempt += 1
            continue

        raise_for_status(resp)
        return resp


class SSEParser:
    """W3C Server-Sent Events parser preserving ``event:``, ``id:``, and multi-line ``data:``."""

    def __init__(self) -> None:
        self._event_name: str = "message"
        self._data_lines: list[str] = []
        self._last_event_id: str | None = None
        self._has_id_in_frame: bool = False

    @property
    def last_event_id(self) -> str | None:
        return self._last_event_id

    def feed_line(self, line: str) -> StreamEvent | None:
        clean = line.rstrip("\r\n")
        if clean == "":
            return self._dispatch()
        if clean.startswith(":"):
            return None
        field, sep, value = clean.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "event":
            self._event_name = value or "message"
        elif field == "data":
            self._data_lines.append(value)
        elif field == "id":
            if "\x00" not in value:
                self._last_event_id = value or None
                self._has_id_in_frame = True
        return None

    def flush(self) -> StreamEvent | None:
        return self._dispatch()

    def _dispatch(self) -> StreamEvent | None:
        if not self._data_lines:
            self._event_name = "message"
            self._has_id_in_frame = False
            return None
        raw = "\n".join(self._data_lines)
        event_name = self._event_name or "message"
        event_id = self._last_event_id if (self._has_id_in_frame or self._last_event_id is not None) else None
        self._data_lines = []
        self._event_name = "message"
        self._has_id_in_frame = False

        trimmed = raw.strip()
        if not trimmed or trimmed == "[DONE]":
            return None
        try:
            decoded = json.loads(trimmed)
            payload: dict[str, Any] = decoded if isinstance(decoded, dict) else {"data": decoded}
        except json.JSONDecodeError:
            payload = {"raw": trimmed}
        return StreamEvent(payload, event=event_name, event_id=event_id)
