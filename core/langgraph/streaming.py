# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""AG-UI compatible Server-Sent Events (SSE) streaming bus for LangGraph agent runs.

Provides a zero-duplication, context-bound event sink (:class:`RunStreamSink`)
that captures live token chunks (``thinking.delta``, ``text.delta``), tool
invocations (``tool.started``, ``tool.completed``), grounded citations
(``citation.added``), generated media artifacts (``artifact.created``), HITL
pauses (``hitl.interrupt``), usage summaries (``usage.recorded``), and terminal
run envelopes (``run.completed`` / ``run.error``).

Features:
* Streaming PII / pseudonym token boundary hold-back buffer so ``<EMAIL_ADDRESS_1>``
  or persistent pseudonyms split across two LLM chunks are restored seamlessly
  before reaching the SSE stream.
* Optional Redis 60-second rolling cursor buffer (``stream:run:{tenant_id}:{stream_run_id}``)
  so transient mobile/browser disconnects can resume via ``Last-Event-ID`` or
  ``after_seq`` without losing events.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import structlog

from core.config import settings

logger = structlog.get_logger()

_REPLAY_MAX_EVENTS = 1000
_DEFAULT_SSE_HEARTBEAT_SECONDS = 15.0

_END_SENTINEL = object()
_MAX_BRACKET_HOLDBACK = 64


class _StreamingTokenRestorer:
    """Incrementally restores ``<ENTITY_N>`` or pseudonym tokens across chunk boundaries."""

    def __init__(self, restore_fn: Callable[[str], str] | None = None) -> None:
        self._restore_fn = restore_fn
        self._holdback = ""

    def set_restorer(self, restore_fn: Callable[[str], str] | None) -> None:
        self._restore_fn = restore_fn

    def push(self, delta: str) -> str:
        if not delta:
            return ""
        combined = self._holdback + delta
        self._holdback = ""
        if self._restore_fn is None:
            return combined

        # If there is an unclosed '<' near the tail, hold it back until '>' arrives
        # or the holdback exceeds _MAX_BRACKET_HOLDBACK characters.
        last_lt = combined.rfind("<")
        if last_lt != -1:
            last_gt = combined.rfind(">", last_lt)
            tail_len = len(combined) - last_lt
            if last_gt == -1 and tail_len <= _MAX_BRACKET_HOLDBACK:
                self._holdback = combined[last_lt:]
                combined = combined[:last_lt]

        if not combined:
            return ""
        return self._restore_fn(combined)

    def flush(self) -> str:
        if not self._holdback:
            return ""
        rem = self._holdback
        self._holdback = ""
        if self._restore_fn is None:
            return rem
        return self._restore_fn(rem)


