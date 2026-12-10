"""Authenticated, durable live feed WebSocket."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

import bcrypt
import structlog
from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import select, update

from api.deps import get_current_tenant
from api.route_metadata import route_meta
from auth.grantex_middleware import (
    GrantexAuthError,
    _is_grantex_token,
    check_user_session_state,
    resolve_grantex_claims,
)
from auth.jwt import extract_scopes, extract_tenant_id, validate_token
from core.database import get_platform_session, get_tenant_session
from core.live_feed import (
    BrokerSubscription,
    get_feed_event_broker,
    get_feed_event_repository,
)
from core.models.api_key import APIKey

router = APIRouter()
logger = structlog.get_logger()
FEED_SOCKET_SEND_TIMEOUT_SECONDS = 2.0
FEED_SUBSCRIBE_TIMEOUT_SECONDS = 5.0
FEED_AUTH_REVALIDATE_SECONDS = 60.0

# Local socket registry only. PostgreSQL feed events and broker fanout are authoritative.
_connections: dict[str, set[WebSocket]] = {}  # enterprise-gate: process-local-ok reason=local-socket-registry-only
_subscriptions: dict[str, BrokerSubscription] = {}
_subscription_tasks: dict[str, asyncio.Task[BrokerSubscription]] = {}
_connections_lock = asyncio.Lock()


class WebSocketAuthError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _extract_token(websocket: WebSocket) -> str:
    token, _source = _extract_token_with_source(websocket)
    return token


def _extract_token_with_source(websocket: WebSocket) -> tuple[str, str]:
    """Align credential precedence with HTTP middleware: explicit Bearer beats ambient cookie."""
    authorization = websocket.headers.get("authorization", "")
    if authorization.startswith("Bearer "):
        bearer = authorization[7:].strip()
        if bearer:
            return bearer, "authorization"

    cookie_token = websocket.cookies.get("agenticorg_session") or ""
    if cookie_token:
        return cookie_token, "cookie"

    # Query-string credentials (``?token=`` / ``?access_token=`` /
    # ``?ws_ticket=``) are not honoured: they put session JWTs into proxy
    # and access logs. The UI (ui/src/lib/websocket.ts) connects same-origin
    # and relies on the HttpOnly cookie; no short-lived ticket issuer exists.
    return "", ""


def _validate_cookie_websocket_origin(websocket: WebSocket) -> None:
    """Prevent cross-site WebSocket hijacking (CSWSH) on cookie-authenticated handshakes."""
    origin = (websocket.headers.get("origin") or "").strip()
    if not origin:
        return
    from urllib.parse import urlparse

    from core.config import settings

    parsed_origin = urlparse(origin)
    origin_host = (parsed_origin.netloc or "").lower()
    request_host = (
        websocket.headers.get("x-forwarded-host") or websocket.headers.get("host") or ""
        if getattr(settings, "trust_proxy_headers", False)
        else websocket.headers.get("host") or ""
    ).split(",")[0].strip().lower()
    if origin_host and request_host and origin_host == request_host:
        return

    if getattr(settings, "env", "development") == "development":
        return

    raw_allowed = getattr(settings, "cors_allowed_origins", "") or ""
    allowed_origins = (
        {o.strip().rstrip("/").lower() for o in raw_allowed.split(",") if o.strip()}
        if raw_allowed
        else {"https://agenticorg.ai", "https://app.agenticorg.ai", "https://www.agenticorg.ai"}
    )
    if origin.rstrip("/").lower() not in allowed_origins:
        raise WebSocketAuthError("invalid_origin", "Cross-origin WebSocket connection rejected")


async def _claims_from_api_key(token: str) -> dict[str, Any]:
    prefix = f"ao_sk_{token[6:12]}"
    # Pre-auth prefix lookup (api_keys pre-auth policy): platform context.
    async with get_platform_session() as session:
        result = await session.execute(
            select(APIKey).where(
                APIKey.prefix == prefix,
                APIKey.status == "active",
            )
        )
        candidates = result.scalars().all()

    def _match() -> APIKey | None:
        # bcrypt is CPU-bound: keep it off the event loop.
        for candidate in candidates:
            if bcrypt.checkpw(token.encode(), candidate.key_hash.encode()):
                return candidate
        return None

    matched_key = await asyncio.to_thread(_match) if candidates else None

    if matched_key is None:
        raise WebSocketAuthError("invalid_api_key", "Invalid API key")
    if matched_key.expires_at and matched_key.expires_at < datetime.now(UTC):
        raise WebSocketAuthError("expired_api_key", "API key expired")

    now_utc = datetime.now(UTC)
    last_used = getattr(matched_key, "last_used_at", None)
    if last_used is None or (now_utc - last_used).total_seconds() >= 60:
        async with get_tenant_session(matched_key.tenant_id) as session:
            await session.execute(
                update(APIKey)
                .where(APIKey.id == matched_key.id)
                .values(last_used_at=now_utc)
            )
            await session.commit()

    return {
        "sub": f"apikey:{matched_key.prefix}",
        "agenticorg:api_key_id": str(matched_key.id),
        "agenticorg:tenant_id": str(matched_key.tenant_id),
        "grantex:scopes": matched_key.scopes or [],
    }


async def _claims_from_grantex_token(token: str) -> dict[str, Any]:
    # Same verifier as the HTTP middleware: issuer + audience checked,
    # JWKS cached and fetched off the event loop, tenant bound via the
    # registered agent DID (never the token's developer_id).
    try:
        return await resolve_grantex_claims(token)
    except GrantexAuthError as exc:
        raise WebSocketAuthError("invalid_grant_token", "Invalid or expired grant token") from exc
    # enterprise-gate: broad-except-ok reason=websocket-grantex-auth-failure-fails-closed-policy-violation
    except Exception as exc:  # noqa: BLE001 - auth failure maps to policy violation.
        raise WebSocketAuthError("invalid_grant_token", "Invalid or expired grant token") from exc


async def authenticate_websocket(websocket: WebSocket, path_tenant_id: str) -> dict[str, Any]:
    token, source = _extract_token_with_source(websocket)
    if not token:
        raise WebSocketAuthError("missing_auth", "Missing session cookie or bearer token")
    if source == "cookie":
        _validate_cookie_websocket_origin(websocket)

    if token.startswith("ao_sk_"):
        credential_kind = "api_key"
        claims = await _claims_from_api_key(token)
    elif _is_grantex_token(token):
        credential_kind = "grantex"
        claims = await _claims_from_grantex_token(token)
    else:
        credential_kind = "session"
        try:
            claims = await validate_token(token)
        except ValueError as exc:
            raise WebSocketAuthError("invalid_token", "Invalid or expired token") from exc
        # Same revocation gate as the HTTP middleware (deactivation,
        # password reset, logout-all bump ``users.sessions_invalid_before``).
        rejection = await check_user_session_state(extract_tenant_id(claims), claims)
        if rejection == "unavailable":
            raise WebSocketAuthError("auth_unavailable", "Session validation temporarily unavailable")
        if rejection is not None:
            raise WebSocketAuthError("invalid_token", "Session is no longer valid")

    tenant_id = extract_tenant_id(claims)
    if not tenant_id:
        raise WebSocketAuthError("missing_tenant", "Token is missing tenant claim")
    if str(tenant_id) != str(path_tenant_id):
        raise WebSocketAuthError("tenant_mismatch", "Tenant mismatch")

    return {
        "claims": claims,
        "tenant_id": tenant_id,
        "scopes": extract_scopes(claims),
        "credential_kind": credential_kind,
    }


async def revalidate_websocket(websocket: WebSocket, path_tenant_id: str, original: dict[str, Any]) -> None:
    """Recheck long-lived feed credentials without repeating API-key bcrypt work."""
    if original["credential_kind"] == "api_key":
        try:
            key_id = uuid.UUID(original["claims"]["agenticorg:api_key_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise WebSocketAuthError("invalid_api_key", "API key is no longer valid") from exc
        try:
            # Same pre-auth api_keys lookup as the initial handshake: platform context.
            async with get_platform_session() as session:
                key = (
                    await session.execute(select(APIKey).where(APIKey.id == key_id))
                ).scalar_one_or_none()
        # enterprise-gate: broad-except-ok reason=websocket-api-key-recheck-fails-closed-on-database-error
        except Exception as exc:
            raise WebSocketAuthError("auth_unavailable", "Session validation temporarily unavailable") from exc
        if (
            key is None
            or key.status != "active"
            or str(key.tenant_id) != str(path_tenant_id)
            or (key.expires_at is not None and key.expires_at <= datetime.now(UTC))
            or sorted(key.scopes or []) != sorted(original["scopes"])
        ):
            raise WebSocketAuthError("invalid_api_key", "API key is no longer valid")
        return

    try:
        current = await authenticate_websocket(websocket, path_tenant_id)
    except WebSocketAuthError:
        raise
    # enterprise-gate: broad-except-ok reason=websocket-auth-backend-error-fails-closed-on-recheck
    except Exception as exc:
        raise WebSocketAuthError("auth_unavailable", "Session validation temporarily unavailable") from exc
    if (
        current["credential_kind"] != original["credential_kind"]
        or current["claims"].get("sub") != original["claims"].get("sub")
        or sorted(current["scopes"]) != sorted(original["scopes"])
    ):
        raise WebSocketAuthError("invalid_token", "Session is no longer valid")


async def _close_evicted_socket(tenant_id: str, socket: WebSocket) -> None:
    """Close a socket that failed a send, so its client reconnects and catches up."""
    try:
        await asyncio.wait_for(
            socket.close(code=1013, reason="feed_delivery_stalled"),
            timeout=FEED_SOCKET_SEND_TIMEOUT_SECONDS,
        )
    # enterprise-gate: broad-except-ok reason=evicted-feed-socket-close-is-cleanup-only
    except Exception as exc:  # noqa: BLE001 - the socket is already out of fanout.
        logger.debug("live_feed_socket_close_failed", tenant_id=tenant_id, error=str(exc))


async def _fanout_local(message: dict[str, Any]) -> int:
    tenant_id = str(message.get("tenant_id") or "")
    async with _connections_lock:
        sockets = list(_connections.get(tenant_id, set()))

    async def send_one(socket: WebSocket) -> bool:
        try:
            await asyncio.wait_for(
                socket.send_json(message), timeout=FEED_SOCKET_SEND_TIMEOUT_SECONDS
            )
            return True
        # enterprise-gate: broad-except-ok reason=live-feed-stale-socket-send-failure-removes-local-socket
        except Exception as exc:  # noqa: BLE001 - stale sockets are removed below.
            logger.debug("live_feed_socket_send_failed", tenant_id=tenant_id, error=str(exc))
            return False

    failed: list[WebSocket] = []
    sent = 0
    # Bound concurrent sends so a slow client cannot stall peers or spawn
    # unbounded send tasks for a tenant with many connected clients.
    for offset in range(0, len(sockets), 32):
        batch = sockets[offset : offset + 32]
        outcomes = await asyncio.gather(*(send_one(socket) for socket in batch))
        sent += sum(outcomes)
        failed.extend(socket for socket, delivered in zip(batch, outcomes, strict=True) if not delivered)

    if failed:
        # A socket dropped from fanout must also be closed. Left open, its
        # handler keeps answering heartbeats, so the client believes it is live
        # and never reconnects to catch up on the events it now misses.
        await asyncio.gather(*(_close_evicted_socket(tenant_id, socket) for socket in failed))
        subscription: BrokerSubscription | None = None
        async with _connections_lock:
            bucket = _connections.get(tenant_id)
            if bucket is not None:
                for socket in failed:
                    bucket.discard(socket)
                if not bucket:
                    _connections.pop(tenant_id, None)
                    subscription = _subscriptions.pop(tenant_id, None)
        if subscription is not None:
            try:
                await subscription.close()
            # enterprise-gate: broad-except-ok reason=stale-feed-cleanup-failure-must-not-block-broker-delivery
            except Exception as exc:  # noqa: BLE001 - subscription is already detached.
                logger.warning("live_feed_subscription_close_failed", tenant_id=tenant_id, error=str(exc))
    return sent


async def _add_connection(tenant_id: str, websocket: WebSocket) -> None:
    # Only registry bookkeeping uses the shared lock. A stalled broker must
    # not serialize connections for every tenant in the process.
    async with _connections_lock:
        _connections.setdefault(tenant_id, set()).add(websocket)
        if tenant_id in _subscriptions:
            return
        task = _subscription_tasks.get(tenant_id)
        if task is None:
            task = asyncio.create_task(
                asyncio.wait_for(
                    get_feed_event_broker().subscribe(tenant_id, _fanout_local),
                    timeout=FEED_SUBSCRIBE_TIMEOUT_SECONDS,
                )
            )
            _subscription_tasks[tenant_id] = task

    try:
        subscription = await task
    # enterprise-gate: broad-except-ok reason=subscription-failure-must-clear-tenant-socket-registration
    except (Exception, asyncio.CancelledError):
        async with _connections_lock:
            if _subscription_tasks.get(tenant_id) is task:
                _subscription_tasks.pop(tenant_id, None)
            bucket = _connections.get(tenant_id)
            if bucket is not None:
                bucket.discard(websocket)
                if not bucket:
                    _connections.pop(tenant_id, None)
        raise

    close_orphan = False
    async with _connections_lock:
        if _subscription_tasks.get(tenant_id) is task:
            _subscription_tasks.pop(tenant_id, None)
            if _connections.get(tenant_id):
                _subscriptions[tenant_id] = subscription
            else:
                close_orphan = True
    if close_orphan:
        await subscription.close()


async def _remove_connection(tenant_id: str, websocket: WebSocket) -> None:
    subscription: BrokerSubscription | None = None
    async with _connections_lock:
        bucket = _connections.get(tenant_id)
        if bucket is not None:
            bucket.discard(websocket)
            if not bucket:
                _connections.pop(tenant_id, None)
                subscription = _subscriptions.pop(tenant_id, None)
    if subscription is not None:
        await subscription.close()


async def broadcast_to_tenant(tenant_id: str, data: dict) -> int:
    """Persist and broker a tenant feed event.

    The return value is the number of currently connected local sockets; cross-pod
    delivery is asynchronous through the broker.
    """

    event_type = str(data.get("type") or data.get("event_type") or "message")
    event = await get_feed_event_repository().append(
        tenant_id=str(tenant_id),
        event_type=event_type,
        payload=data,
        source=data.get("source") if isinstance(data.get("source"), str) else None,
        correlation_id=(
            data.get("correlation_id") if isinstance(data.get("correlation_id"), str) else None
        ),
    )
    message = event.to_message()
    try:
        await get_feed_event_broker().publish(event)
    # enterprise-gate: broad-except-ok reason=feed-event-persisted-before-broker-failure-remains-replayable
    except Exception as exc:  # noqa: BLE001 - persisted feed event remains replayable.
        logger.warning("live_feed_broker_publish_failed", tenant_id=tenant_id, error=str(exc))
        await _fanout_local(message)

    async with _connections_lock:
        return len(_connections.get(str(tenant_id), set()))


@router.get("/feed/events")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="feed.events.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="feed.events.catchup",
)
async def list_feed_events(
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    events = await get_feed_event_repository().list_after(
        tenant_id=tenant_id,
        after=after,
        limit=limit,
    )
    return {
        "tenant_id": tenant_id,
        "after": after,
        "items": [event.to_message() for event in events],
    }


@router.websocket("/ws/feed/{tenant_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="feed.websocket.connect",
    rate_limit="websocket-connect",
    idempotency="connection-session",
    audit_event="feed.websocket.connect",
)
async def live_feed(websocket: WebSocket, tenant_id: str) -> None:
    try:
        auth_context = await authenticate_websocket(websocket, tenant_id)
    except WebSocketAuthError as exc:
        logger.warning("live_feed_auth_rejected", tenant_id=tenant_id, code=exc.code)
        await websocket.close(code=1013 if exc.code == "auth_unavailable" else 1008, reason=exc.message[:123])
        return
    # enterprise-gate: broad-except-ok reason=websocket-handshake-auth-backend-error-fails-closed
    except Exception as exc:  # noqa: BLE001 - never accept a socket when auth storage fails.
        logger.warning("live_feed_auth_unavailable", tenant_id=tenant_id, error=type(exc).__name__)
        await websocket.close(code=1013, reason="Session validation temporarily unavailable")
        return

    await websocket.accept()
    try:
        await _add_connection(tenant_id, websocket)
        await websocket.send_json({"type": "heartbeat", "tenant_id": tenant_id, "sequence": None})
        next_auth_check = time.monotonic() + FEED_AUTH_REVALIDATE_SECONDS
        while True:
            if time.monotonic() >= next_auth_check:
                await revalidate_websocket(websocket, tenant_id, auth_context)
                next_auth_check = time.monotonic() + FEED_AUTH_REVALIDATE_SECONDS
            try:
                raw_message = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=min(15.0, max(0.01, next_auth_check - time.monotonic())),
                )
            except TimeoutError:
                await websocket.send_json(
                    {"type": "heartbeat", "tenant_id": tenant_id, "sequence": None}
                )
                continue
            except WebSocketDisconnect:
                break

            try:
                inbound = json.loads(raw_message)
            except json.JSONDecodeError:
                await websocket.send_json(
                    {
                        "type": "error",
                        "code": "invalid_json",
                        "tenant_id": tenant_id,
                        "sequence": None,
                    }
                )
                continue
            if isinstance(inbound, dict) and inbound.get("type") == "ping":
                await websocket.send_json({"type": "pong", "tenant_id": tenant_id, "sequence": None})
    except WebSocketDisconnect:
        pass
    except WebSocketAuthError as exc:
        logger.warning("live_feed_auth_rejected", tenant_id=tenant_id, code=exc.code)
        with suppress(RuntimeError):
            await websocket.close(code=1013 if exc.code == "auth_unavailable" else 1008, reason=exc.message[:123])
    # enterprise-gate: broad-except-ok reason=websocket-connection-failure-closes-current-socket-only
    except Exception as exc:  # noqa: BLE001 - connection-level failure should not crash the app.
        logger.warning("live_feed_connection_failed", tenant_id=tenant_id, error=str(exc))
        with suppress(RuntimeError):
            await websocket.close(code=1011, reason="Feed connection failed")
    finally:
        await _remove_connection(tenant_id, websocket)
