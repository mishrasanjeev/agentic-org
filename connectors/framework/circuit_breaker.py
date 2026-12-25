"""Circuit breaker pattern — Redis-backed, per-(tenant, connector)."""

from __future__ import annotations

import inspect
import time
from enum import StrEnum
from typing import Any

import redis.asyncio as aioredis
import structlog
from redis.exceptions import RedisError

from core.config import settings

logger = structlog.get_logger()


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """Per-(tenant, connector) circuit breaker with bounded half-open probes."""

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout: int = 60,
        half_open_max: int = 3,
    ):
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.half_open_max = half_open_max
        self.redis: aioredis.Redis | None = None

    @property
    def _key_ttl(self) -> int:
        return max(int(self.recovery_timeout) * 10, 600)

    @staticmethod
    def _scope_key(connector_name: str, tenant_id: str | None = None) -> str:
        if tenant_id:
            return f"{tenant_id}:{connector_name}"
        return connector_name

    async def init(self) -> None:
        self.redis = aioredis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_timeout=2.0,
            socket_connect_timeout=2.0,
        )

    async def can_execute(self, connector_name: str, *, tenant_id: str | None = None) -> bool:
        """Check if the circuit allows a request."""
        if not self.redis:
            return True
        scope = self._scope_key(connector_name, tenant_id)
        try:
            state = await self._get_state(scope)
            if state == CircuitState.CLOSED:
                return True
            if state == CircuitState.OPEN:
                last_fail = float(await self.redis.get(f"cb:{scope}:last_fail") or 0)
                if time.time() - last_fail > self.recovery_timeout:
                    await self._set_state(scope, CircuitState.HALF_OPEN)
                    await self.redis.set(f"cb:{scope}:half_open", 1, ex=self.recovery_timeout)
                    return True
                return False
            # Half-open: allow at most half_open_max concurrent/sequential probes.
            probes = int(await self.redis.incr(f"cb:{scope}:half_open"))
            if probes == 1:
                await _maybe_await(self.redis.expire(f"cb:{scope}:half_open", max(self.recovery_timeout, 60)))
            return probes <= self.half_open_max
        except (RedisError, OSError, TimeoutError, ValueError) as exc:
            logger.warning("circuit_breaker_read_failed", scope=scope, error=type(exc).__name__)
            return True

    async def record_success(self, connector_name: str, *, tenant_id: str | None = None) -> None:
        if not self.redis:
            return
        scope = self._scope_key(connector_name, tenant_id)
        try:
            await self.redis.set(f"cb:{scope}:failures", 0, ex=self._key_ttl)
            await _maybe_await(self.redis.delete(f"cb:{scope}:half_open"))
            await self._set_state(scope, CircuitState.CLOSED)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("circuit_breaker_success_record_failed", scope=scope, error=type(exc).__name__)

    async def record_failure(self, connector_name: str, *, tenant_id: str | None = None) -> None:
        if not self.redis:
            return
        scope = self._scope_key(connector_name, tenant_id)
        try:
            state = await self._get_state(scope)
            failures = int(await self.redis.incr(f"cb:{scope}:failures"))
            await _maybe_await(self.redis.expire(f"cb:{scope}:failures", self._key_ttl))
            await self.redis.set(f"cb:{scope}:last_fail", str(time.time()), ex=self._key_ttl)
            if state == CircuitState.HALF_OPEN or failures >= self.failure_threshold:
                await _maybe_await(self.redis.delete(f"cb:{scope}:half_open"))
                await self._set_state(scope, CircuitState.OPEN)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("circuit_breaker_failure_record_failed", scope=scope, error=type(exc).__name__)

    async def _get_state(self, scope: str) -> CircuitState:
        if not self.redis:
            return CircuitState.CLOSED
        state = await self.redis.get(f"cb:{scope}:state")
        return CircuitState(state) if state else CircuitState.CLOSED

    async def _set_state(self, scope: str, state: CircuitState) -> None:
        if self.redis:
            await self.redis.set(f"cb:{scope}:state", state.value, ex=self._key_ttl)

    async def close(self) -> None:
        if self.redis:
            await self.redis.close()
