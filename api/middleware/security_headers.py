# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Pure-ASGI middleware attaching baseline security response headers on API responses."""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_BASELINE_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
)
_HSTS_HEADER: tuple[bytes, bytes] = (
    b"strict-transport-security",
    b"max-age=31536000; includeSubDomains",
)


class SecurityHeadersMiddleware:
    """Attach baseline defensive HTTP headers without overwriting route-specific values."""

    def __init__(self, app: ASGIApp, *, enable_hsts: bool = False) -> None:
        self.app = app
        self._enable_hsts = enable_hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def _send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", []))
                existing = {name.lower() for name, _ in raw_headers}
                for name, value in _BASELINE_HEADERS:
                    if name not in existing:
                        raw_headers.append((name, value))
                if self._enable_hsts and _HSTS_HEADER[0] not in existing:
                    raw_headers.append(_HSTS_HEADER)
                message = {**message, "headers": raw_headers}
            await send(message)

        await self.app(scope, receive, _send_with_headers)
