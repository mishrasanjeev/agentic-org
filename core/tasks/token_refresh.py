"""Celery task: refresh OAuth tokens before expiry.

Runs every 15 minutes via Celery Beat. For each connector_config that
has a refresh_token and an expires_at within the next 30 minutes:
  1. Call the token endpoint with grant_type=refresh_token
  2. Encrypt the new access_token + refresh_token
  3. Update connector_configs.credentials_encrypted
  4. Log the refresh event

If the refresh fails, log a warning — the connector will fail at
execution time and the user can manually re-authenticate.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import structlog

from core.tasks.async_runner import run_async
from core.tasks.celery_app import app

logger = structlog.get_logger()

_ZOHO_TOKEN_URLS = {
    "in": "https://accounts.zoho.in/oauth/v2/token",
    "us": "https://accounts.zoho.com/oauth/v2/token",
    "eu": "https://accounts.zoho.eu/oauth/v2/token",
    "au": "https://accounts.zoho.com.au/oauth/v2/token",
    "jp": "https://accounts.zoho.jp/oauth/v2/token",
}
_CONNECTOR_CANONICAL_TOKEN_URLS = {
    "ga4": "https://oauth2.googleapis.com/token",
    "gmail": "https://oauth2.googleapis.com/token",
    "google_ads": "https://oauth2.googleapis.com/token",
    "google_calendar": "https://oauth2.googleapis.com/token",
    "youtube": "https://oauth2.googleapis.com/token",
    "hubspot": "https://api.hubapi.com/oauth/v1/token",
    "quickbooks": "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer",
    "banking_aa": "https://aa.finvu.in/api/v1/oauth2/token",
}


def _canonical_refresh_token_url(connector_name: str, creds: dict) -> str | None:
    name = str(connector_name or "").strip().lower().replace("-", "_")
    if name == "zoho_books":
        region = str(creds.get("region") or "in").strip().lower().replace(".", "")
        aliases = {
            "india": "in",
            "in_dc": "in",
            "global": "us",
            "us_dc": "us",
            "europe": "eu",
            "eu_dc": "eu",
            "australia": "au",
            "au_dc": "au",
            "japan": "jp",
            "jp_dc": "jp",
        }
        return _ZOHO_TOKEN_URLS.get(aliases.get(region, region), _ZOHO_TOKEN_URLS["in"])
    if name in {"salesforce", "salesforce_sandbox"}:
        from connectors.marketing.salesforce import salesforce_token_url_for_config

        try:
            return salesforce_token_url_for_config(
                creds,
                require_my_domain=False,
                default_environment="sandbox" if name == "salesforce_sandbox" else "production",
            )
        except ValueError:
            return None
    return _CONNECTOR_CANONICAL_TOKEN_URLS.get(name)


def _store_refreshed_credentials(config: Any, encrypted: str) -> None:
    """Store refreshed OAuth credentials on a connector config.

    A successful refresh proves the grant still works, so the connector is marked
    healthy as before. It does not prove a failed health check has been fixed:
    when the connector was not already healthy, its last check time is cleared so
    readiness asks for a new check instead of reporting the old one as recent.
    """
    if str(config.health_status or "").lower() != "healthy":
        config.last_health_check = None
    config.credentials_encrypted = {"_encrypted": encrypted}
    config.health_status = "healthy"
    config.credential_version = int(getattr(config, "credential_version", 1) or 1) + 1


@app.task(name="core.tasks.token_refresh.refresh_expiring_tokens")
def refresh_expiring_tokens() -> dict:
    """Celery-compatible sync entry point."""
    return run_async(_refresh_all())


async def _refresh_all() -> dict:
    from sqlalchemy import select, text

    from core.connectors.cache_invalidation import publish_connector_invalidation
    from core.database import async_session_factory, get_tenant_session
    from core.models.company import Company
    from core.models.connector import Connector
    from core.models.connector_config import ConnectorConfig
    from core.models.tenant import Tenant

    refreshed = 0
    failed = 0
    skipped = 0
    threshold = datetime.now(UTC) + timedelta(minutes=30)

    # ConnectorConfig is FORCE-RLS protected.  Enumerate the tenant catalog,
    # then enter every exact global/company context instead of relying on a
    # raw cross-tenant ConnectorConfig scan that would return no rows.
    async with async_session_factory() as session:
        # A maintenance role that cannot bypass Tenant RLS must fail loudly;
        # silently enumerating zero tenants would leave every token stale.
        await session.execute(text("SET LOCAL row_security = off"))
        tenant_ids = list((await session.scalars(select(Tenant.id))).all())

    configs: list[ConnectorConfig] = []
    deleted_by_tenant: dict[Any, set[str]] = {}
    for tenant_id in tenant_ids:
        async with get_tenant_session(tenant_id) as session:
            deleted_names = set(
                (
                    await session.scalars(
                        select(Connector.name).where(
                            Connector.tenant_id == tenant_id,
                            Connector.status == "deleted",
                        )
                    )
                ).all()
            )
            deleted_by_tenant[tenant_id] = {str(n).strip().lower() for n in deleted_names if n}
            company_ids = list(
                (
                    await session.scalars(
                        select(Company.id).where(Company.tenant_id == tenant_id)
                    )
                ).all()
            )
            configs.extend(
                list(
                    (
                        await session.scalars(
                            select(ConnectorConfig).where(
                                ConnectorConfig.tenant_id == tenant_id,
                                ConnectorConfig.company_id.is_(None),
                            )
                        )
                    ).all()
                )
            )
        for company_id in company_ids:
            async with get_tenant_session(tenant_id, company_id) as session:
                configs.extend(
                    list(
                        (
                            await session.scalars(
                                select(ConnectorConfig).where(
                                    ConnectorConfig.tenant_id == tenant_id,
                                    ConnectorConfig.company_id == company_id,
                                )
                            )
                        ).all()
                    )
                )

    for cc in configs:
        try:
            # Tier 1: never keep refreshing credentials for soft-deleted or revoked connectors.
            if (
                str(getattr(cc, "status", "") or "").lower() in {"deleted", "revoked", "disabled"}
                or str(cc.connector_name or "").strip().lower() in deleted_by_tenant.get(cc.tenant_id, set())
            ):
                skipped += 1
                continue

            creds = cc.credentials_encrypted
            if isinstance(creds, str):
                creds = json.loads(creds)
            if not isinstance(creds, dict):
                skipped += 1
                continue

            # Unwrap if envelope-encrypted
            if "_encrypted" in creds:
                from core.crypto import connector_config_aad, decrypt_for_tenant_async

                try:
                    raw_plain = await decrypt_for_tenant_async(
                        creds["_encrypted"],
                        tenant_id=cc.tenant_id,
                        aad=connector_config_aad(cc.tenant_id, cc.company_id, cc.connector_name),
                    )
                    creds = json.loads(raw_plain)
                # enterprise-gate: broad-except-ok reason=token-refresh-skips-undecryptable-credential
                except Exception:
                    skipped += 1
                    continue
            if isinstance(creds, dict):
                creds = {**(cc.config or {}), **creds}

            refresh_token = creds.get("refresh_token", "")
            token_url = _canonical_refresh_token_url(cc.connector_name, creds)
            client_id = creds.get("client_id", "")
            client_secret = creds.get("client_secret", "")
            expires_at_str = creds.get("expires_at", "")

            if not refresh_token or not token_url:
                skipped += 1
                continue

            # Check if token is expiring soon
            if expires_at_str:
                try:
                    exp = datetime.fromisoformat(expires_at_str.replace("Z", "+00:00"))
                    if exp > threshold:
                        skipped += 1  # not expiring yet
                        continue
                except (ValueError, TypeError):
                    pass  # can't parse — try to refresh anyway

            # Refresh the token
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    token_url,
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                )
                resp.raise_for_status()
                token_data = resp.json()

            new_access = token_data.get("access_token", "")
            # Providers may return ``"refresh_token": null`` (present-but-null);
            # ``.get(key, default)`` would store None and break the next cycle.
            new_refresh = token_data.get("refresh_token") or refresh_token
            new_expires_in = token_data.get("expires_in", 3600)
            new_expires_at = (
                datetime.now(UTC) + timedelta(seconds=int(new_expires_in))
            ).isoformat()

            if not new_access:
                failed += 1
                continue

            # Update credentials
            creds["access_token"] = new_access
            creds["refresh_token"] = new_refresh
            creds["expires_at"] = new_expires_at

            # Re-encrypt with AAD context binding and store
            from core.crypto import connector_config_aad, encrypt_for_tenant

            aad = connector_config_aad(cc.tenant_id, cc.company_id, cc.connector_name)
            encrypted = await encrypt_for_tenant(json.dumps(creds), cc.tenant_id, aad=aad)

            new_version: int | None = None
            async with get_tenant_session(cc.tenant_id, cc.company_id) as write_session:
                from sqlalchemy import select as _sel

                row = await write_session.execute(
                    _sel(ConnectorConfig).where(
                        ConnectorConfig.id == cc.id,
                        ConnectorConfig.tenant_id == cc.tenant_id,
                        (
                            ConnectorConfig.company_id == cc.company_id
                            if cc.company_id is not None
                            else ConnectorConfig.company_id.is_(None)
                        ),
                    )
                )
                fresh = row.scalar_one_or_none()
                if fresh and str(getattr(fresh, "status", "") or "").lower() not in {"deleted", "revoked", "disabled"}:
                    _store_refreshed_credentials(fresh, encrypted)
                    new_version = int(getattr(fresh, "credential_version", 1) or 1)

            if new_version is not None:
                await publish_connector_invalidation(
                    str(cc.tenant_id),
                    cc.connector_name,
                    company_id=str(cc.company_id) if cc.company_id else None,
                    credential_version=new_version,
                )

            refreshed += 1
            logger.info(
                "token_refreshed",
                connector=cc.connector_name,
                tenant_id=str(cc.tenant_id),
                new_expires_at=new_expires_at,
            )
        # enterprise-gate: broad-except-ok reason=token-refresh-marks-connector-unhealthy-on-failure
        except Exception as exc:
            failed += 1
            try:
                async with get_tenant_session(cc.tenant_id, cc.company_id) as write_session:
                    from sqlalchemy import select as _sel

                    row = await write_session.execute(
                        _sel(ConnectorConfig).where(
                            ConnectorConfig.id == cc.id,
                            ConnectorConfig.tenant_id == cc.tenant_id,
                            (
                                ConnectorConfig.company_id == cc.company_id
                                if cc.company_id is not None
                                else ConnectorConfig.company_id.is_(None)
                            ),
                        )
                    )
                    fresh = row.scalar_one_or_none()
                    if fresh:
                        fresh.health_status = "unhealthy"
                        fresh.sync_error = type(exc).__name__
            # enterprise-gate: broad-except-ok reason=token-refresh-health-update-failure-is-logged
            except Exception:
                logger.warning(
                    "token_refresh_health_status_update_failed",
                    connector=cc.connector_name,
                    tenant_id=str(cc.tenant_id),
                )
            logger.warning(
                "token_refresh_failed",
                connector=cc.connector_name,
                tenant_id=str(cc.tenant_id),
                error_type=type(exc).__name__,
            )

    summary = {"refreshed": refreshed, "failed": failed, "skipped": skipped}
    logger.info("token_refresh_run", **summary)
    return summary
