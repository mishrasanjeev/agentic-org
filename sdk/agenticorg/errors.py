# SPDX-License-Identifier: Apache-2.0
"""Typed error hierarchy and W3C SSE StreamEvent for the AgenticOrg Python SDK."""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx


class AgenticOrgError(Exception):
    """Base exception for all errors raised by the AgenticOrg SDK."""


class APIError(AgenticOrgError, httpx.HTTPStatusError):
    """HTTP error returned by the AgenticOrg API.

    Subclasses both :class:`AgenticOrgError` and :class:`httpx.HTTPStatusError`
    so existing callers catching ``httpx.HTTPStatusError`` continue working
    unchanged while new callers can catch typed SDK exceptions.
    """

    def __init__(
        self,
        message: str,
        *,
        request: httpx.Request,
        response: httpx.Response,
        code: str | None = None,
        body: Any = None,
        retry_after: float | None = None,
        request_id: str | None = None,
    ) -> None:
        httpx.HTTPStatusError.__init__(self, message, request=request, response=response)
        self.status_code: int = response.status_code
        self.code: str | None = code
        self.body: Any = body
        self.retry_after: float | None = retry_after
        self.request_id: str | None = request_id


class AuthenticationError(APIError):
    """Raised on HTTP 401 Unauthorized responses."""


class PermissionDeniedError(APIError):
    """Raised on HTTP 403 Forbidden responses."""


class NotFoundError(APIError):
    """Raised on HTTP 404 Not Found responses."""


class ValidationError(APIError):
    """Raised on HTTP 400 Bad Request or 422 Unprocessable Entity responses."""


class RateLimitError(APIError):
    """Raised on HTTP 429 Too Many Requests responses."""


class ServerError(APIError):
    """Raised on HTTP 5xx server error responses."""


class AgenticOrgTimeoutError(AgenticOrgError, httpx.TimeoutException):
    """Raised when an HTTP request or durable-run wait exceeds its timeout."""

    def __init__(self, message: str, *, request: httpx.Request | None = None) -> None:
        httpx.TimeoutException.__init__(self, message, request=request)


class StreamEvent(dict[str, Any]):
    """W3C Server-Sent Event frame that also behaves as a payload ``dict``.

    Backwards-compatible with callers that index payload keys directly
    (``event["delta"]``, ``event.get("status")``), while exposing standard
    SSE metadata attributes:

    - ``event.event``: W3C ``event:`` name (default ``"message"``)
    - ``event.id``: W3C ``id:`` cursor for ``Last-Event-ID`` replay (or ``None``)
    - ``event.data``: parsed JSON payload dictionary
    """

    event: str
    id: str | None
    data: dict[str, Any]

    def __init__(
        self,
        data: dict[str, Any],
        *,
        event: str = "message",
        event_id: str | None = None,
    ) -> None:
        super().__init__(data)
        self.event = event
        self.id = event_id
        self.data = dict(data)


def parse_retry_after(header_value: str | None) -> float | None:
    """Parse an HTTP ``Retry-After`` header (delta-seconds or IMF-fixdate)."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        delta = (target - datetime.now(UTC)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


def _extract_error_details(response: httpx.Response) -> tuple[str, str | None, Any]:
    body: Any = None
    code: str | None = None
    detail_text = ""
    try:
        body = response.json()
    except (ValueError, UnicodeDecodeError, httpx.HTTPError, RuntimeError):
        try:
            body = response.text
        except (httpx.HTTPError, UnicodeDecodeError, RuntimeError):
            body = None

    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            raw_code = err.get("code") or err.get("reason_code") or err.get("reason")
            code = str(raw_code) if raw_code else None
            detail_text = str(err.get("message") or err.get("detail") or err.get("reason") or "")
        elif isinstance(err, str):
            code = err
            detail_text = str(body.get("message") or err)
        if not detail_text:
            detail = body.get("detail")
            if isinstance(detail, dict):
                raw_code = detail.get("reason_code") or detail.get("code") or detail.get("error")
                code = code or (str(raw_code) if raw_code else None)
                detail_text = str(detail.get("message") or detail.get("detail") or detail)
            elif detail is not None:
                detail_text = str(detail)
    elif isinstance(body, str) and body.strip():
        detail_text = body.strip()[:300]

    summary = f"HTTP {response.status_code}"
    if detail_text:
        summary = f"{summary}: {detail_text}"
    return summary, code, body


def raise_for_status_stream(response: httpx.Response) -> None:
    """Read error body on a sync streaming response before raising a typed APIError."""
    if response.is_error:
        response.read()
        raise_for_status(response)


async def araise_for_status_stream(response: httpx.Response) -> None:
    """Read error body on an async streaming response before raising a typed APIError."""
    if response.is_error:
        await response.aread()
        raise_for_status(response)


def raise_for_status(response: httpx.Response) -> None:
    """Raise a typed :class:`APIError` subclass if ``response`` is non-2xx."""
    if not response.is_error:
        return
    message, code, body = _extract_error_details(response)
    retry_after = parse_retry_after(response.headers.get("retry-after"))
    request_id = response.headers.get("x-request-id") or response.headers.get("x-correlation-id")
    status = response.status_code

    exc_cls: type[APIError]
    if status == 401:
        exc_cls = AuthenticationError
    elif status == 403:
        exc_cls = PermissionDeniedError
    elif status == 404:
        exc_cls = NotFoundError
    elif status in (400, 422):
        exc_cls = ValidationError
    elif status == 429:
        exc_cls = RateLimitError
    elif status >= 500:
        exc_cls = ServerError
    else:
        exc_cls = APIError

    raise exc_cls(
        message,
        request=response.request,
        response=response,
        code=code,
        body=body,
        retry_after=retry_after,
        request_id=request_id,
    )
