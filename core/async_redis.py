"""Shared async Redis client — connection pool reused across requests.

Usage in async handlers:
    from core.async_redis import get_async_redis
    r = await get_async_redis()
    if r:
        await r.setex("key", 60, "value")
"""

from __future__ import annotations

import asyncio
import logging
import weakref

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from core.config import redis_connection_resilience_kwargs, redis_socket_timeout_kwargs, redis_url_from_env

logger = logging.getLogger(__name__)

_pool: aioredis.Redis | None = None
_loop_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _lock_for_running_loop() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _loop_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _loop_locks[loop] = lock
    return lock


async def get_async_redis() -> aioredis.Redis | None:
    """Return a shared async Redis client (lazy init, single pool per process)."""
    global _pool
    if _pool is not None:
        return _pool
    async with _lock_for_running_loop():
        if _pool is not None:
            return _pool
        candidate: aioredis.Redis | None = None
        try:
            url = redis_url_from_env(default_db=0)
            candidate = aioredis.from_url(
                url,
                decode_responses=True,
                max_connections=20,
                **redis_socket_timeout_kwargs(),
                **redis_connection_resilience_kwargs(),
            )
            await candidate.ping()
            _pool = candidate
            return _pool
        except (OSError, RedisError, ValueError):
            logger.warning("async_redis: Redis unavailable")
            if candidate is not None:
                try:
                    await candidate.aclose()
                except (OSError, RedisError, RuntimeError):
                    pass
            _pool = None
            return None
