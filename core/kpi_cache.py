"""KPI caching layer -- Redis (hot) + PostgreSQL (historical).

Redis is the primary cache for sub-second dashboard reads.
When Redis is unavailable the layer falls back to the kpi_cache
PostgreSQL table so dashboards never fully break.

Every set() writes to *both* Redis and PostgreSQL so we always
have a historical record for trend analysis.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

from core.database import get_tenant_session

logger = logging.getLogger(__name__)

# Redis key pattern: kpi:{tenant_id}:{company_id|-}:{role}:{metric_name}
# The company segment is "-" for tenant-wide metrics so a company-scoped
# metric can never alias a tenant-wide one (or another company's).
_KEY_PREFIX = "kpi"


def _company_segment(company_id: str | None) -> str:
    return str(company_id) if company_id else "-"


def _redis_key(tenant_id: str, role: str, metric_name: str, company_id: str | None = None) -> str:
    return f"{_KEY_PREFIX}:{tenant_id}:{_company_segment(company_id)}:{role}:{metric_name}"


def _role_pattern(tenant_id: str, role: str, company_id: str | None = None) -> str:
    return f"{_KEY_PREFIX}:{tenant_id}:{_company_segment(company_id)}:{role}:*"


def _company_param(company_id: str | None) -> str | None:
    return str(company_id) if company_id else None


# PG queries filter with ``company_id IS NOT DISTINCT FROM :cid`` so NULL
# (tenant-wide) rows and company rows never bleed into each other's scope.


async def _get_redis():
    """Return the shared async Redis pool; returns None if unavailable."""
    try:
        from core.async_redis import get_async_redis

        return await get_async_redis()
    # enterprise-gate: broad-except-ok reason=kpi-redis-unavailable-degrades-to-postgres-cache
    except Exception:
        logger.debug("Redis unavailable, falling back to PostgreSQL")
        return None


async def _release_redis(client: Any) -> None:
    """Close only ephemeral/injected clients, never the shared process pool."""
    from core import async_redis as _shared

    if client is None or client is _shared._pool:
        return
    aclose = getattr(client, "aclose", None)
    if callable(aclose):
        await aclose()


class KPICache:
    """Redis-backed KPI cache with PostgreSQL fallback."""

    async def get(
        self, tenant_id: str, role: str, metric_name: str, company_id: str | None = None
    ) -> dict | None:
        """Get a single cached KPI metric.

        Tries Redis first, then falls back to the kpi_cache table.
        """
        redis = await _get_redis()
        if redis:
            try:
                raw = await redis.get(_redis_key(tenant_id, role, metric_name, company_id))
                if raw:
                    return json.loads(raw)
            # enterprise-gate: broad-except-ok reason=kpi-redis-get-failure-degrades-to-postgres-cache
            except Exception:
                logger.debug("Redis GET failed, falling back to PG")
            finally:
                await _release_redis(redis)

        # PostgreSQL fallback
        return await self._pg_get(tenant_id, role, metric_name, company_id)

    async def set(
        self,
        tenant_id: str,
        role: str,
        metric_name: str,
        value: dict,
        ttl: int = 3600,
        source: str = "agent",
        company_id: str | None = None,
    ) -> None:
        """Store a KPI metric in Redis + PostgreSQL.

        Args:
            tenant_id: Tenant UUID string.
            role: CxO role (ceo, cfo, cmo, chro, coo, cbo).
            metric_name: Metric identifier.
            value: Metric payload (dict).
            ttl: Time-to-live in seconds (Redis only).
            source: Where the metric originated (agent, connector, manual).
        """
        now = datetime.now(UTC).isoformat()
        envelope = {
            "value": value,
            "source": source,
            "computed_at": now,
            "ttl_seconds": ttl,
            "stale": False,
        }

        # Write to Redis (best-effort)
        redis = await _get_redis()
        if redis:
            try:
                await redis.set(
                    _redis_key(tenant_id, role, metric_name, company_id),
                    json.dumps(envelope),
                    ex=ttl,
                )
            # enterprise-gate: broad-except-ok reason=kpi-redis-set-failure-keeps-postgres-write-authoritative
            except Exception:
                logger.debug("Redis SET failed")
            finally:
                await _release_redis(redis)

        # Always write to PostgreSQL for historical record
        await self._pg_upsert(tenant_id, role, metric_name, value, ttl, source, company_id)

    async def get_all_for_role(
        self, tenant_id: str, role: str, company_id: str | None = None
    ) -> dict[str, dict]:
        """Get all cached KPI metrics for a given role.

        Returns a dict keyed by metric_name.
        """
        result: dict[str, dict] = {}

        redis = await _get_redis()
        if redis:
            try:
                keys = []
                async for key in redis.scan_iter(
                    match=_role_pattern(tenant_id, role, company_id), count=100
                ):
                    keys.append(key)
                if keys:
                    values = await redis.mget(keys)
                    for key, raw in zip(keys, values, strict=False):
                        if raw:
                            # Extract metric_name from key pattern
                            metric_name = key.split(":")[-1]
                            result[metric_name] = json.loads(raw)
                    if result:
                        return result
            # enterprise-gate: broad-except-ok reason=kpi-redis-scan-failure-degrades-to-postgres-cache
            except Exception:
                logger.debug("Redis SCAN failed, falling back to PG")
            finally:
                await _release_redis(redis)

        # PostgreSQL fallback
        return await self._pg_get_all_for_role(tenant_id, role, company_id)

    async def invalidate(
        self,
        tenant_id: str,
        role: str,
        metric_name: str | None = None,
        company_id: str | None = None,
    ) -> None:
        """Invalidate cached KPI metrics.

        If metric_name is None, invalidates all metrics for the role.
        """
        redis = await _get_redis()
        if redis:
            try:
                if metric_name:
                    await redis.delete(
                        _redis_key(tenant_id, role, metric_name, company_id)
                    )
                else:
                    keys = []
                    async for key in redis.scan_iter(
                        match=_role_pattern(tenant_id, role, company_id), count=100
                    ):
                        keys.append(key)
                    if keys:
                        await redis.delete(*keys)
            # enterprise-gate: broad-except-ok reason=kpi-redis-invalidate-failure-still-marks-postgres-stale
            except Exception:
                logger.debug("Redis invalidate failed")
            finally:
                await _release_redis(redis)

        # Mark as stale in PostgreSQL
        await self._pg_mark_stale(tenant_id, role, metric_name, company_id)

    async def is_stale(
        self, tenant_id: str, role: str, metric_name: str, company_id: str | None = None
    ) -> bool:
        """Check if a KPI metric is stale (expired TTL or marked stale)."""
        redis = await _get_redis()
        if redis:
            try:
                ttl_remaining = await redis.ttl(
                    _redis_key(tenant_id, role, metric_name, company_id)
                )
                if ttl_remaining > 0:
                    return False
                if ttl_remaining == -2:
                    # Key does not exist
                    return True
            # enterprise-gate: broad-except-ok reason=kpi-redis-ttl-failure-degrades-to-postgres-staleness-check
            except Exception:
                logger.debug("Redis TTL check failed")
            finally:
                await _release_redis(redis)

        # Check PostgreSQL
        return await self._pg_is_stale(tenant_id, role, metric_name, company_id)

    # ── PostgreSQL helpers ─────────────────────────────────────────────
    # ``kpi_cache`` is FORCE-RLS: every PG read/write binds the caller's
    # tenant context via get_tenant_session (which also validates the id),
    # otherwise a raw session silently reads nothing / fails WITH CHECK.

    async def _pg_get(
        self, tenant_id: str, role: str, metric_name: str, company_id: str | None = None
    ) -> dict | None:
        async with get_tenant_session(tenant_id) as session:  # type: ignore[arg-type]
            row = (
                await session.execute(
                    text(
                        "SELECT metric_value, source, computed_at, ttl_seconds, stale "
                        "FROM kpi_cache "
                        "WHERE tenant_id = :tid AND role = :role "
                        "  AND metric_name = :metric "
                        "  AND company_id IS NOT DISTINCT FROM CAST(:cid AS uuid) "
                        "ORDER BY computed_at DESC LIMIT 1"
                    ),
                    {
                        "tid": tenant_id,
                        "role": role,
                        "metric": metric_name,
                        "cid": _company_param(company_id),
                    },
                )
            ).first()
            if not row:
                return None
            computed_at = row.computed_at
            if hasattr(computed_at, "isoformat"):
                computed_at = computed_at.isoformat()
            return {
                "value": row.metric_value,
                "source": row.source,
                "computed_at": computed_at,
                "ttl_seconds": row.ttl_seconds,
                "stale": row.stale,
            }

    async def _pg_get_all_for_role(
        self, tenant_id: str, role: str, company_id: str | None = None
    ) -> dict[str, dict]:
        async with get_tenant_session(tenant_id) as session:  # type: ignore[arg-type]
            rows = (
                await session.execute(
                    text(
                        "SELECT DISTINCT ON (metric_name) "
                        "  metric_name, metric_value, source, computed_at, "
                        "  ttl_seconds, stale "
                        "FROM kpi_cache "
                        "WHERE tenant_id = :tid AND role = :role "
                        "  AND company_id IS NOT DISTINCT FROM CAST(:cid AS uuid) "
                        "ORDER BY metric_name, computed_at DESC"
                    ),
                    {"tid": tenant_id, "role": role, "cid": _company_param(company_id)},
                )
            ).all()
            result: dict[str, dict] = {}
            for row in rows:
                computed_at = row.computed_at
                if hasattr(computed_at, "isoformat"):
                    computed_at = computed_at.isoformat()
                result[row.metric_name] = {
                    "value": row.metric_value,
                    "source": row.source,
                    "computed_at": computed_at,
                    "ttl_seconds": row.ttl_seconds,
                    "stale": row.stale,
                }
            return result

    async def _pg_upsert(
        self,
        tenant_id: str,
        role: str,
        metric_name: str,
        value: dict,
        ttl: int,
        source: str,
        company_id: str | None = None,
    ) -> None:
        async with get_tenant_session(tenant_id) as session:  # type: ignore[arg-type]
            await session.execute(
                text(
                    "INSERT INTO kpi_cache "
                    "  (tenant_id, company_id, role, metric_name, metric_value, source, "
                    "   ttl_seconds, stale, computed_at) "
                    "VALUES (:tid, CAST(:cid AS uuid), :role, :metric, :val::jsonb, :source, "
                    "        :ttl, FALSE, NOW())"
                ),
                {
                    "tid": tenant_id,
                    "cid": _company_param(company_id),
                    "role": role,
                    "metric": metric_name,
                    "val": json.dumps(value),
                    "source": source,
                    "ttl": ttl,
                },
            )
            await session.commit()

    async def _pg_mark_stale(
        self,
        tenant_id: str,
        role: str,
        metric_name: str | None,
        company_id: str | None = None,
    ) -> None:
        async with get_tenant_session(tenant_id) as session:  # type: ignore[arg-type]
            if metric_name:
                await session.execute(
                    text(
                        "UPDATE kpi_cache SET stale = TRUE "
                        "WHERE tenant_id = :tid AND role = :role "
                        "  AND metric_name = :metric "
                        "  AND company_id IS NOT DISTINCT FROM CAST(:cid AS uuid) "
                    ),
                    {
                        "tid": tenant_id,
                        "role": role,
                        "metric": metric_name,
                        "cid": _company_param(company_id),
                    },
                )
            else:
                await session.execute(
                    text(
                        "UPDATE kpi_cache SET stale = TRUE "
                        "WHERE tenant_id = :tid AND role = :role "
                        "  AND company_id IS NOT DISTINCT FROM CAST(:cid AS uuid) "
                    ),
                    {"tid": tenant_id, "role": role, "cid": _company_param(company_id)},
                )
            await session.commit()

    async def _pg_is_stale(
        self, tenant_id: str, role: str, metric_name: str, company_id: str | None = None
    ) -> bool:
        async with get_tenant_session(tenant_id) as session:  # type: ignore[arg-type]
            row = (
                await session.execute(
                    text(
                        "SELECT stale, computed_at, ttl_seconds "
                        "FROM kpi_cache "
                        "WHERE tenant_id = :tid AND role = :role "
                        "  AND metric_name = :metric "
                        "  AND company_id IS NOT DISTINCT FROM CAST(:cid AS uuid) "
                        "ORDER BY computed_at DESC LIMIT 1"
                    ),
                    {
                        "tid": tenant_id,
                        "role": role,
                        "metric": metric_name,
                        "cid": _company_param(company_id),
                    },
                )
            ).first()
            if not row:
                return True
            if row.stale:
                return True
            # Check if TTL has expired
            now = datetime.now(UTC)
            computed = row.computed_at
            if computed.tzinfo is None:
                computed = computed.replace(tzinfo=UTC)
            return now > computed + timedelta(seconds=row.ttl_seconds)
