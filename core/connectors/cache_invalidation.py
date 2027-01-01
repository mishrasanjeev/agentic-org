# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Cross-replica connector credential cache invalidation and epoch tracking.

Coordinates eviction across:
  1. Local ``core.langgraph.tool_adapter._connector_cache``
  2. Every live ``core.tool_gateway.gateway.ToolGateway`` in the process
  3. Process-local KMS DEK and GCP Secret Manager caches (on key rotation / shred)
  4. Remote Cloud Run API replicas and Celery workers via Redis version epochs
     plus a best-effort pub/sub notification channel.
"""

from __future__ import annotations

import asyncio
import json
import time
import weakref
from typing import Any

import structlog

logger = structlog.get_logger()

_INVALIDATION_CHANNEL = "agenticorg:connector:invalidate"
_EPOCH_KEY_PREFIX = "agenticorg:connector:cred_ver:"
_EPOCH_TTL_SECONDS = 3600

# enterprise-gate: process-local-ok reason=weakref-registry-of-local-gateways-for-invalidation
_GATEWAYS: weakref.WeakSet[Any] = weakref.WeakSet()


def register_tool_gateway(gateway: Any) -> None:
    """Register a ``ToolGateway`` instance so credential mutations evict its cache."""
    _GATEWAYS.add(gateway)


def _epoch_key(tenant_id: str, company_id: str | None, connector_name: str) -> str:
    norm_name = str(connector_name or "").strip().lower().replace("-", "_")
    scope = str(company_id).strip().lower() if company_id else "global"
    return f"{_EPOCH_KEY_PREFIX}{str(tenant_id).strip().lower()}:{scope}:{norm_name}"


async def _get_redis():
    try:
        from core.redis_client import get_async_redis

        return await get_async_redis()
    # enterprise-gate: broad-except-ok reason=redis-invalidation-degrades-gracefully-when-offline
    except Exception:
        return None


def invalidate_all_connector_caches() -> dict[str, int]:
    """Synchronously flush all local connector, DEK, and GCP secret caches.

    Registered in ``core.crypto.verify_all._CACHE_INVALIDATORS`` for
    ``connector_configs.credentials_encrypted`` so vault key rotations drop
    cached plaintext immediately.
    """
    from connectors.framework.base_connector import clear_gcp_secret_cache
    from core.crypto.envelope import clear_dek_cache
    from core.langgraph import tool_adapter

    adapter_evicted = len(tool_adapter._connector_cache)
    for key in list(tool_adapter._connector_cache):
        inst = tool_adapter._connector_cache.pop(key, None)
        if inst is not None:
            scrub = getattr(inst, "scrub_credentials", None)
            if callable(scrub):
                scrub()
            tool_adapter._schedule_disconnect(inst)

    gateway_evicted = 0
    for gw in list(_GATEWAYS):
        connectors_map = getattr(gw, "_connectors", None)
        if isinstance(connectors_map, dict):
            gateway_evicted += len(connectors_map)
            for key in list(connectors_map):
                inst = connectors_map.pop(key, None)
                if inst is not None:
                    scrub = getattr(inst, "scrub_credentials", None)
                    if callable(scrub):
                        scrub()
                    tool_adapter._schedule_disconnect(inst)
        meta_map = getattr(gw, "_connector_meta", None)
        if isinstance(meta_map, dict):
            meta_map.clear()

    clear_dek_cache()
    clear_gcp_secret_cache()
    return {"adapter_evicted": adapter_evicted, "gateway_evicted": gateway_evicted}


async def publish_connector_invalidation(
    tenant_id: str,
    connector_name: str,
    *,
    company_id: str | None = None,
    credential_version: int | None = None,
    clear_crypto_caches: bool = False,
) -> dict[str, Any]:
    """Evict local connector caches and broadcast a version epoch across replicas."""
    from core.langgraph.tool_adapter import invalidate_connector_cache

    adapter_evicted = invalidate_connector_cache(str(tenant_id), connector_name)

    gateway_evicted = 0
    for gw in list(_GATEWAYS):
        inv = getattr(gw, "invalidate_connector", None)
        if callable(inv):
            try:
                gateway_evicted += int(
                    await inv(str(tenant_id), connector_name, company_id=company_id)
                )
            # enterprise-gate: broad-except-ok reason=gateway-cache-eviction-logs-and-continues-to-next-instance
            except Exception as exc:
                logger.warning(
                    "connector_gateway_evict_failed",
                    connector=connector_name,
                    error=str(exc),
                )

    if clear_crypto_caches:
        from connectors.framework.base_connector import clear_gcp_secret_cache
        from core.crypto.envelope import clear_dek_cache

        clear_dek_cache()
        clear_gcp_secret_cache()

    epoch = (
        f"v{int(credential_version)}:{int(time.time() * 1000)}"
        if credential_version is not None
        else f"ts:{int(time.time() * 1000)}"
    )
    redis_published = False
    redis = await _get_redis()
    if redis is not None:
        try:
            key = _epoch_key(str(tenant_id), company_id, connector_name)
            payload = json.dumps(
                {
                    "tenant_id": str(tenant_id),
                    "company_id": str(company_id) if company_id else None,
                    "connector_name": connector_name,
                    "epoch": epoch,
                    "credential_version": credential_version,
                },
                separators=(",", ":"),
            )
            await asyncio.wait_for(redis.setex(key, _EPOCH_TTL_SECONDS, epoch), timeout=1.0)
            await asyncio.wait_for(redis.publish(_INVALIDATION_CHANNEL, payload), timeout=1.0)
            redis_published = True
        # enterprise-gate: broad-except-ok reason=redis-invalidation-is-best-effort-after-durable-write
        except Exception as exc:
            logger.warning(
                "connector_invalidation_redis_failed",
                connector=connector_name,
                error=type(exc).__name__,
            )

    return {
        "adapter_evicted": adapter_evicted,
        "gateway_evicted": gateway_evicted,
        "redis_published": redis_published,
        "epoch": epoch,
    }


async def get_remote_credential_epoch(
    tenant_id: str,
    company_id: str | None,
    connector_name: str,
) -> str | None:
    """Fetch the latest Redis credential invalidation epoch for a connector scope."""
    redis = await _get_redis()
    if redis is None:
        return None
    try:
        key = _epoch_key(str(tenant_id), company_id, connector_name)
        raw = await asyncio.wait_for(redis.get(key), timeout=0.5)
        if raw is None:
            return None
        return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    # enterprise-gate: broad-except-ok reason=redis-epoch-read-falls-back-to-local-ttl
    except Exception:
        return None