class RunStreamSink:
    """Per-run event multiplexer bridging LangGraph nodes and SSE HTTP responses."""

    def __init__(
        self,
        *,
        tenant_id: str,
        stream_run_id: str,
        agent_id: str = "",
        thread_id: str | None = None,
    ) -> None:
        self.tenant_id = str(tenant_id)
        self.stream_run_id = str(stream_run_id)
        self.agent_id = str(agent_id)
        self.thread_id = thread_id
        self._seq = 0
        self._queue: asyncio.Queue[ Any ] = asyncio.Queue()
        self._text_restorer = _StreamingTokenRestorer()
        self._thinking_restorer = _StreamingTokenRestorer()
        self._closed = False
        self._history: deque[dict[str, Any]] = deque(maxlen=_REPLAY_MAX_EVENTS)

    @property
    def seq(self) -> int:
        """Current monotonic sequence counter of emitted events."""
        return self._seq

    def configure_restorer(self, restore_fn: Callable[[str], str] | None) -> None:
        """Bind the run's PII / pseudonym restoration callable once initialized."""
        self._text_restorer.set_restorer(restore_fn)
        self._thinking_restorer.set_restorer(restore_fn)

    def _next_event(self, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        envelope = {
            "seq": self._seq,
            "event": event_type,
            "stream_run_id": self.stream_run_id,
            "agent_id": self.agent_id,
            "ts": round(time.time(), 3),
            "data": data,
        }
        if self.thread_id:
            envelope["thread_id"] = self.thread_id
        self._history.append(envelope)
        return envelope

    def emit_nowait(self, event_type: str, data: dict[str, Any]) -> dict[str, Any] | None:
        if self._closed:
            return None
        ev = self._next_event(event_type, data)
        self._queue.put_nowait(ev)
        return ev

    async def emit(self, event_type: str, data: dict[str, Any]) -> dict[str, Any] | None:
        ev = self.emit_nowait(event_type, data)
        if ev is not None:
            await _persist_replay_event(self.tenant_id, self.stream_run_id, ev)
        return ev

    async def on_llm_chunk(self, chunk: Any) -> None:
        """Extract thinking and text deltas from a LangChain AIMessageChunk."""
        if self._closed:
            return
        content = getattr(chunk, "content", None)
        if isinstance(content, str):
            if content:
                safe_delta = self._text_restorer.push(content)
                if safe_delta:
                    await self.emit("text.delta", {"delta": safe_delta})
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, str) and block:
                    safe_delta = self._text_restorer.push(block)
                    if safe_delta:
                        await self.emit("text.delta", {"delta": safe_delta})
                elif isinstance(block, dict):
                    btype = str(block.get("type") or "").lower()
                    if btype in {"thinking", "reasoning"}:
                        raw_thought = str(block.get("thinking") or block.get("text") or "")
                        if raw_thought:
                            safe_thought = self._thinking_restorer.push(raw_thought)
                            if safe_thought:
                                await self.emit("thinking.delta", {"delta": safe_thought})
                    elif isinstance(block.get("text"), str) and block["text"]:
                        safe_delta = self._text_restorer.push(block["text"])
                        if safe_delta:
                            await self.emit("text.delta", {"delta": safe_delta})

        # Some providers expose reasoning_content in additional_kwargs.
        add_kw = getattr(chunk, "additional_kwargs", None)
        if isinstance(add_kw, dict):
            rc = add_kw.get("reasoning_content")
            if isinstance(rc, str) and rc:
                safe_thought = self._thinking_restorer.push(rc)
                if safe_thought:
                    await self.emit("thinking.delta", {"delta": safe_thought})

    async def flush_deltas(self) -> None:
        rem_thought = self._thinking_restorer.flush()
        if rem_thought:
            await self.emit("thinking.delta", {"delta": rem_thought})
        rem_text = self._text_restorer.flush()
        if rem_text:
            await self.emit("text.delta", {"delta": rem_text})

    async def close(self) -> None:
        if self._closed:
            return
        await self.flush_deltas()
        self._closed = True
        self._queue.put_nowait(_END_SENTINEL)

    async def iter_events(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            item = await self._queue.get()
            if item is _END_SENTINEL:
                break
            yield item

    async def iter_sse_frames(
        self,
        *,
        heartbeat_seconds: float = _DEFAULT_SSE_HEARTBEAT_SECONDS,
    ) -> AsyncIterator[str]:
        """Yield W3C SSE frames plus ``: keepalive`` comments during silent spans.

        Waits on ``self._queue.get()`` (never cancelling the producer task on
        timeout) so long reasoning or tool steps stay alive through proxies.
        """
        while True:
            if heartbeat_seconds > 0:
                try:
                    item = await asyncio.wait_for(self._queue.get(), timeout=heartbeat_seconds)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
            else:
                item = await self._queue.get()
            if item is _END_SENTINEL:
                break
            yield format_sse_frame(item)


_ACTIVE_SINK: ContextVar[RunStreamSink | None] = ContextVar("agenticorg_active_stream_sink", default=None)


def current_stream_sink() -> RunStreamSink | None:
    """Return the active :class:`RunStreamSink` for the current async task, if any."""
    return _ACTIVE_SINK.get()


@contextmanager
def bind_stream_sink(sink: RunStreamSink):
    token = _ACTIVE_SINK.set(sink)
    try:
        yield sink
    finally:
        _ACTIVE_SINK.reset(token)


def format_sse_frame(envelope: dict[str, Any]) -> str:
    """Serialize an event envelope into a W3C Server-Sent Events text frame."""
    seq = envelope.get("seq", 0)
    ev_name = str(envelope.get("event") or "message")
    payload = json.dumps(envelope, ensure_ascii=False, default=str)
    return f"id: {seq}\nevent: {ev_name}\ndata: {payload}\n\n"


def _replay_redis_key(tenant_id: str, stream_run_id: str) -> str:
    return f"stream:run:{tenant_id}:{stream_run_id}"


async def _persist_replay_event(tenant_id: str, stream_run_id: str, envelope: dict[str, Any]) -> None:
    """Best-effort short-TTL Redis buffer for SSE reconnect cursor replay."""
    if not getattr(settings, "streaming_redis_replay_enabled", False):
        return
    ttl = int(getattr(settings, "streaming_replay_ttl_seconds", 60) or 60)
    if ttl <= 0:
        return
    try:
        from core.auth_state import get_auth_redis

        redis_client = await get_auth_redis()
        if redis_client is None:
            return
        key = _replay_redis_key(tenant_id, stream_run_id)
        raw = json.dumps(envelope, ensure_ascii=False, default=str)
        await redis_client.rpush(key, raw)
        ltrim = getattr(redis_client, "ltrim", None)
        if callable(ltrim):
            res = ltrim(key, -_REPLAY_MAX_EVENTS, -1)
            if inspect.isawaitable(res):
                await res
        await redis_client.expire(key, ttl)
    # enterprise-gate: broad-except-ok reason=redis-replay-cache-failure-degrades-without-breaking-live-sse-stream
    except Exception:  # noqa: S110
        pass


async def load_replay_events(
    tenant_id: str,
    stream_run_id: str,
    *,
    after_seq: int = 0,
) -> list[dict[str, Any]]:
    """Load buffered SSE envelopes for ``(tenant_id, stream_run_id)`` with ``seq > after_seq``."""
    if not getattr(settings, "streaming_redis_replay_enabled", False):
        return []
    try:
        from core.auth_state import get_auth_redis

        redis_client = await get_auth_redis()
        if redis_client is None:
            return []
        key = _replay_redis_key(tenant_id, stream_run_id)
        items = await redis_client.lrange(key, 0, -1)
        out: list[dict[str, Any]] = []
        for raw in items or []:
            decoded = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            parsed = json.loads(decoded)
            if isinstance(parsed, dict) and int(parsed.get("seq", 0)) > after_seq:
                out.append(parsed)
        return out
    # enterprise-gate: broad-except-ok reason=redis-replay-read-failure-returns-empty-list
    except Exception:
        return []
