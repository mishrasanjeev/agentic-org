"""Internal C6Z Seller Commerce Agent runtime vertical endpoints."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import delete, select

from api.deps import get_current_tenant, require_tenant_admin
from api.route_metadata import route_meta
from core.commerce.arbiter import (
    ArbiterContext,
    ConsentEvidence,
    Decision,
    MandateEvidence,
    PassportEvidence,
    amount_minor_units,
    artifact_evidence_from_records,
    binding_payload,
    decide,
    merchant_limits_from_config,
)
from core.commerce.arbiter_grantex import countersign_decision
from core.commerce.arbiter_store import (
    DecisionRefusedError,
    decision_refusal_blocker,
    escalate_refusal,
    persist_decision,
    refusal_blocker,
    require_allow_decision,
)
from core.commerce.c6z_runtime_vertical import (
    C6Z_ARTIFACT_FAMILIES,
    CATALOG_UPLOAD_SOURCE_SYSTEM,
    DEMO_SOURCE_SYSTEM,
    GRANTEX_AUTHORITY_ENV_VARS,
    PLURAL_PINE_ENV_VARS,
    SHOPIFY_CATALOG_MAX_PAGES,
    SHOPIFY_CATALOG_PAGE_SIZE,
    SHOPIFY_ENV_VARS,
    C6ZRuntimeValidationError,
    ShopifyAdminGraphQLClient,
    ShopifyCredentials,
    answer_product_question_from_cache,
    build_bridge_contract_response,
    build_buyer_surface_bridge_matrix,
    build_cache_record_from_grantex_artifact,
    build_grantex_authority_request_payload,
    build_seller_onboarding_packet,
    build_shopify_connector_evidence,
    evaluate_runtime_cache_record,
    fetch_grantex_artifact_replay,
    generate_protocol_adapter_payloads,
    prepare_purchase_or_mandate_handoff,
    resolve_env,
    resolve_shopify_credentials,
    runtime_source_systems,
    select_protocol_adapter_payload,
    send_grantex_authority_request,
    shopify_webhook_idempotency_key,
    verify_plural_pine_mandate_capability,
    verify_shopify_webhook_hmac,
    verify_telegram_webhook_secret,
    verify_whatsapp_webhook_signature,
)
from core.commerce.catalog_upload import (
    CatalogUploadError,
    build_catalog_upload_evidence,
    rows_from_products,
    uploaded_at_of,
)
from core.commerce.ledger import record_commerce_event, record_commerce_event_in_own_transaction
from core.commerce.merchant_keys import active_key_record, add_active_key, new_merchant_key_record
from core.commerce.oacp_artifacts import (
    DurableOacpArtifactCacheRepository,
    OacpArtifactCacheRepositoryQuery,
    OacpArtifactScope,
)
from core.commerce.oacp_demo_merchant import build_demo_connector_evidence, demo_sourced, demo_tenant_marked
from core.commerce.oacp_grantex_trust import (
    OacpGrantexArtifactVerifier,
    default_oacp_grantex_verifier,
    split_grantex_artifact,
)
from core.commerce.oacp_merchant_config import (
    MerchantCommerceConfigError,
    merchant_config_id,
    merchant_config_readiness,
    normalize_merchant_commerce_config,
)
from core.commerce.offline_pos_bridge import (
    OfflinePosBridgeError,
    build_offline_pos_confirmation_intake,
    build_offline_pos_handoff_packet,
    reconcile_offline_pos_confirmation,
    simulate_offline_pos_confirmation,
    verify_offline_pos_callback_signature,
)
from core.commerce.ucp.catalog import usable_artifact_ids
from core.commerce.ucp.items import newest_per_source
from core.commerce.ucp.profile import build_profile, merchant_serve_state
from core.commerce.ucp.state import (
    attested_host,
    carry_ucp_state,
    public_discovery_opt_in,
    public_publishing_view,
    ucp_state,
    with_ucp_state,
)
from core.commerce.ucp.store import load_shared_cache_records
from core.commerce.ucp.versions import configured_ucp_versions, current_ucp_version
from core.config import arbiter_require_verified_authority_enabled, oacp_verify_strict_enabled, settings
from core.crypto import encrypt_for_tenant
from core.crypto.tenant_secrets import connector_config_aad, decrypt_for_tenant, decrypt_for_tenant_async
from core.database import get_tenant_session
from core.models.commerce_c6z_runtime import (
    C6ZConnectorEvidenceRow,
    C6ZMerchantCommerceConfigRow,
    C6ZOfflinePosConfirmationRow,
    C6ZOfflinePosHandoffPacketRow,
    C6ZProviderCapabilityEvidenceRow,
    C6ZSellerOnboardingPacketRow,
)
from core.models.connector_config import ConnectorConfig
from core.rbac import has_admin_scope
from core.security.egress import (
    EgressValidationError,
    build_pinned_async_transport,
    validate_public_url,
    validate_public_url_async,
)

logger = logging.getLogger(__name__)
_REAL_DECRYPT_FOR_TENANT = decrypt_for_tenant

router = APIRouter(
    prefix="/commerce/runtime",
    tags=["Commerce Runtime"],
    dependencies=[require_tenant_admin],
)

MERCHANT_COMMERCE_CONFIG_SCOPE = "commerce.merchant_config.write"


def _oacp_artifact_verifier() -> OacpGrantexArtifactVerifier:
    """The Grantex OACP verifier pinned to configuration (tests replace this)."""
    return default_oacp_grantex_verifier()


def require_merchant_commerce_config_write(request: Request) -> None:
    scopes = set(getattr(request.state, "scopes", []) or [])
    if MERCHANT_COMMERCE_CONFIG_SCOPE in scopes or has_admin_scope(scopes):
        return
    raise HTTPException(403, f"Missing scope: {MERCHANT_COMMERCE_CONFIG_SCOPE}")


merchant_config_router = APIRouter(
    prefix="/commerce/runtime",
    tags=["Commerce Runtime"],
    dependencies=[Depends(require_merchant_commerce_config_write)],
)

WHATSAPP_BRIDGE_ENV_VARS: tuple[str, ...] = (
    "WHATSAPP_BUSINESS_ACCESS_TOKEN",
    "WHATSAPP_BUSINESS_PHONE_NUMBER_ID",
    "WHATSAPP_WEBHOOK_VERIFY_TOKEN",
    "WHATSAPP_APP_SECRET",
)
TELEGRAM_BRIDGE_ENV_VARS: tuple[str, ...] = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET_TOKEN")
OFFLINE_POS_HANDOFF_BLOCKED_ACTION = (
    "Offline POS handoff packet could not be created. Refresh OACP source artifacts and retry."
)


class SellerOnboardingPacketCreate(BaseModel):
    merchant_id: str = Field(min_length=1)
    seller_agent_id: str = Field(min_length=1)
    merchant_display_name: str = Field(min_length=1)
    shopify_shop_domain: str | None = None
    public_brand_profile: dict[str, Any] = Field(default_factory=dict)
    commerce_categories: list[str] = Field(min_length=1)
    requested_grantex_authority_scope: dict[str, Any] = Field(default_factory=dict)
    artifact_cache_scope: dict[str, Any] = Field(default_factory=dict)
    source_freshness_policy: dict[str, Any] = Field(default_factory=dict)
    permitted_sync_actions: list[str] = Field(default_factory=list)
    channel_capability_preferences: dict[str, bool] = Field(default_factory=dict)
    payment_mandate_rail_preference: str = "plural_pine_p3p"
    connector_metadata: dict[str, Any] = Field(default_factory=dict)


class MerchantCommerceConfigUpsert(BaseModel):
    seller_agent_id: str | None = None
    merchant_display_name: str = Field(min_length=1)
    public_brand_profile: dict[str, Any] = Field(default_factory=dict)
    commerce_categories: list[str] = Field(min_length=1)
    source_connectors: list[dict[str, Any]] = Field(min_length=1)
    buyer_channels: dict[str, Any] = Field(default_factory=dict)
    payment_providers: list[dict[str, Any]] = Field(default_factory=list)
    offline_pos_stores: list[dict[str, Any]] = Field(default_factory=list)
    public_publishing: dict[str, Any] = Field(default_factory=dict)
    source_freshness_policy: dict[str, Any] = Field(default_factory=dict)
    provider_policy: dict[str, Any] = Field(default_factory=dict)
    status: str = "configured"
    sync_onboarding_packet: bool = True


class ShopifySyncRequest(BaseModel):
    packet_id: str
    page_size: int = Field(default=SHOPIFY_CATALOG_PAGE_SIZE, ge=1, le=100)
    max_pages: int = Field(default=SHOPIFY_CATALOG_MAX_PAGES, ge=1, le=SHOPIFY_CATALOG_MAX_PAGES)
    currency: str | None = None


class ShopifyConnectorCredentialRequest(BaseModel):
    merchant_id: str = Field(min_length=1)
    shop_domain: str = Field(min_length=1)
    api_version: str = "2026-04"
    admin_access_token: str | None = None
    oauth_code: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    redirect_uri: str | None = None
    validate_read: bool = True
    # The signing secret Shopify shows under Settings > Notifications > Webhooks (or the custom
    # app's API secret key for webhooks the app registers). Kept when a later save omits it.
    webhook_secret: str | None = Field(default=None, min_length=16, max_length=256)


class GrantexAuthorityRequest(BaseModel):
    packet_id: str
    evidence_id: str


class CacheArtifactsRequest(BaseModel):
    artifacts: list[dict[str, Any]]
    buyer_agent_id: str | None = None


class RefreshArtifactsRequest(BaseModel):
    merchant_id: str = Field(min_length=1, max_length=160)
    seller_agent_id: str = Field(min_length=1, max_length=160)
    buyer_agent_id: str | None = None


class BuyerQuestionRequest(BaseModel):
    merchant_id: str
    seller_agent_id: str | None = None
    buyer_agent_id: str | None = None
    question: str = Field(min_length=1)
    action_intent: str = "non_binding_preview"
    grantex_available: bool = True


class BridgeAskRequest(BaseModel):
    merchant_id: str
    seller_agent_id: str
    buyer_agent_id: str | None = None
    question: str = Field(min_length=1)
    channel: str = "web"
    action_intent: str = "non_binding_preview"
    grantex_available: bool = False


class MandateCapabilityRequest(BaseModel):
    merchant_id: str
    seller_agent_id: str | None = None
    buyer_agent_id: str | None = None
    capability_type: str = "mandate_capability"


class BuyerAuthorityEvidence(BaseModel):
    """The buyer's mandate, consent and Commerce Passport references the arbiter decides on.

    Caller-asserted until Grantex-signed mandates land (Phase 4): each value is
    sealed into the ledger as evidence, never treated as a credential.
    """

    model_config = ConfigDict(extra="forbid")

    mandate_ref: str | None = Field(default=None, max_length=200)
    mandate_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    mandate_expires_at: AwareDatetime | None = None
    consent_ref: str | None = Field(default=None, max_length=200)
    consent_status: str | None = Field(default=None, max_length=40)
    passport_ref: str | None = Field(default=None, max_length=200)
    passport_max_amount_minor_units: int | None = Field(default=None, ge=0)
    passport_currency: str | None = Field(default=None, min_length=3, max_length=3)
    passport_expires_at: AwareDatetime | None = None


class PurchasePreparationRequest(BaseModel):
    merchant_id: str = Field(min_length=1)
    seller_agent_id: str = Field(min_length=1)
    buyer_agent_id: str | None = None
    product_ref_or_query: str = Field(min_length=1)
    variant_id: str | None = None
    quantity: int = Field(default=1, ge=1, le=100)
    idempotency_key: str | None = None
    grantex_available: bool = True
    buyer_authority: BuyerAuthorityEvidence | None = None
    # An allow decision for this exact handoff (from an earlier call); consumed once.
    decision_id: str | None = Field(default=None, min_length=1, max_length=80)
    # Deprecated: accepted for one release and ignored. Live execution now
    # needs an allow decision_id (core/commerce/arbiter.py).
    live_execution_approved: bool | None = None


class OfflinePosHandoffRequest(BaseModel):
    merchant_id: str = Field(min_length=1)
    seller_agent_id: str = Field(min_length=1)
    buyer_agent_id: str | None = None
    buyer_session_ref: str = Field(min_length=1)
    product_ref_or_query: str = Field(min_length=1)
    variant_id: str | None = None
    quantity: int = Field(default=1, ge=1, le=100)
    store_id: str = Field(min_length=1)
    pos_location: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = None
    grantex_available: bool = True
    expiry_minutes: int = Field(default=15, ge=1, le=60)
    buyer_authority: BuyerAuthorityEvidence | None = None
    # An allow decision for this exact POS packet (from an earlier call); consumed once.
    decision_id: str | None = Field(default=None, min_length=1, max_length=80)


class OfflinePosConfirmationRequest(BaseModel):
    packet_id: str = Field(min_length=1)
    confirmation_status: str = Field(min_length=1)
    final_price: str | None = None
    currency: str | None = None
    provider_pos_evidence_ref: str | None = None
    receipt_evidence_ref: str | None = None
    inventory_refresh_required: bool | None = None
    artifact_refresh_required: bool | None = None


class OfflinePosSimulatorRequest(BaseModel):
    packet_id: str = Field(min_length=1)
    confirmation_status: str = "accepted"
    final_price: str | None = None


@router.post("/seller-agents/onboarding-packets")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.seller_agents.write",
    rate_limit="commerce-runtime-write",
    idempotency="deterministic-seller-onboarding-packet-id",
    audit_event="commerce.runtime.seller_onboarding_packet.create",
)
async def create_seller_onboarding_packet(
    body: SellerOnboardingPacketCreate,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    packet = _build_packet_from_body(body, tenant_id)
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        row = await session.get(C6ZSellerOnboardingPacketRow, packet["packet_id"])
        previous_status = None if row is None else row.status
        if row is None:
            row = C6ZSellerOnboardingPacketRow(packet_id=packet["packet_id"])
            session.add(row)
        _apply_packet(row, packet)
        config = _merchant_config_from_packet(packet)
        readiness = merchant_config_readiness(config)
        config_row = await session.get(C6ZMerchantCommerceConfigRow, config["config_id"])
        new_config = config_row is None
        if config_row is None:
            config_row = C6ZMerchantCommerceConfigRow(config_id=config["config_id"])
            session.add(config_row)
        _apply_merchant_config(config_row, config, readiness)
        if new_config:
            await _provision_ucp_key_at_onboarding(config_row, tenant_id)
        if previous_status in {
            "sync_ready",
            "synced",
            "authority_requested",
            "artifacts_cached",
            "cache_refresh_needed",
            "blocked_missing_credentials",
            "blocked_grantex_unavailable",
        }:
            row.status = previous_status
        await record_commerce_event(
            session,
            tenant_id=tenant_id,
            event="commerce.runtime.seller_onboarding_packet.create",
            outcome="success",
            merchant_id=body.merchant_id,
            seller_agent_id=body.seller_agent_id,
            buyer_agent_id=None,
            payload=packet,
            resource_id=packet["packet_id"],
        )
    return {"packet": packet, "stored": True}


@router.get("/seller-agents/onboarding-packets/{packet_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.seller_agents.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="commerce.runtime.seller_onboarding_packet.read",
)
async def get_seller_onboarding_packet(
    packet_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        row = await session.get(C6ZSellerOnboardingPacketRow, packet_id)
        if row is None or row.tenant_id != tenant_id:
            raise HTTPException(404, "Seller Commerce Agent onboarding packet not found")
        return {"packet": _row_to_packet(row)}


@merchant_config_router.put("/merchant-configs/{merchant_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.merchant_config.write",
    rate_limit="commerce-runtime-write",
    idempotency="tenant-merchant-seller-config-upsert",
    audit_event="commerce.runtime.merchant_config.upsert",
)
async def upsert_merchant_commerce_config(
    merchant_id: str,
    body: MerchantCommerceConfigUpsert,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    seller_scope = body.seller_agent_id or _default_seller_agent_id(merchant_id)
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        row = await session.get(C6ZMerchantCommerceConfigRow, merchant_config_id(tenant_id, merchant_id, seller_scope))
        # A save changes the policy keys it sends; keys it leaves out (arbiter limits, ucp, acp,
        # executor settings) survive, and a key sent as null is removed.
        stored_policy = (row.provider_policy or {}) if row is not None else {}
        body = body.model_copy(update={"provider_policy": merge_provider_policy(stored_policy, body.provider_policy)})
        config = _normalize_merchant_config_from_body(tenant_id=tenant_id, merchant_id=merchant_id, body=body)
        readiness = merchant_config_readiness(config)
        new_config = row is None
        if row is None:
            row = C6ZMerchantCommerceConfigRow(config_id=config["config_id"])
            session.add(row)
        _apply_merchant_config(row, config, readiness)
        if new_config:
            await _provision_ucp_key_at_onboarding(row, tenant_id)
        packet: dict[str, Any] | None = None
        primary_source = _primary_source_connector(config)
        if body.sync_onboarding_packet and primary_source.get("connector_type") in runtime_source_systems():
            packet = _build_packet_from_merchant_config(config)
            packet_row = await session.get(C6ZSellerOnboardingPacketRow, packet["packet_id"])
            previous_status = None if packet_row is None else packet_row.status
            if packet_row is None:
                packet_row = C6ZSellerOnboardingPacketRow(packet_id=packet["packet_id"])
                session.add(packet_row)
            _apply_packet(packet_row, packet)
            if previous_status in {
                "sync_ready",
                "synced",
                "authority_requested",
                "artifacts_cached",
                "cache_refresh_needed",
                "blocked_missing_credentials",
                "blocked_grantex_unavailable",
            }:
                packet_row.status = previous_status
        await record_commerce_event(
            session,
            tenant_id=tenant_id,
            event="commerce.runtime.merchant_config.upsert",
            outcome="success",
            merchant_id=merchant_id,
            seller_agent_id=config.get("seller_agent_id"),
            buyer_agent_id=None,
            payload=config,
            resource_id=config["config_id"],
        )
    return {
        "status": "merchant_config_saved",
        "config": config,
        "readiness": readiness,
        "synced_onboarding_packet": packet is not None,
        "packet_id": packet["packet_id"] if packet is not None else None,
        "onboarding_packet_sync_blocker": (
            None
            if packet is not None
            else "runtime onboarding packet sync supports Shopify and catalog upload source connectors only"
        ),
        "allowed_to_execute": False,
        "no_payment_execution": True,
        "non_authoritative_for_transaction": True,
    }


@merchant_config_router.get("/merchant-configs/{merchant_id}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.merchant_config.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="commerce.runtime.merchant_config.read",
)
async def get_merchant_commerce_config(
    merchant_id: str,
    seller_agent_id: str | None = None,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    row = await _load_merchant_config_row(
        tenant_id=tenant_id,
        merchant_id=merchant_id,
        seller_agent_id=seller_agent_id,
    )
    if row is None:
        return {
            "status": "not_configured",
            "tenant_id": tenant_id,
            "merchant_id": merchant_id,
            "seller_agent_id": seller_agent_id or _default_seller_agent_id(merchant_id),
            "template": _merchant_config_template(tenant_id, merchant_id, seller_agent_id),
            "allowed_to_execute": False,
            "no_payment_execution": True,
            "non_authoritative_for_transaction": True,
        }
    config = _row_to_merchant_config(row)
    return {
        "status": "configured",
        "config": config,
        "readiness": row.readiness or merchant_config_readiness(config),
        "allowed_to_execute": False,
        "no_payment_execution": True,
        "non_authoritative_for_transaction": True,
    }


@merchant_config_router.get("/merchant-configs/{merchant_id}/readiness")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.merchant_config.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="commerce.runtime.merchant_config.readiness",
)
async def get_merchant_commerce_config_readiness(
    merchant_id: str,
    seller_agent_id: str | None = None,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    row = await _load_merchant_config_row(
        tenant_id=tenant_id,
        merchant_id=merchant_id,
        seller_agent_id=seller_agent_id,
    )
    if row is None:
        return {
            "status": "not_configured",
            "tenant_id": tenant_id,
            "merchant_id": merchant_id,
            "seller_agent_id": seller_agent_id or _default_seller_agent_id(merchant_id),
            "next_action": "Save merchant commerce config before publishing or syncing.",
            "allowed_to_execute": False,
            "no_payment_execution": True,
            "non_authoritative_for_transaction": True,
        }
    config = _row_to_merchant_config(row)
    return row.readiness or merchant_config_readiness(config)


@router.post("/seller-agents/connectors/shopify/credentials")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.shopify.credentials.write",
    rate_limit="commerce-runtime-write",
    idempotency="merchant-shopify-credential-upsert",
    audit_event="commerce.runtime.shopify.credentials.upsert",
)
async def upsert_shopify_connector_credentials(
    body: ShopifyConnectorCredentialRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    return await save_shopify_connector_credentials(body, tenant_id=tenant_id)


async def save_shopify_connector_credentials(
    body: ShopifyConnectorCredentialRequest, *, tenant_id: str, keep_saved_token: bool = False
) -> dict[str, Any]:
    """Validate the merchant's Shopify credentials and store them encrypted in the tenant vault.

    ``keep_saved_token`` (the merchant setup page): a save with the token left blank and no OAuth
    material reuses the merchant's saved token, only to reconnect the same store
    (``_saved_shopify_credentials``). Shopify shows an Admin API token once, so adding the webhook
    signing secret later must not need it again.
    """
    tid = _tenant_uuid(tenant_id)
    token_left_blank = not (body.admin_access_token or "").strip() and not any(
        (body.oauth_code, body.client_id, body.client_secret)
    )
    if keep_saved_token and token_left_blank:
        credentials, credential_source, granted_scopes = await _saved_shopify_credentials(tid, body)
    else:
        credentials, credential_source, granted_scopes = await _resolve_submitted_shopify_credentials(body)
    if body.validate_read:
        await _validate_shopify_read_credentials(credentials)

    connector_name = _shopify_connector_config_name(body.merchant_id)
    webhook_secret = (body.webhook_secret or "").strip()
    if not webhook_secret:
        async with get_tenant_session(tid) as session:
            previous = await _load_shopify_connector_config_row(session, tid, body.merchant_id)
        if previous is not None and previous.connector_name == connector_name:
            # Same store: keep the stored signing secret. A different store needs its own.
            if (previous.config or {}).get("shop_domain") == credentials.shop_domain:
                webhook_secret = _stored_shopify_webhook_secret(previous)
    secret_fields = {
        "admin_access_token": credentials.admin_access_token,
        "shop_domain": credentials.shop_domain,
        "api_version": credentials.api_version,
        "credential_source": credential_source,
    }
    if webhook_secret:
        secret_fields["webhook_secret"] = webhook_secret
    encrypted = await encrypt_for_tenant(
        json.dumps(secret_fields),
        tid,
        aad=connector_config_aad(tid, None, connector_name),
    )
    config = {
        "merchant_id": body.merchant_id,
        "shop_domain": credentials.shop_domain,
        "api_version": credentials.api_version,
        "connector_type": "shopify",
        "connector_mode": "read_only",
        "credential_source": credential_source,
        "granted_scopes": granted_scopes,
        "raw_payload_stored": False,
        "allowed_to_execute": False,
        "no_payment_execution": True,
        "no_public_discovery_enablement": True,
        "non_authoritative_for_transaction": True,
        "configured_by": "commerce_runtime",
        "configured_at": _now_iso(),
        "webhook_secret_configured": bool(webhook_secret),
    }
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(ConnectorConfig).where(
                ConnectorConfig.tenant_id == tid,
                ConnectorConfig.company_id.is_(None),
                ConnectorConfig.connector_name == connector_name,
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            row = ConnectorConfig(
                tenant_id=tid,
                company_id=None,
                connector_name=connector_name,
                display_name=f"Shopify read-only - {body.merchant_id}",
                auth_type="shopify_admin_api",
                credentials_encrypted={"_encrypted": encrypted},
                config=config,
                status="configured",
                health_status="healthy" if body.validate_read else "unknown",
                last_health_check=datetime.now(tz=UTC) if body.validate_read else None,
            )
            session.add(row)
        else:
            row.display_name = f"Shopify read-only - {body.merchant_id}"
            row.auth_type = "shopify_admin_api"
            row.credentials_encrypted = {"_encrypted": encrypted}
            row.config = config
            row.status = "configured"
            row.health_status = "healthy" if body.validate_read else "unknown"
            row.last_health_check = datetime.now(tz=UTC) if body.validate_read else row.last_health_check
            row.sync_error = None
        packets = (
            await session.scalars(
                select(C6ZSellerOnboardingPacketRow).where(
                    C6ZSellerOnboardingPacketRow.tenant_id == tenant_id,
                    C6ZSellerOnboardingPacketRow.merchant_id == body.merchant_id,
                    C6ZSellerOnboardingPacketRow.status.in_(
                        (
                            "draft",
                            "received",
                            "blocked_missing_credentials",
                            "cache_refresh_needed",
                        )
                    ),
                )
            )
        ).all()
        for packet in packets:
            packet.status = "sync_ready"
        await _upsert_shopify_source_in_merchant_config(
            session=session,
            tenant_id=tenant_id,
            merchant_id=body.merchant_id,
            shop_domain=credentials.shop_domain,
            api_version=credentials.api_version,
            credential_ref=connector_name,
        )
        await record_commerce_event(
            session,
            tenant_id=tenant_id,
            event="commerce.runtime.shopify.credentials.upsert",
            outcome="success",
            merchant_id=body.merchant_id,
            seller_agent_id=None,
            buyer_agent_id=None,
            payload=config,
            resource_id=connector_name,
        )
    return {
        "status": "shopify_connector_configured",
        "merchant_id": body.merchant_id,
        "connector_name": connector_name,
        "shop_domain": credentials.shop_domain,
        "api_version": credentials.api_version,
        "credential_source": credential_source,
        "validated": body.validate_read,
        "webhook_status": "configured" if webhook_secret else "blocked_missing_webhook_secret",
        "webhook_path": shopify_webhook_path(tenant_id, body.merchant_id),
        "credential_values_redacted": True,
        "raw_payload_stored": False,
        "allowed_to_execute": False,
        "no_payment_execution": True,
        "no_public_discovery_enablement": True,
        "non_authoritative_for_transaction": True,
    }


@router.get("/seller-agents/connectors/shopify/status")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.shopify.credentials.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="commerce.runtime.shopify.credentials.read",
)
async def get_shopify_connector_status(
    merchant_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    tid = _tenant_uuid(tenant_id)
    latest_evidence: C6ZConnectorEvidenceRow | None = None
    async with get_tenant_session(tid) as session:
        row = await _load_shopify_connector_config_row(session, tid, merchant_id)
        if row is not None:
            latest_evidence = (
                await session.execute(
                    select(C6ZConnectorEvidenceRow)
                    .where(
                        C6ZConnectorEvidenceRow.tenant_id == tenant_id,
                        C6ZConnectorEvidenceRow.merchant_id == merchant_id,
                    )
                    .order_by(C6ZConnectorEvidenceRow.synced_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
    webhook_path = shopify_webhook_path(tenant_id, merchant_id)
    if row is None:
        return {
            "status": "not_configured",
            "merchant_id": merchant_id,
            "connected": False,
            "webhook_status": "blocked_missing_webhook_secret",
            "webhook_missing_env_vars": [],
            "webhook_path": webhook_path,
            "credential_values_redacted": True,
            "allowed_to_execute": False,
            "non_authoritative_for_transaction": True,
        }
    config = row.config or {}
    return {
        "status": row.status,
        "health_status": row.health_status or "unknown",
        "connected": row.status == "configured",
        "merchant_id": merchant_id,
        "connector_name": row.connector_name,
        "shop_domain": config.get("shop_domain"),
        "api_version": config.get("api_version"),
        "connector_mode": config.get("connector_mode", "read_only"),
        "granted_scopes": config.get("granted_scopes") or [],
        "last_sync_at": None
        if latest_evidence is None
        else latest_evidence.synced_at.isoformat().replace("+00:00", "Z"),
        "last_sync_evidence_id": None if latest_evidence is None else latest_evidence.evidence_id,
        "last_sync_product_count": None if latest_evidence is None else latest_evidence.product_count,
        "last_sync_variant_count": None if latest_evidence is None else latest_evidence.variant_count,
        "last_error": row.sync_error,
        "webhook_status": "configured" if config.get("webhook_secret_configured") else "blocked_missing_webhook_secret",
        "webhook_missing_env_vars": [],
        "webhook_path": webhook_path,
        "redacted_credential_ref": row.connector_name,
        "credential_values_redacted": True,
        "raw_payload_stored": False,
        "allowed_to_execute": False,
        "no_payment_execution": True,
        "no_public_discovery_enablement": True,
        "non_authoritative_for_transaction": True,
    }


@router.post("/seller-agents/shopify/sync")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.shopify.sync",
    rate_limit="connector-bulk",
    idempotency="packet-id-and-shopify-source-snapshot",
    audit_event="commerce.runtime.shopify.sync",
)
async def sync_shopify_read_only(
    body: ShopifySyncRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    return await _sync_shopify_packet(
        tenant_id=tenant_id,
        packet_id=body.packet_id,
        page_size=body.page_size,
        max_pages=body.max_pages,
        currency=body.currency,
    )


async def _sync_shopify_packet(
    *,
    tenant_id: str,
    packet_id: str,
    page_size: int,
    max_pages: int,
    currency: str | None,
    mark_blocked: bool = True,
) -> dict[str, Any]:
    """The read-only Shopify sync of one packet (the sync route, and the artifact refresh when evidence is old).

    ``mark_blocked=False`` (the scheduled catalog sync) leaves the packet's status as it is when
    the credentials cannot be read: a background read never takes a listed shop offline.
    """
    blocked_exc: HTTPException | None = None
    evidence: dict[str, Any] | None = None
    credentials: ShopifyCredentials | None = None
    credential_source = "unknown"
    read_limit_reached = False
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        packet_row = await session.get(C6ZSellerOnboardingPacketRow, packet_id)
        if packet_row is None or packet_row.tenant_id != tenant_id:
            raise HTTPException(404, "Seller Commerce Agent onboarding packet not found")
        packet = _row_to_packet(packet_row)
        try:
            credentials, credential_source = await _resolve_shopify_credentials_for_packet(
                session=session,
                tenant_id=_tenant_uuid(tenant_id),
                packet=packet,
            )
        except HTTPException as exc:
            if mark_blocked:
                packet_row.status = "blocked_missing_credentials"
            blocked_exc = exc
        if blocked_exc is None:
            if credentials is None:
                raise HTTPException(status_code=500, detail="Shopify credentials were not resolved")
            client = ShopifyAdminGraphQLClient(credentials)
            try:
                products = await client.fetch_products(page_size=page_size, max_pages=max_pages)
            except (httpx.HTTPError, C6ZRuntimeValidationError) as exc:
                raise HTTPException(status_code=502, detail=f"Shopify read-only sync failed: {exc}") from exc
            read_limit_reached = bool(getattr(client, "read_limit_reached", False))
            now_iso = _now_iso()
            evidence = build_shopify_connector_evidence(
                packet=packet,
                products=products,
                synced_at=now_iso,
                source_observed_at=now_iso,
                currency=currency,
            )
            row = await session.get(C6ZConnectorEvidenceRow, evidence["evidence_id"])
            if row is None:
                row = C6ZConnectorEvidenceRow(evidence_id=evidence["evidence_id"])
                session.add(row)
            _apply_evidence(row, evidence, hmac_verified=False)
            packet_row.status = "synced"
        await record_commerce_event(
            session,
            tenant_id=tenant_id,
            event="commerce.runtime.shopify.sync",
            outcome="blocked" if blocked_exc is not None else "success",
            merchant_id=packet_row.merchant_id,
            seller_agent_id=packet_row.seller_agent_id,
            buyer_agent_id=None,
            payload=evidence if evidence is not None else {"packet_id": packet_id, "status": packet_row.status},
            resource_id=packet_id,
        )
    if blocked_exc is not None:
        raise blocked_exc
    if evidence is None:
        raise HTTPException(status_code=500, detail="Shopify sync did not produce evidence")
    return {
        "status": "shopify_sync_stored",
        "credential_source": credential_source,
        "evidence_id": evidence["evidence_id"],
        "product_count": evidence["product_count"],
        "variant_count": evidence["variant_count"],
        # The store has more products than one read takes (page_size x max_pages): only the first are listed.
        "read_limit": page_size * max_pages,
        "read_limit_reached": read_limit_reached,
        "raw_payload_stored": False,
        "allowed_to_execute": False,
    }


@router.post("/shopify/webhooks/product-update")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.shopify.webhook",
    rate_limit="commerce-webhook",
    idempotency="shopify-webhook-id-or-body-hash",
    audit_event="commerce.runtime.shopify.product_update_webhook",
)
async def receive_shopify_product_webhook(
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """The signed-in variant: verifies with the stored webhook secret of the merchant that owns the shop.

    Shopify itself posts to the per-merchant public path (``POST /api/v1/webhooks/shopify/...``,
    ``shopify_webhook_path``); this route stays for callers that replay a delivery with a session.
    """
    raw_body = await request.body()
    shop_domain = request.headers.get("x-shopify-shop-domain", "")
    if not shop_domain:
        raise HTTPException(status_code=400, detail="X-Shopify-Shop-Domain is required")
    normalized_shop = _normalize_shopify_domain_for_api(shop_domain)
    tid = _tenant_uuid(tenant_id)
    async with get_tenant_session(tid) as session:
        rows = [
            row
            for row in await _shopify_connector_rows(session, tid)
            if (row.config or {}).get("shop_domain") == normalized_shop and (row.config or {}).get("merchant_id")
        ]
    stored = [(row, _stored_shopify_webhook_secret(row)) for row in rows]
    if not any(secret for _row, secret in stored):
        raise HTTPException(
            status_code=424,
            detail={
                "status": "blocked_missing_shopify_webhook_secret",
                "message": "Save the Shopify webhook signing secret with the merchant Shopify connection.",
            },
        )
    hmac_header = request.headers.get("x-shopify-hmac-sha256", "")
    verified = [row for row, secret in stored if secret and verify_shopify_webhook_hmac(raw_body, hmac_header, secret)]
    if not verified:
        raise HTTPException(status_code=401, detail="Shopify webhook HMAC verification failed")
    merchant_ids = sorted({str((row.config or {})["merchant_id"]) for row in verified})
    return await _record_shopify_product_webhook(
        tenant_id=tenant_id, merchant_ids=merchant_ids, raw_body=raw_body, headers=request.headers
    )


SHOPIFY_WEBHOOK_PATH_TOKEN_BYTES = 16
_SHOPIFY_WEBHOOK_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")


def shopify_webhook_path_token(tenant_id: str, merchant_id: str) -> str:
    """The unguessable token in a merchant Shopify webhook path, derived from the application secret.

    Derived rather than stored (as ``core.email_webhooks.webhook_path_token``): rotating
    ``AGENTICORG_SECRET_KEY`` changes every merchant Shopify webhook address.
    """
    message = f"shopify-webhook:v1:{tenant_id}:{merchant_id}".encode()
    digest = hmac.new(settings.secret_key.encode("utf-8"), message, hashlib.sha256).digest()
    return digest[:SHOPIFY_WEBHOOK_PATH_TOKEN_BYTES].hex()


def shopify_webhook_path(tenant_id: str, merchant_id: str) -> str:
    """Where the merchant points its Shopify product webhooks (Shopify admin, Notifications, Webhooks)."""
    return f"/api/v1/webhooks/shopify/{tenant_id}/{shopify_webhook_path_token(tenant_id, merchant_id)}"


async def receive_shopify_webhook_for_path(
    *,
    tenant_id: str,
    path_token: str,
    raw_body: bytes,
    headers: Mapping[str, str],
) -> dict[str, Any] | None:
    """Verify a Shopify delivery on a merchant's own path; None when the path or signature does not hold.

    The path token names the merchant; the ``X-Shopify-Hmac-Sha256`` signature must verify
    with that merchant's stored webhook secret, and ``X-Shopify-Shop-Domain`` must be its shop.
    """
    if not _SHOPIFY_WEBHOOK_TOKEN_RE.match(path_token):
        return None
    tid = _tenant_uuid(tenant_id)
    async with get_tenant_session(tid) as session:
        rows = await _shopify_connector_rows(session, tid)
    for row in rows:
        merchant_id = str((row.config or {}).get("merchant_id") or "")
        if not merchant_id or not hmac.compare_digest(path_token, shopify_webhook_path_token(tenant_id, merchant_id)):
            continue
        secret = _stored_shopify_webhook_secret(row)
        shop_header = str(headers.get("x-shopify-shop-domain") or "").strip().lower()
        if not secret or shop_header != (row.config or {}).get("shop_domain"):
            return None
        if not verify_shopify_webhook_hmac(raw_body, str(headers.get("x-shopify-hmac-sha256") or ""), secret):
            return None
        return await _record_shopify_product_webhook(
            tenant_id=tenant_id, merchant_ids=[merchant_id], raw_body=raw_body, headers=headers
        )
    return None


async def _shopify_connector_rows(session: Any, tid: UUID) -> list[ConnectorConfig]:
    result = await session.execute(
        select(ConnectorConfig).where(
            ConnectorConfig.tenant_id == tid,
            ConnectorConfig.company_id.is_(None),
            ConnectorConfig.auth_type == "shopify_admin_api",
        )
    )
    return list(result.scalars().all())


def _stored_shopify_credential_data(row: ConnectorConfig | None) -> dict[str, Any]:
    enc = (row.credentials_encrypted or {}).get("_encrypted") if row is not None else None
    if not isinstance(enc, str) or not enc:
        return {}
    row_tenant = getattr(row, "tenant_id", None)
    row_company = getattr(row, "company_id", None)
    row_connector = getattr(row, "connector_name", None) or ""
    aad = (
        connector_config_aad(row_tenant, row_company, str(row_connector))
        if (row_tenant is not None and row_connector)
        else None
    )
    try:
        if decrypt_for_tenant is not _REAL_DECRYPT_FOR_TENANT:
            data = json.loads(decrypt_for_tenant(enc))
        else:
            data = json.loads(decrypt_for_tenant(enc, aad=aad))
    # enterprise-gate: broad-except-ok reason=unreadable-shopify-vault-fails-closed-as-no-credentials-logged
    except Exception:
        logger.warning("shopify_connector_vault_unreadable")
        return {}
    return data if isinstance(data, dict) else {}


def _patched_shopify_decrypt(enc: str) -> str | None:
    if decrypt_for_tenant is not _REAL_DECRYPT_FOR_TENANT:
        return decrypt_for_tenant(enc)
    return None


async def _decrypt_shopify_secret_async(
    enc: str,
    *,
    tenant_id: UUID,
    aad: bytes | None,
) -> str:
    patched = _patched_shopify_decrypt(enc)
    if patched is not None:
        return patched
    return await decrypt_for_tenant_async(
        enc,
        tenant_id=tenant_id,
        aad=aad,
    )


def _stored_shopify_webhook_secret(row: ConnectorConfig) -> str:
    if not (row.config or {}).get("webhook_secret_configured"):
        return ""
    return str(_stored_shopify_credential_data(row).get("webhook_secret") or "").strip()


async def _record_shopify_product_webhook(
    *,
    tenant_id: str,
    merchant_ids: Sequence[str],
    raw_body: bytes,
    headers: Mapping[str, str],
) -> dict[str, Any]:
    """Mark the merchants' packets for refresh and ledger the verified delivery."""
    topic = str(headers.get("x-shopify-topic") or "products/update")
    shop_domain = str(headers.get("x-shopify-shop-domain") or "")
    webhook_id = headers.get("x-shopify-webhook-id")
    stale_packets_marked = 0
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        for merchant_id in merchant_ids:
            packets = (
                await session.scalars(
                    select(C6ZSellerOnboardingPacketRow).where(
                        C6ZSellerOnboardingPacketRow.tenant_id == tenant_id,
                        C6ZSellerOnboardingPacketRow.merchant_id == merchant_id,
                        C6ZSellerOnboardingPacketRow.status.in_(
                            (
                                "sync_ready",
                                "synced",
                                "authority_requested",
                                "artifacts_cached",
                            )
                        ),
                    )
                )
            ).all()
            for packet in packets:
                packet.status = "cache_refresh_needed"
                stale_packets_marked += 1
        await record_commerce_event(
            session,
            tenant_id=tenant_id,
            event="commerce.runtime.shopify.product_update_webhook",
            outcome="success",
            merchant_id=merchant_ids[0] if len(merchant_ids) == 1 else None,
            seller_agent_id=None,
            buyer_agent_id=None,
            payload=_webhook_ledger_payload(topic, shop_domain, webhook_id, raw_body, stale_packets_marked),
        )
    return {
        "status": "webhook_verified",
        "tenant_id": tenant_id,
        "idempotency_key": shopify_webhook_idempotency_key(
            topic=topic,
            shop_domain=shop_domain,
            webhook_id=webhook_id,
            raw_body=raw_body,
        ),
        "hmac_verified": True,
        "stale_packets_marked": stale_packets_marked,
        "next_action": "POST /api/v1/commerce/runtime/seller-agents/shopify/sync",
        "raw_payload_stored": False,
        "allowed_to_execute": False,
    }


@router.post("/authority/grantex/request")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.grantex.authority_request",
    rate_limit="commerce-runtime-external",
    idempotency="packet-id-and-evidence-id",
    audit_event="commerce.runtime.grantex.authority_request",
)
async def request_grantex_authority_artifacts(
    body: GrantexAuthorityRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        packet_row = await session.get(C6ZSellerOnboardingPacketRow, body.packet_id)
        evidence_row = await session.get(C6ZConnectorEvidenceRow, body.evidence_id)
        if packet_row is None or evidence_row is None:
            raise HTTPException(404, "C6Z packet or connector evidence not found")
        if packet_row.tenant_id != tenant_id or evidence_row.tenant_id != tenant_id:
            raise HTTPException(404, "C6Z packet or connector evidence not found")
        packet = _row_to_packet(packet_row)
        evidence = _row_to_evidence(evidence_row)
        payload = build_grantex_authority_request_payload(
            onboarding_packet=packet,
            connector_evidence=evidence,
            expected_tenant_id=tenant_id,
            public_discovery_opt_in=await _ucp_public_discovery_opt_in(session, tenant_id, packet_row),
            mandate_capability_evidence=await _mandate_capability_evidence(session, tenant_id, packet),
        )
        env_resolution = resolve_env(GRANTEX_AUTHORITY_ENV_VARS)
        if not env_resolution.ready:
            packet_row.status = "blocked_grantex_unavailable"
            await _record_authority_request(session, tenant_id, packet_row, payload, outcome="blocked")
            return {
                "status": "blocked_missing_grantex_env",
                "missing_env_vars": list(env_resolution.missing),
                "authority_request_payload": payload,
                "artifact_issuance_attempted": False,
                "allowed_to_execute": False,
                "non_authoritative_for_transaction": True,
            }
        packet_row.status = "authority_requested"
        await _record_authority_request(session, tenant_id, packet_row, payload, outcome="success")
    return await send_grantex_authority_request(payload=payload)


async def _ucp_public_discovery_opt_in(
    session: Any, tenant_id: str, packet_row: C6ZSellerOnboardingPacketRow
) -> dict[str, str] | None:
    """The merchant's UCP public-discovery opt-in for the authority request (flag on, published, attested)."""
    if not getattr(settings, "ucp_profile_enabled", False) or not hasattr(session, "get"):
        return None
    config_row = await session.get(
        C6ZMerchantCommerceConfigRow,
        merchant_config_id(tenant_id, packet_row.merchant_id, packet_row.seller_agent_id),
    )
    if config_row is None:
        return None
    return public_discovery_opt_in(ucp_state(config_row.public_publishing))


@router.post("/artifacts/cache")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.artifacts.cache",
    rate_limit="commerce-runtime-write",
    idempotency="artifact-id-upsert",
    audit_event="commerce.runtime.artifacts.cache",
)
async def cache_grantex_artifacts(
    body: CacheArtifactsRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    return await _verify_and_cache_grantex_artifacts(
        body.artifacts,
        tenant_id=tenant_id,
        buyer_agent_id=body.buyer_agent_id,
        ledger_event="commerce.runtime.artifacts.cache",
    )


@router.post("/artifacts/refresh")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.artifacts.refresh",
    rate_limit="commerce-runtime-external",
    idempotency="artifact-id-upsert",
    audit_event="commerce.runtime.artifacts.refresh",
)
async def refresh_grantex_artifacts(
    body: RefreshArtifactsRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Re-fetch a scope's issued artifacts from Grantex replay and cache them verified.

    The operator path for cache rows that are refused as ``artifact_unverified_legacy``
    or ``artifact_unverified``: unexpired issued artifacts are read from
    ``GET /v1/commerce/oacp/artifacts`` and go through the same verification as
    ``POST /artifacts/cache``.
    """
    env_resolution = resolve_env(GRANTEX_AUTHORITY_ENV_VARS)
    if not env_resolution.ready:
        await _record_refresh_outcome(tenant_id, body, "blocked_missing_grantex_env")
        return {
            "status": "blocked_missing_grantex_env",
            "missing_env_vars": list(env_resolution.missing),
            "allowed_to_execute": False,
            "non_authoritative_for_transaction": True,
        }
    try:
        replayed = await fetch_grantex_artifact_replay(
            tenant_id=tenant_id,
            merchant_id=body.merchant_id,
            seller_agent_id=body.seller_agent_id,
        )
    except (C6ZRuntimeValidationError, httpx.HTTPError, ValueError) as exc:
        logger.warning("oacp_grantex_replay_unavailable tenant=%s reason=%s", tenant_id, type(exc).__name__)
        raise HTTPException(
            status_code=502,
            detail={
                "status": "grantex_replay_unavailable",
                "records_stored": 0,
                "allowed_to_execute": False,
                "non_authoritative_for_transaction": True,
            },
        ) from exc
    now = datetime.now(UTC)
    current = [item for item in replayed if _artifact_unexpired(item, now)]
    if not current:
        await _record_refresh_outcome(tenant_id, body, "no_current_artifacts")
        return {
            "status": "no_current_artifacts",
            "replayed": len(replayed),
            "records_stored": 0,
            "allowed_to_execute": False,
            "non_authoritative_for_transaction": True,
        }
    result = await _verify_and_cache_grantex_artifacts(
        current,
        tenant_id=tenant_id,
        buyer_agent_id=body.buyer_agent_id,
        ledger_event="commerce.runtime.artifacts.refresh",
    )
    return {**result, "source": "grantex_replay", "replayed": len(replayed)}


_UCP_POLICY_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "return_policy_summary",
    "return_policy_url",
    "warranty_policy_summary",
    "warranty_policy_url",
    "fulfillment_policy_summary",
    "fulfillment_policy_url",
    "cancellation_policy_summary",
    "cancellation_policy_url",
    "support_policy_summary",
    "support_policy_url",
)


async def _capture_verified_policy_snapshots(
    session: Any,
    *,
    tenant_id: str,
    artifacts: Sequence[dict[str, Any]],
    verifier_refs: Sequence[str | None],
    cache_records: Sequence[Any],
    now_iso: str,
) -> None:
    """Keep the public terms of verified, buyer-agnostic ``policy`` and ``public_discovery`` artifacts for UCP.

    Cache rows store no payload; the UCP catalog maps this snapshot (G26) only
    while the artifact it came from is still a verified, fresh cache record.
    """
    for artifact, verifier_result_ref, record in zip(artifacts, verifier_refs, cache_records, strict=True):
        if verifier_result_ref is None or record.buyer_agent_id is not None:
            continue
        if record.artifact_type not in {"policy", "public_discovery"}:
            continue
        _envelope, payload = split_grantex_artifact(artifact)
        if not isinstance(payload, Mapping):
            continue
        if record.artifact_type == "public_discovery":
            await _capture_public_discovery_snapshot(
                session,
                tenant_id=tenant_id,
                record=record,
                payload=payload,
                verifier_result_ref=verifier_result_ref,
                now_iso=now_iso,
            )
            continue
        policy = {
            field: payload[field]
            for field in _UCP_POLICY_SNAPSHOT_FIELDS
            if isinstance(payload.get(field), str) and payload[field].strip()
        }
        if not policy or not record.merchant_id or not record.seller_agent_id:
            continue
        row = await session.get(
            C6ZMerchantCommerceConfigRow,
            merchant_config_id(tenant_id, record.merchant_id, record.seller_agent_id),
        )
        if row is None:
            continue
        state = ucp_state(row.public_publishing)
        state["verified_policy"] = {
            "artifact_id": record.artifact_id,
            "verifier_result_ref": verifier_result_ref,
            "captured_at": now_iso,
            "policy": policy,
        }
        row.public_publishing = with_ucp_state(row.public_publishing, state)


async def _capture_public_discovery_snapshot(
    session: Any,
    *,
    tenant_id: str,
    record: Any,
    payload: Mapping[str, Any],
    verifier_result_ref: str,
    now_iso: str,
) -> None:
    """Keep what a verified ``public_discovery_state`` artifact says about publishing the UCP profile.

    The latest verified artifact replaces the snapshot, so a later "disabled"
    issuance withdraws publication. The profile route also requires the
    artifact to still be a verified, fresh cache record.
    """
    if not record.merchant_id or not record.seller_agent_id:
        return
    row = await session.get(
        C6ZMerchantCommerceConfigRow,
        merchant_config_id(tenant_id, record.merchant_id, record.seller_agent_id),
    )
    if row is None:
        return
    host = payload.get("serving_host")
    attestation_ref = payload.get("namespace_attestation_ref")
    state = ucp_state(row.public_publishing)
    state["verified_public_discovery"] = {
        "artifact_id": record.artifact_id,
        "verifier_result_ref": verifier_result_ref,
        "captured_at": now_iso,
        "publication_allowed": payload.get("public_discovery_publication_allowed") is True
        and payload.get("public_discovery_state") == "enabled",
        "serving_host": host if isinstance(host, str) else None,
        "namespace_attestation_ref": attestation_ref if isinstance(attestation_ref, str) else None,
    }
    row.public_publishing = with_ucp_state(row.public_publishing, state)


def _artifact_unexpired(item: Mapping[str, Any], now: datetime) -> bool:
    envelope, _payload = split_grantex_artifact(item)
    expires_at = str(envelope.get("expires_at") or "")
    try:
        expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return expires > now


async def _is_demo_tenant(tenant_id: str) -> bool:
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        return await demo_tenant_marked(session, tenant_id)


async def _verify_and_cache_grantex_artifacts(
    artifacts: Sequence[dict[str, Any]],
    *,
    tenant_id: str,
    buyer_agent_id: str | None,
    ledger_event: str,
) -> dict[str, Any]:
    now_iso = _now_iso()
    strict = oacp_verify_strict_enabled()
    verifier = _oacp_artifact_verifier()
    # Every artifact is verified (detached ES256 JWS against the pinned Grantex
    # JWKS, scope, TTL, Token Status List) before the database session opens.
    # Strict mode refuses the whole issuance when any artifact fails, so a
    # partly verified set is never cached.
    verifier_refs: list[str | None] = []
    refusals: list[dict[str, Any]] = []
    for artifact in artifacts:
        envelope, payload = split_grantex_artifact(artifact)
        payload_scope = payload if isinstance(payload, Mapping) else {}
        result = await verifier.verify(
            envelope,
            payload,
            expected_scope=OacpArtifactScope(
                tenant_id=tenant_id,
                merchant_id=str(payload_scope.get("merchant_id") or ""),
                seller_agent_id=str(payload_scope.get("seller_agent_id") or ""),
                buyer_agent_id="",
            ),
            now_iso=now_iso,
        )
        if result.get("valid") is True:
            verifier_refs.append(cast(str, result["verifier_result_ref"]))
            continue
        verifier_refs.append(None)
        refusals.append(
            {
                "artifact_id": result.get("artifact_id"),
                "refusal_code": result.get("refusal_code"),
                "message": result.get("message"),
            }
        )
    if refusals:
        logger.warning(
            "oacp_artifact_verification_irregularity tenant=%s strict=%s refused=%d codes=%s",
            tenant_id,
            strict,
            len(refusals),
            sorted({str(item["refusal_code"]) for item in refusals}),
        )
        if strict:
            await record_commerce_event_in_own_transaction(
                tenant_id=tenant_id,
                event=ledger_event,
                outcome="refused",
                merchant_id=None,
                seller_agent_id=None,
                buyer_agent_id=buyer_agent_id,
                payload={"refusals": refusals, "verification_mode": "strict"},
            )
            raise HTTPException(
                status_code=422,
                detail={
                    "status": "artifact_verification_refused",
                    "records_stored": 0,
                    "records_rejected": len(artifacts),
                    "refusals": refusals,
                    "verification_mode": "strict",
                    "allowed_to_execute": False,
                    "non_authoritative_for_transaction": True,
                },
            )
    payloads = [split_grantex_artifact(artifact)[1] for artifact in artifacts]
    synthetic = demo_sourced([payload for payload in payloads if isinstance(payload, Mapping)])
    verification_summary = {
        "mode": "strict" if strict else "log_only",
        "verified": sum(1 for ref in verifier_refs if ref is not None),
        "refused": refusals,
    }
    # Synthetic demo artifacts never back a real merchant: only the demo tenant caches them, flag on.
    if synthetic and (DEMO_SOURCE_SYSTEM not in runtime_source_systems() or not await _is_demo_tenant(tenant_id)):
        await record_commerce_event_in_own_transaction(
            tenant_id=tenant_id,
            event=ledger_event,
            outcome="refused",
            merchant_id=None,
            seller_agent_id=None,
            buyer_agent_id=buyer_agent_id,
            payload={"refusal_code": "synthetic_demo_artifact_refused"},
        )
        raise HTTPException(
            status_code=422,
            detail={
                "status": "artifact_cache_rejected",
                "refusal_code": "synthetic_demo_artifact_refused",
                "records_stored": 0,
                "records_rejected": len(artifacts),
                "allowed_to_execute": False,
                "non_authoritative_for_transaction": True,
            },
        )
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        repo = DurableOacpArtifactCacheRepository(session)
        store_results: list[dict[str, Any]] = []
        cache_records = []
        for artifact, verifier_result_ref in zip(artifacts, verifier_refs, strict=True):
            record = build_cache_record_from_grantex_artifact(
                artifact,
                cached_at=now_iso,
                buyer_agent_id=buyer_agent_id,
                verifier_result_ref=verifier_result_ref,
            )
            if record.tenant_id != tenant_id:
                raise HTTPException(403, "Artifact tenant scope mismatch")
            cache_records.append(record)
            store_results.append(await repo.upsert(record))
        rejected = [result for result in store_results if result.get("stored") is not True]
        if rejected:
            await record_commerce_event_in_own_transaction(
                tenant_id=tenant_id,
                event=ledger_event,
                outcome="refused",
                merchant_id=None,
                seller_agent_id=None,
                buyer_agent_id=buyer_agent_id,
                payload={"store_results": store_results},
            )
            raise HTTPException(
                status_code=422,
                detail={
                    "status": "artifact_cache_rejected",
                    "records_stored": 0,
                    "records_rejected": len(rejected),
                    "store_results": store_results,
                    "allowed_to_execute": False,
                    "non_authoritative_for_transaction": True,
                },
            )
        if hasattr(session, "scalars"):
            for record in cache_records:
                packets = (
                    await session.scalars(
                        select(C6ZSellerOnboardingPacketRow).where(
                            C6ZSellerOnboardingPacketRow.tenant_id == tenant_id,
                            C6ZSellerOnboardingPacketRow.merchant_id == record.merchant_id,
                            C6ZSellerOnboardingPacketRow.seller_agent_id == record.seller_agent_id,
                        )
                    )
                ).all()
                for packet in packets:
                    packet.status = "artifacts_cached"
        if getattr(settings, "ucp_profile_enabled", False) and hasattr(session, "get"):
            await _capture_verified_policy_snapshots(
                session,
                tenant_id=tenant_id,
                artifacts=artifacts,
                verifier_refs=verifier_refs,
                cache_records=cache_records,
                now_iso=now_iso,
            )
        scopes = sorted({(record.merchant_id, record.seller_agent_id) for record in cache_records}, key=str)
        await record_commerce_event(
            session,
            tenant_id=tenant_id,
            event=ledger_event,
            outcome="success",
            merchant_id=scopes[0][0] if len(scopes) == 1 else None,
            seller_agent_id=scopes[0][1] if len(scopes) == 1 else None,
            buyer_agent_id=buyer_agent_id,
            payload={
                "artifacts": [
                    {"artifact_id": record.artifact_id, "verifier_result_ref": record.verifier_result_ref}
                    for record in cache_records
                ],
                "verification": verification_summary,
            },
        )
    return {
        "status": "cached",
        "records_stored": len(store_results),
        "records_rejected": 0,
        "store_results": store_results,
        "verification": verification_summary,
        "allowed_to_execute": False,
        "non_authoritative_for_transaction": True,
    }


@router.post("/buyer-sessions/ask")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.buyer_sessions.ask",
    rate_limit="commerce-buyer-session",
    idempotency="read-only-non-binding-answer",
    audit_event="commerce.runtime.buyer_session.ask",
)
async def ask_buyer_product_question(
    body: BuyerQuestionRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    payload, _, _ = await _answer_buyer_question_for_scope(
        tenant_id=tenant_id,
        merchant_id=body.merchant_id,
        seller_agent_id=body.seller_agent_id,
        buyer_agent_id=body.buyer_agent_id,
        question=body.question,
        action_intent=body.action_intent,
        grantex_available=body.grantex_available,
        ledger_event="commerce.runtime.buyer_session.ask",
    )
    return payload


@router.post("/bridges/web/ask")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.bridges.web.ask",
    rate_limit="commerce-buyer-session",
    idempotency="read-only-non-binding-bridge-answer",
    audit_event="commerce.runtime.bridge.web.ask",
)
async def ask_web_bridge(
    body: BridgeAskRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    return await _bridge_answer(
        body, tenant_id, default_channel="web", ledger_event="commerce.runtime.bridge.web.ask"
    )


@router.post("/bridges/openapi/ask")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.bridges.openapi.ask",
    rate_limit="commerce-buyer-session",
    idempotency="read-only-non-binding-bridge-answer",
    audit_event="commerce.runtime.bridge.openapi.ask",
)
async def ask_openapi_bridge(
    body: BridgeAskRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    return await _bridge_answer(
        body, tenant_id, default_channel="openapi", ledger_event="commerce.runtime.bridge.openapi.ask"
    )


@router.get("/bridges/openapi/schema")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.bridges.openapi.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="commerce.runtime.bridge.openapi.schema",
)
async def get_openapi_bridge_schema() -> dict[str, Any]:
    return _openapi_bridge_schema()


@router.get("/bridges/a2a/agent-card")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.bridges.a2a.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="commerce.runtime.bridge.a2a.agent_card",
)
async def get_commerce_a2a_agent_card() -> dict[str, Any]:
    return _commerce_a2a_agent_card()


@router.get("/bridges/surfaces")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.bridges.surfaces.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="commerce.runtime.bridge.surfaces",
)
async def get_buyer_surface_bridge_matrix() -> dict[str, Any]:
    return build_buyer_surface_bridge_matrix()


@router.post("/bridges/whatsapp/webhook")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.bridges.whatsapp.webhook",
    rate_limit="commerce-webhook",
    idempotency="whatsapp-message-id-or-body-hash",
    audit_event="commerce.runtime.bridge.whatsapp.webhook",
)
async def receive_whatsapp_bridge_webhook(
    request: Request,
    payload: dict[str, Any],
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    env_resolution = resolve_env(WHATSAPP_BRIDGE_ENV_VARS)
    if not env_resolution.ready:
        return await _blocked_bridge_recorded(
            tenant_id, "whatsapp", env_resolution.missing, "commerce.runtime.bridge.whatsapp.webhook"
        )
    raw_body = await request.body()
    if not verify_whatsapp_webhook_signature(
        raw_body,
        request.headers.get("x-hub-signature-256", ""),
        os.environ["WHATSAPP_APP_SECRET"],
    ):
        raise HTTPException(status_code=401, detail="WhatsApp webhook signature verification failed")
    body = _bridge_body_from_webhook_payload(payload, channel="whatsapp")
    return await _bridge_answer(
        body, tenant_id, default_channel="whatsapp", ledger_event="commerce.runtime.bridge.whatsapp.webhook"
    )


@router.post("/bridges/telegram/webhook")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.bridges.telegram.webhook",
    rate_limit="commerce-webhook",
    idempotency="telegram-update-id-or-body-hash",
    audit_event="commerce.runtime.bridge.telegram.webhook",
)
async def receive_telegram_bridge_webhook(
    request: Request,
    payload: dict[str, Any],
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    env_resolution = resolve_env(TELEGRAM_BRIDGE_ENV_VARS)
    if not env_resolution.ready:
        return await _blocked_bridge_recorded(
            tenant_id, "telegram", env_resolution.missing, "commerce.runtime.bridge.telegram.webhook"
        )
    if not verify_telegram_webhook_secret(
        request.headers.get("x-telegram-bot-api-secret-token"),
        os.environ["TELEGRAM_WEBHOOK_SECRET_TOKEN"],
    ):
        raise HTTPException(status_code=401, detail="Telegram webhook secret token verification failed")
    body = _bridge_body_from_webhook_payload(payload, channel="telegram")
    return await _bridge_answer(
        body, tenant_id, default_channel="telegram", ledger_event="commerce.runtime.bridge.telegram.webhook"
    )


@router.post("/providers/plural-pine/mandate-capability/verify")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.providers.plural_pine.verify",
    rate_limit="commerce-runtime-external",
    idempotency="merchant-capability-check-window",
    audit_event="commerce.runtime.providers.plural_pine.verify",
)
async def verify_plural_pine_capability(
    body: MandateCapabilityRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    evidence = await verify_plural_pine_mandate_capability(
        tenant_id=tenant_id,
        merchant_id=body.merchant_id,
        seller_agent_id=body.seller_agent_id,
        buyer_agent_id=body.buyer_agent_id,
        capability_type=body.capability_type,
    )
    if evidence.external_validation_performed:
        async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
            row = await session.get(C6ZProviderCapabilityEvidenceRow, evidence.evidence_id)
            if row is None:
                row = C6ZProviderCapabilityEvidenceRow(evidence_id=evidence.evidence_id)
                session.add(row)
            _apply_capability(row, evidence, tenant_id, body.merchant_id, body.seller_agent_id, body.buyer_agent_id)
            await _record_capability(session, tenant_id, body, evidence)
    else:
        await _record_capability(None, tenant_id, body, evidence)
    return {
        "evidence": evidence.__dict__,
        "env_required": list(PLURAL_PINE_ENV_VARS),
        "stored": evidence.external_validation_performed,
    }


@router.get("/protocol-adapters")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.protocol_adapters.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="commerce.runtime.protocol_adapters.read",
)
async def get_protocol_adapter_payloads(
    merchant_id: str,
    seller_agent_id: str,
    buyer_agent_id: str | None = None,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    cache_records, products, _capabilities = await _load_runtime_scope(
        tenant_id=tenant_id,
        merchant_id=merchant_id,
        seller_agent_id=seller_agent_id,
        buyer_agent_id=buyer_agent_id,
        refresh=True,
    )
    return generate_protocol_adapter_payloads(
        cache_records=cache_records,
        products=products,
        merchant_id=merchant_id,
        seller_agent_id=seller_agent_id,
        buyer_agent_id=buyer_agent_id,
        now_iso=_now_iso(),
        ucp_profile=await _published_ucp_profile(tenant_id, merchant_id, seller_agent_id),
    )


async def _published_ucp_profile(tenant_id: str, merchant_id: str, seller_agent_id: str) -> dict[str, Any] | None:
    """The merchant's UCP business profile as /.well-known/ucp serves it, or None when not published."""
    row = await _load_merchant_config_row(tenant_id=tenant_id, merchant_id=merchant_id, seller_agent_id=seller_agent_id)
    if row is None:
        return None
    host = attested_host(ucp_state(row.public_publishing))
    if host is None:
        return None
    records = await load_shared_cache_records(
        tenant_id=tenant_id, merchant_id=merchant_id, seller_agent_id=str(row.seller_agent_id)
    )
    live = usable_artifact_ids(cache_records=records, now_iso=_now_iso(), artifact_type="public_discovery")
    serve = merchant_serve_state(row, host=host, now=datetime.now(UTC), live_public_discovery_ids=live)
    if serve is None:
        return None
    versions = configured_ucp_versions()
    return build_profile(serve, version=current_ucp_version(versions), versions=versions)


@router.get("/protocol-adapters/{surface}")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.protocol_adapters.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="commerce.runtime.protocol_adapter.surface.read",
)
async def get_protocol_adapter_surface(
    surface: str,
    merchant_id: str,
    seller_agent_id: str,
    buyer_agent_id: str | None = None,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    payloads = await get_protocol_adapter_payloads(
        merchant_id=merchant_id,
        seller_agent_id=seller_agent_id,
        buyer_agent_id=buyer_agent_id,
        tenant_id=tenant_id,
    )
    try:
        return select_protocol_adapter_payload(payloads, surface)
    except C6ZRuntimeValidationError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/purchase/prepare")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.purchase.prepare",
    rate_limit="commerce-runtime-write",
    idempotency="buyer-merchant-product-variant-quantity",
    audit_event="commerce.runtime.purchase.prepare",
)
async def prepare_purchase_handoff(
    body: PurchasePreparationRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Prepare a provider handoff; the commerce arbiter decides on it and the decision is sealed.

    Live provider execution needs an ``allow`` ``decision_id`` from an earlier
    call for the same handoff payload (consumed once) and
    ``PLURAL_PINE_LIVE_EXECUTION_ENABLED=true``; the request body boolean
    ``live_execution_approved`` is ignored.
    """
    if body.live_execution_approved is not None:
        logger.warning(
            "commerce_purchase_live_execution_approved_deprecated tenant=%s: the field is ignored; "
            "send decision_id from an allow arbiter decision",
            tenant_id,
        )
    cache_records, products, capabilities = await _load_runtime_scope(
        tenant_id=tenant_id,
        merchant_id=body.merchant_id,
        seller_agent_id=body.seller_agent_id,
        buyer_agent_id=body.buyer_agent_id,
        refresh=True,
    )
    merchant_config = await _merchant_config_for_arbiter(tenant_id, body.merchant_id, body.seller_agent_id)
    live_execution_env_enabled = os.environ.get("PLURAL_PINE_LIVE_EXECUTION_ENABLED", "").strip().lower() == "true"
    now = datetime.now(UTC)
    preparation_args: dict[str, Any] = {
        "cache_records": cache_records,
        "products": products,
        "capability_evidence": capabilities,
        "tenant_id": tenant_id,
        "merchant_id": body.merchant_id,
        "seller_agent_id": body.seller_agent_id,
        "buyer_agent_id": body.buyer_agent_id,
        "product_ref_or_query": body.product_ref_or_query,
        "variant_id": body.variant_id,
        "quantity": body.quantity,
        "now_iso": _iso(now),
        "idempotency_key": body.idempotency_key,
        "grantex_available": body.grantex_available,
    }
    result = prepare_purchase_or_mandate_handoff(**preparation_args, live_execution_enabled=False)
    handoff = result.prepared_handoff
    payload = binding_payload(
        "purchase_handoff",
        handoff
        if handoff is not None
        else _request_binding(body, ("product_ref_or_query", "variant_id", "quantity")),
    )
    decision = decide(
        "purchase_handoff",
        _arbiter_context(
            tenant_id=tenant_id,
            merchant_id=body.merchant_id,
            seller_agent_id=body.seller_agent_id,
            buyer_agent_id=body.buyer_agent_id,
            now=now,
            payload=payload,
            price=None if handoff is None else handoff.get("price_snapshot"),
            currency=None if handoff is None else handoff.get("currency"),
            quantity=body.quantity,
            authority=body.buyer_authority,
            cache_records=cache_records,
            merchant_config=merchant_config,
        ),
    )
    consumed = False
    decision_refusal: DecisionRefusedError | None = None
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        ledger_ref = await persist_decision(session, decision)
        if decision.allowed and handoff is not None and live_execution_env_enabled and body.decision_id:
            try:
                await require_allow_decision(
                    session,
                    tenant_id=tenant_id,
                    decision_id=body.decision_id,
                    payload_hash=decision.payload_hash,
                    action="purchase_handoff",
                    now=now,
                )
                consumed = True
            except DecisionRefusedError as exc:
                decision_refusal = exc
        await record_commerce_event(
            session,
            tenant_id=tenant_id,
            event="commerce.runtime.purchase.prepare",
            outcome="success" if consumed else ("refused" if not decision.allowed else "blocked"),
            merchant_id=body.merchant_id,
            seller_agent_id=body.seller_agent_id,
            buyer_agent_id=body.buyer_agent_id,
            payload=payload,
            resource_id=decision.decision_id,
            details={
                "decision_id": decision.decision_id,
                "consumed_decision_id": body.decision_id if consumed else None,
            },
        )
    # After the decision's transaction committed: no transaction is held across the Grantex call.
    countersignature = await countersign_decision(decision)
    if consumed:
        result = prepare_purchase_or_mandate_handoff(**preparation_args, live_execution_enabled=True)
    response: dict[str, Any] = {**result.__dict__}
    if handoff is not None and not decision.allowed:
        response["status"] = "prepared_handoff_blocked_arbiter_refused"
        response["blocker"] = refusal_blocker(
            decision,
            unblock_command="POST /api/v1/commerce/runtime/purchase/prepare",
            doc_reference="docs/oacp/arbiter-ledger.md#rules",
        )
    elif decision_refusal is not None:
        response["status"] = "prepared_handoff_blocked_decision_refused"
        response["blocker"] = decision_refusal_blocker(
            decision_refusal,
            unblock_command="POST /api/v1/commerce/runtime/purchase/prepare without decision_id, then retry with it",
            doc_reference="docs/oacp/purchase-mandate-handoff.md#arbiter-decision",
        )
    escalation = await _escalate(tenant_id, decision, merchant_config)
    return {
        **response,
        "arbiter_decision": decision.to_public(),
        "ledger_ref": ledger_ref,
        "escalation": escalation,
        "grantex_countersignature": countersignature.to_dict(),
        "decision_consumed": consumed,
        "live_execution_requested": body.decision_id is not None,
        "live_execution_env_enabled": live_execution_env_enabled,
        "deprecated_fields_ignored": ["live_execution_approved"] if body.live_execution_approved is not None else [],
        "raw_provider_payload_stored": False,
        "allowed_to_execute": False,
        "no_payment_execution": True,
    }


@router.get("/pos/offline/readiness")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.pos.offline.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="commerce.runtime.pos.offline.readiness",
)
async def get_offline_pos_readiness() -> dict[str, Any]:
    real_provider_env = resolve_env(("OFFLINE_POS_PROVIDER_ID", "OFFLINE_POS_WEBHOOK_SECRET"))
    return {
        "status": "offline_pos_bridge_foundation_ready",
        "simulator": {
            "configured": True,
            "approved": True,
            "testable": True,
            "status": "ready",
        },
        "real_pos_provider": {
            "configured": real_provider_env.ready,
            "approved": False,
            "testable": real_provider_env.ready,
            "status": "configured_pending_approval" if real_provider_env.ready else "blocked_missing_credential",
            "missing_env_vars": list(real_provider_env.missing),
        },
        "supported_runtime_actions": [
            "build_offline_pos_handoff_packet",
            "intake_pos_confirmation_status",
            "reconcile_non_sensitive_pos_evidence_refs",
            "mark_inventory_or_artifact_refresh_required",
        ],
        "unsupported_runtime_actions": [
            "agent_order_creation",
            "agent_payment_capture",
            "raw_pos_payload_storage",
            "raw_payment_payload_storage",
            "universal_pos_vendor_support_claim",
        ],
        "allowed_to_execute": False,
        "no_payment_execution": True,
        "non_authoritative_for_transaction": True,
    }


@router.post("/pos/offline/handoffs")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.pos.offline.handoffs.write",
    rate_limit="commerce-runtime-write",
    idempotency="buyer-session-store-product-pos",
    audit_event="commerce.runtime.pos.offline.handoff.create",
)
async def create_offline_pos_handoff(
    body: OfflinePosHandoffRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Build a POS handoff packet; it is stored only against a consumed ``allow`` decision for the same packet.

    Without ``decision_id`` the arbiter decides on the packet and the response
    carries the decision (``decision_issued``); the caller repeats the request
    with that ``decision_id`` within the decision TTL. Every call is decided by
    the arbiter and sealed to the ledger; a refusal is returned as a blocker.
    """
    cache_records, products, capabilities = await _load_runtime_scope(
        tenant_id=tenant_id,
        merchant_id=body.merchant_id,
        seller_agent_id=body.seller_agent_id,
        buyer_agent_id=body.buyer_agent_id,
        refresh=True,
    )
    merchant_config = await _merchant_config_for_arbiter(tenant_id, body.merchant_id, body.seller_agent_id)
    now = datetime.now(UTC)
    purchase = prepare_purchase_or_mandate_handoff(
        cache_records=cache_records,
        products=products,
        capability_evidence=capabilities,
        tenant_id=tenant_id,
        merchant_id=body.merchant_id,
        seller_agent_id=body.seller_agent_id,
        buyer_agent_id=body.buyer_agent_id,
        product_ref_or_query=body.product_ref_or_query,
        variant_id=body.variant_id,
        quantity=body.quantity,
        now_iso=_iso(now),
        idempotency_key=body.idempotency_key,
        grantex_available=body.grantex_available,
        live_execution_enabled=False,
    )
    purchase_payload = {**purchase.__dict__}
    packet: dict[str, Any] | None = None
    packet_blocked = False
    if purchase.prepared_handoff is not None:
        try:
            packet = build_offline_pos_handoff_packet(
                purchase_preparation=purchase_payload,
                tenant_id=tenant_id,
                merchant_id=body.merchant_id,
                seller_agent_id=body.seller_agent_id,
                store_id=body.store_id,
                pos_location=body.pos_location,
                buyer_session_ref=body.buyer_session_ref,
                now_iso=_iso(now),
                expiry_minutes=body.expiry_minutes,
                idempotency_key=body.idempotency_key,
            )
        except OfflinePosBridgeError:
            logger.warning("Offline POS handoff packet blocked by runtime boundary", exc_info=True)
            packet_blocked = True
    payload = binding_payload(
        "pos_handoff",
        packet
        if packet is not None
        else _request_binding(
            body, ("product_ref_or_query", "variant_id", "quantity", "store_id", "buyer_session_ref")
        ),
    )
    decision = decide(
        "pos_handoff",
        _arbiter_context(
            tenant_id=tenant_id,
            merchant_id=body.merchant_id,
            seller_agent_id=body.seller_agent_id,
            buyer_agent_id=body.buyer_agent_id,
            now=now,
            payload=payload,
            price=None if packet is None else packet.get("displayed_price"),
            currency=None if packet is None else packet.get("currency"),
            quantity=body.quantity,
            authority=body.buyer_authority,
            cache_records=cache_records,
            merchant_config=merchant_config,
        ),
    )
    created = False
    decision_refusal: DecisionRefusedError | None = None
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        ledger_ref = await persist_decision(session, decision)
        if packet is not None and decision.allowed and body.decision_id:
            try:
                await require_allow_decision(
                    session,
                    tenant_id=tenant_id,
                    decision_id=body.decision_id,
                    payload_hash=decision.payload_hash,
                    action="pos_handoff",
                    now=now,
                )
            except DecisionRefusedError as exc:
                decision_refusal = exc
            else:
                packet["decision_id"] = body.decision_id
                row = await session.get(C6ZOfflinePosHandoffPacketRow, packet["packet_id"])
                if row is None:
                    row = C6ZOfflinePosHandoffPacketRow(packet_id=packet["packet_id"])
                    session.add(row)
                _apply_pos_handoff(row, packet, body.buyer_agent_id)
                created = True
        await record_commerce_event(
            session,
            tenant_id=tenant_id,
            event="commerce.runtime.pos.offline.handoff.create",
            outcome="success" if created else ("refused" if not decision.allowed else "blocked"),
            merchant_id=body.merchant_id,
            seller_agent_id=body.seller_agent_id,
            buyer_agent_id=body.buyer_agent_id,
            payload=payload,
            resource_id=packet["packet_id"] if packet is not None else decision.decision_id,
            details={
                "decision_id": decision.decision_id,
                "consumed_decision_id": body.decision_id if created else None,
            },
        )
    # After the decision's transaction committed: no transaction is held across the Grantex call.
    countersignature = await countersign_decision(decision)
    escalation = await _escalate(tenant_id, decision, merchant_config)
    decided = {
        "arbiter_decision": decision.to_public(),
        "ledger_ref": ledger_ref,
        "escalation": escalation,
        "grantex_countersignature": countersignature.to_dict(),
        "allowed_to_execute": False,
        "no_payment_execution": True,
        "non_authoritative_for_transaction": True,
    }
    if purchase.prepared_handoff is None:
        return {
            "status": "blocked",
            "pos_handoff_created": False,
            "purchase_preparation": purchase_payload,
            "blocker": purchase.blocker,
            **decided,
        }
    if packet_blocked:
        return {
            "status": "blocked",
            "pos_handoff_created": False,
            "blocker": _offline_pos_handoff_blocker(),
            "purchase_preparation": purchase_payload,
            **decided,
        }
    if not decision.allowed:
        return {
            "status": "blocked",
            "pos_handoff_created": False,
            "blocker": refusal_blocker(
                decision,
                unblock_command="POST /api/v1/commerce/runtime/pos/offline/handoffs",
                doc_reference="docs/oacp/arbiter-ledger.md#rules",
            ),
            "purchase_preparation_status": purchase.status,
            **decided,
        }
    if decision_refusal is not None or not body.decision_id:
        refusal = decision_refusal or DecisionRefusedError(
            "decision_id_missing",
            "Repeat this request with the decision_id of the allow decision above to create the packet.",
        )
        return {
            "status": "decision_issued" if decision_refusal is None else "blocked",
            "pos_handoff_created": False,
            "decision_id": decision.decision_id,
            "payload_hash": decision.payload_hash,
            "blocker": decision_refusal_blocker(
                refusal,
                unblock_command="POST /api/v1/commerce/runtime/pos/offline/handoffs with decision_id",
                doc_reference="docs/oacp/offline-pos-bridge.md#arbiter-decision",
            ),
            "purchase_preparation_status": purchase.status,
            **decided,
        }
    return {
        "status": "pos_handoff_packet_ready",
        "pos_handoff_created": True,
        "packet": packet,
        "decision_id": body.decision_id,
        "purchase_preparation_status": purchase.status,
        "safe_buyer_wording": (
            "I can prepare this for in-store checkout. Store staff or the POS/provider must confirm final "
            "price, inventory, and payment."
        ),
        **decided,
    }


@router.post("/pos/offline/confirmations")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.pos.offline.confirmations.write",
    rate_limit="commerce-webhook",
    idempotency="pos-confirmation-id",
    audit_event="commerce.runtime.pos.offline.confirmation",
)
async def receive_offline_pos_confirmation(
    request: Request,
    body: OfflinePosConfirmationRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    raw_body = await request.body()
    callback_verified = _verify_offline_pos_callback_from_request(request, raw_body)
    requested_payment_success = body.confirmation_status in {"payment_confirmed", "receipt_available"}
    if requested_payment_success and os.environ.get("OFFLINE_POS_WEBHOOK_SECRET") and not callback_verified:
        raise HTTPException(status_code=401, detail="Offline POS callback signature verification failed")
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        packet_row = await session.get(C6ZOfflinePosHandoffPacketRow, body.packet_id)
        if packet_row is None or packet_row.tenant_id != tenant_id:
            raise HTTPException(404, "Offline POS handoff packet not found")
        packet = dict(packet_row.packet or {})
        try:
            confirmation = build_offline_pos_confirmation_intake(
                packet=packet,
                confirmation_status=body.confirmation_status,
                now_iso=_now_iso(),
                final_price=body.final_price,
                currency=body.currency,
                provider_pos_evidence_ref=body.provider_pos_evidence_ref,
                receipt_evidence_ref=body.receipt_evidence_ref,
                callback_verified=callback_verified,
                simulator_mode=False,
                inventory_refresh_required=body.inventory_refresh_required,
                artifact_refresh_required=body.artifact_refresh_required,
            )
        except OfflinePosBridgeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        reconciliation = reconcile_offline_pos_confirmation(packet=packet, confirmation=confirmation)
        confirmation_row = await session.get(C6ZOfflinePosConfirmationRow, confirmation["confirmation_id"])
        if confirmation_row is None:
            confirmation_row = C6ZOfflinePosConfirmationRow(confirmation_id=confirmation["confirmation_id"])
            session.add(confirmation_row)
        _apply_pos_confirmation(confirmation_row, confirmation, reconciliation.__dict__)
        packet_row.status = "reconciled"
        await _record_pos_confirmation(
            session, tenant_id, packet_row, confirmation, "commerce.runtime.pos.offline.confirmation"
        )
    return {
        "status": "pos_confirmation_reconciled",
        "confirmation": confirmation,
        "reconciliation": reconciliation.__dict__,
        "allowed_to_execute": False,
        "no_payment_execution": True,
        "non_authoritative_for_transaction": True,
    }


@router.post("/pos/offline/simulator/confirm")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.pos.offline.simulator.write",
    rate_limit="commerce-runtime-write",
    idempotency="pos-simulator-confirmation",
    audit_event="commerce.runtime.pos.offline.simulator.confirm",
)
async def simulate_offline_pos_handoff_confirmation(
    body: OfflinePosSimulatorRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        packet_row = await session.get(C6ZOfflinePosHandoffPacketRow, body.packet_id)
        if packet_row is None or packet_row.tenant_id != tenant_id:
            raise HTTPException(404, "Offline POS handoff packet not found")
        packet = dict(packet_row.packet or {})
        confirmation = simulate_offline_pos_confirmation(
            packet=packet,
            now_iso=_now_iso(),
            confirmation_status=cast(Any, body.confirmation_status),
            final_price=body.final_price,
        )
        reconciliation = reconcile_offline_pos_confirmation(packet=packet, confirmation=confirmation)
        confirmation_row = await session.get(C6ZOfflinePosConfirmationRow, confirmation["confirmation_id"])
        if confirmation_row is None:
            confirmation_row = C6ZOfflinePosConfirmationRow(confirmation_id=confirmation["confirmation_id"])
            session.add(confirmation_row)
        _apply_pos_confirmation(confirmation_row, confirmation, reconciliation.__dict__)
        packet_row.status = "reconciled"
        await _record_pos_confirmation(
            session, tenant_id, packet_row, confirmation, "commerce.runtime.pos.offline.simulator.confirm"
        )
    return {
        "status": "pos_simulator_reconciled",
        "confirmation": confirmation,
        "reconciliation": reconciliation.__dict__,
        "simulator_mode": True,
        "allowed_to_execute": False,
        "no_payment_execution": True,
        "non_authoritative_for_transaction": True,
    }


@router.get("/products")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="commerce.runtime.products.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="commerce.runtime.products.list",
)
async def list_cached_products(
    merchant_id: str,
    seller_agent_id: str | None = None,
    q: str | None = None,
    tenant_id: str = Depends(get_current_tenant),
) -> dict[str, Any]:
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        query = select(C6ZConnectorEvidenceRow).where(
            C6ZConnectorEvidenceRow.tenant_id == tenant_id,
            C6ZConnectorEvidenceRow.merchant_id == merchant_id,
        )
        if seller_agent_id:
            query = query.where(C6ZConnectorEvidenceRow.seller_agent_id == seller_agent_id)
        rows = (await session.scalars(query.order_by(C6ZConnectorEvidenceRow.synced_at.desc()))).all()
    products = [product for row in rows for product in list(row.products or [])]
    if q:
        q_lower = q.lower()
        products = [product for product in products if q_lower in str(product.get("title", "")).lower()]
    return {
        "products": products[:50],
        "source_label": "Source: Shopify via Grantex artifact",
        "allowed_to_execute": False,
        "non_authoritative_for_transaction": True,
    }


async def _answer_buyer_question_for_scope(
    *,
    tenant_id: str,
    merchant_id: str,
    seller_agent_id: str | None,
    buyer_agent_id: str | None,
    question: str,
    action_intent: str,
    grantex_available: bool,
    ledger_event: str,
) -> tuple[dict[str, Any], Any, list[Any]]:
    """A non-binding answer from the scope's verified cache; the question and answer are sealed to the ledger."""
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        repo = DurableOacpArtifactCacheRepository(session)
        cache_records = await repo.list_for_scope(
            OacpArtifactCacheRepositoryQuery(
                tenant_id=tenant_id,
                merchant_id=merchant_id,
                seller_agent_id=seller_agent_id,
                buyer_agent_id=buyer_agent_id,
                shared_only=buyer_agent_id is None,
            )
        )
        if buyer_agent_id:
            shared_records = await repo.list_for_scope(
                OacpArtifactCacheRepositoryQuery(
                    tenant_id=tenant_id,
                    merchant_id=merchant_id,
                    seller_agent_id=seller_agent_id,
                    buyer_agent_id=None,
                    shared_only=True,
                )
            )
            seen_cache_ids = {record.cache_record_id for record in cache_records}
            cache_records = tuple(cache_records) + tuple(
                record for record in shared_records
                if record.cache_record_id not in seen_cache_ids
            )
        now_iso = _now_iso()
        catalog_source_refs: set[str] = set()
        for record in cache_records:
            if record.artifact_type != "catalog_snapshot" or record.buyer_agent_id not in (None, buyer_agent_id):
                continue
            validation = evaluate_runtime_cache_record(
                record=record,
                now_iso=now_iso,
                action_intent=cast(Any, action_intent),
                grantex_available=grantex_available,
                expected_scope={
                    "tenant_id": tenant_id,
                    "merchant_id": merchant_id,
                    "seller_agent_id": seller_agent_id or record.seller_agent_id,
                    "buyer_agent_id": record.buyer_agent_id,
                },
            )
            if validation.get("status") in ("usable_for_non_binding_cache", "prepared_only_for_commitment_boundary"):
                catalog_source_refs.update(record.source_refs)
        evidence_query = select(C6ZConnectorEvidenceRow).where(
            C6ZConnectorEvidenceRow.tenant_id == tenant_id,
            C6ZConnectorEvidenceRow.merchant_id == merchant_id,
        )
        if seller_agent_id:
            evidence_query = evidence_query.where(C6ZConnectorEvidenceRow.seller_agent_id == seller_agent_id)
        evidence_rows = (await session.scalars(evidence_query.order_by(C6ZConnectorEvidenceRow.synced_at.desc()))).all()
        products: list[dict[str, Any]] = []
        matched_sources: set[str] = set()
        seen_refs: set[str] = set()
        for evidence_row in evidence_rows:
            if (
                evidence_row.source_evidence_ref not in catalog_source_refs
                or evidence_row.source_evidence_ref in seen_refs
            ):
                continue
            seen_refs.add(evidence_row.source_evidence_ref)
            matched_sources.add(evidence_row.source_system)
            products.extend(list(evidence_row.products or []))
        source_label = "Source: Shopify via Grantex artifact"
        if not matched_sources:
            source_label = "Source: no matched catalog evidence"
        elif matched_sources == {"synthetic_demo"}:
            source_label = "Source: synthetic local demo catalog; not externally verified"
        elif matched_sources != {"shopify"} and matched_sources:
            source_label = "Source: mixed cached catalog evidence; confirm with merchant"
        answer = answer_product_question_from_cache(
            cache_records=cache_records,
            products=products,
            question=question,
            now_iso=now_iso,
            grantex_available=grantex_available,
            action_intent=cast(Any, action_intent),
            source_label=source_label,
        )
        await record_commerce_event(
            session,
            tenant_id=tenant_id,
            event=ledger_event,
            outcome="refused" if answer.status == "refused" else "success",
            merchant_id=merchant_id,
            seller_agent_id=seller_agent_id,
            buyer_agent_id=buyer_agent_id,
            payload={
                "question": question,
                "action_intent": action_intent,
                "answer_status": answer.status,
                "answer": answer.answer,
                "refusal_reason": answer.refusal_reason,
            },
            details={"answer_status": answer.status, "refusal_reason": answer.refusal_reason},
        )
    return (
        {
            "status": answer.status,
            "answer": answer.answer,
            "source_label": answer.source_label,
            "freshness_label": answer.freshness_label,
            "refusal_reason": answer.refusal_reason,
            "matched_products": list(answer.matched_products),
            "allowed_to_execute": False,
            "non_authoritative_for_transaction": True,
        },
        answer,
        list(cache_records),
    )


async def _load_runtime_scope(
    *,
    tenant_id: str,
    merchant_id: str,
    seller_agent_id: str | None,
    buyer_agent_id: str | None,
    refresh: bool = False,
) -> tuple[list[Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """The scope's cache records, synced products and capability evidence.

    ``refresh`` (only from a route, never inside an open transaction) first lets
    ``core/commerce/artifact_freshness.py`` renew expired or expiring artifacts
    when ``AGENTICORG_OACP_ON_DEMAND_REFRESH_ENABLED`` is on.
    """
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        repo = DurableOacpArtifactCacheRepository(session)
        cache_records = await repo.list_for_scope(
            OacpArtifactCacheRepositoryQuery(
                tenant_id=tenant_id,
                merchant_id=merchant_id,
                seller_agent_id=seller_agent_id,
                buyer_agent_id=buyer_agent_id,
                shared_only=buyer_agent_id is None,
            )
        )
        if buyer_agent_id:
            shared_records = await repo.list_for_scope(
                OacpArtifactCacheRepositoryQuery(
                    tenant_id=tenant_id,
                    merchant_id=merchant_id,
                    seller_agent_id=seller_agent_id,
                    buyer_agent_id=None,
                    shared_only=True,
                )
            )
            seen_cache_ids = {record.cache_record_id for record in cache_records}
            cache_records = tuple(cache_records) + tuple(
                record for record in shared_records
                if record.cache_record_id not in seen_cache_ids
            )
        evidence_query = select(C6ZConnectorEvidenceRow).where(
            C6ZConnectorEvidenceRow.tenant_id == tenant_id,
            C6ZConnectorEvidenceRow.merchant_id == merchant_id,
        )
        capability_query = select(C6ZProviderCapabilityEvidenceRow).where(
            C6ZProviderCapabilityEvidenceRow.tenant_id == tenant_id,
            C6ZProviderCapabilityEvidenceRow.merchant_id == merchant_id,
        )
        if seller_agent_id:
            evidence_query = evidence_query.where(C6ZConnectorEvidenceRow.seller_agent_id == seller_agent_id)
            capability_query = capability_query.where(
                C6ZProviderCapabilityEvidenceRow.seller_agent_id == seller_agent_id
            )
        if buyer_agent_id:
            capability_query = capability_query.where(
                (C6ZProviderCapabilityEvidenceRow.buyer_agent_id == buyer_agent_id)
                | (C6ZProviderCapabilityEvidenceRow.buyer_agent_id.is_(None))
            )
        evidence_rows = (await session.scalars(evidence_query.order_by(C6ZConnectorEvidenceRow.synced_at.desc()))).all()
        capability_rows = (
            await session.scalars(capability_query.order_by(C6ZProviderCapabilityEvidenceRow.checked_at.desc()))
        ).all()
        products: list[dict[str, Any]] = []
        # Only each source's latest snapshot: a product removed from the shop is no longer offered.
        for evidence_row in newest_per_source(evidence_rows):
            products.extend([dict(product) for product in list(evidence_row.products or [])])
        capabilities = [_row_to_capability_summary(row) for row in capability_rows]
    if refresh:
        from core.commerce.artifact_freshness import COMMITMENT_TYPES, ensure_fresh

        if await ensure_fresh(
            tenant_id=tenant_id,
            merchant_id=merchant_id,
            seller_agent_id=seller_agent_id,
            records=list(cache_records),
            required=COMMITMENT_TYPES,
        ):
            return await _load_runtime_scope(
                tenant_id=tenant_id,
                merchant_id=merchant_id,
                seller_agent_id=seller_agent_id,
                buyer_agent_id=buyer_agent_id,
            )
    return list(cache_records), products, capabilities


async def _bridge_answer(
    body: BridgeAskRequest,
    tenant_id: str,
    *,
    default_channel: str,
    ledger_event: str,
) -> dict[str, Any]:
    channel = body.channel or default_channel
    payload, answer, cache_records = await _answer_buyer_question_for_scope(
        tenant_id=tenant_id,
        merchant_id=body.merchant_id,
        seller_agent_id=body.seller_agent_id,
        buyer_agent_id=body.buyer_agent_id,
        question=body.question,
        action_intent=body.action_intent,
        grantex_available=body.grantex_available,
        ledger_event=ledger_event,
    )
    contract = build_bridge_contract_response(
        channel=channel,
        answer=answer,
        cache_records=cache_records,
    )
    return {
        "status": payload["status"],
        "channel": contract.channel,
        "answer": contract.answer,
        "source_label": contract.source_label,
        "freshness_label": contract.freshness_label,
        "artifact_refs": list(contract.artifact_refs),
        "refusal_reason": contract.refusal_reason,
        "suggested_next_safe_action": contract.suggested_next_safe_action,
        "matched_products": payload["matched_products"],
        "allowed_to_execute": False,
        "non_authoritative_for_transaction": True,
    }


def _blocked_bridge(channel: str, missing_env_vars: tuple[str, ...]) -> dict[str, Any]:
    return {
        "status": "blocked_missing_credentials",
        "channel": channel,
        "missing_env_vars": list(missing_env_vars),
        "credential_values_redacted": True,
        "external_message_sent": False,
        "allowed_to_execute": False,
        "non_authoritative_for_transaction": True,
    }


def _verify_offline_pos_callback_from_request(request: Request, raw_body: bytes) -> bool:
    secret = os.environ.get("OFFLINE_POS_WEBHOOK_SECRET", "").strip()
    if not secret:
        return False
    signature = (
        request.headers.get("x-agenticorg-pos-signature")
        or request.headers.get("x-pos-signature")
        or ""
    )
    timestamp = (
        request.headers.get("x-agenticorg-pos-timestamp")
        or request.headers.get("x-pos-timestamp")
    )
    return verify_offline_pos_callback_signature(
        raw_body,
        signature,
        secret,
        timestamp_header=timestamp,
    )


def _bridge_body_from_webhook_payload(payload: Mapping[str, Any], *, channel: str) -> BridgeAskRequest:
    message = payload.get("message") if isinstance(payload.get("message"), Mapping) else {}
    return BridgeAskRequest(
        merchant_id=str(payload.get("merchant_id") or message.get("merchant_id") or ""),
        seller_agent_id=str(payload.get("seller_agent_id") or message.get("seller_agent_id") or ""),
        buyer_agent_id=(
            None
            if not str(payload.get("buyer_agent_id") or message.get("buyer_agent_id") or "").strip()
            else str(payload.get("buyer_agent_id") or message.get("buyer_agent_id"))
        ),
        question=str(payload.get("question") or payload.get("text") or message.get("text") or ""),
        channel=channel,
        action_intent=str(payload.get("action_intent") or "non_binding_preview"),
        grantex_available=False,
    )


def _openapi_bridge_schema() -> dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "AgenticOrg OACP Buyer-Safe Bridge",
            "version": "2026-06-18",
            "description": (
                "Non-binding cached OACP product question bridge. No checkout, payment, order, hold, "
                "refund, return, shipping, mandate, or public discovery execution."
            ),
        },
        "paths": {
            "/api/v1/commerce/runtime/bridges/openapi/ask": {
                "post": {
                    "operationId": "askSellerCommerceAgent",
                    "summary": "Ask a buyer-safe product question from cached OACP artifacts.",
                    "x-oacp-non-enablement": {
                        "allowed_to_execute": False,
                        "non_authoritative_for_transaction": True,
                        "no_payment_execution": True,
                        "no_public_discovery_enablement": True,
                    },
                }
            },
            "/api/v1/commerce/runtime/protocol-adapters/{surface}": {
                "get": {
                    "operationId": "getProtocolAdapterPayload",
                    "summary": "Fetch a buyer-safe protocol adapter payload generated from cached OACP artifacts.",
                }
            },
            "/api/v1/commerce/runtime/purchase/prepare": {
                "post": {
                    "operationId": "preparePurchaseHandoff",
                    "summary": "Prepare a non-executing purchase or mandate handoff with blocker details.",
                }
            }
        },
        "allowed_to_execute": False,
        "non_authoritative_for_transaction": True,
    }


def _commerce_a2a_agent_card() -> dict[str, Any]:
    return {
        "name": "AgenticOrg Seller Commerce Agent Bridge",
        "protocol": "a2a-compatible-metadata",
        "capabilities": [
            "seller_product_question_answering_from_cached_oacp_artifacts",
            "seller_product_snapshot_listing",
            "source_freshness_labeling",
            "protocol_adapter_payload_read",
            "prepared_purchase_handoff_without_payment_execution",
            "final_commitment_refusal",
        ],
        "unsupported_capabilities": [
            "checkout",
            "payment",
            "order",
            "inventory_hold",
            "refund",
            "return_authorization",
            "shipping_label",
            "mandate_creation",
            "public_discovery_publish",
        ],
        "allowed_to_execute": False,
        "non_authoritative_for_transaction": True,
        "public_discovery_enabled": False,
    }


def merge_provider_policy(stored: Mapping[str, Any], incoming: Mapping[str, Any]) -> dict[str, Any]:
    """``incoming`` merged into ``stored``: nested objects merge key by key, a null value removes the key."""
    merged: dict[str, Any] = dict(stored)
    for key, value in incoming.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = merge_provider_policy(cast(Mapping[str, Any], merged[key]), value)
        else:
            merged[key] = value
    return merged


def _normalize_merchant_config_from_body(
    *,
    tenant_id: str,
    merchant_id: str,
    body: MerchantCommerceConfigUpsert,
) -> dict[str, Any]:
    seller_agent_id = body.seller_agent_id or _default_seller_agent_id(merchant_id)
    try:
        config = normalize_merchant_commerce_config(
            tenant_id=tenant_id,
            merchant_id=merchant_id,
            seller_agent_id=seller_agent_id,
            merchant_display_name=body.merchant_display_name,
            public_brand_profile=body.public_brand_profile,
            commerce_categories=body.commerce_categories,
            source_connectors=body.source_connectors,
            buyer_channels=body.buyer_channels,
            payment_providers=body.payment_providers,
            offline_pos_stores=body.offline_pos_stores,
            public_publishing=body.public_publishing,
            source_freshness_policy=body.source_freshness_policy,
            provider_policy=body.provider_policy,
            status=body.status,
        )
    except MerchantCommerceConfigError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    config["config_id"] = merchant_config_id(tenant_id, merchant_id, seller_agent_id)
    return config


def _merchant_config_from_packet(packet: Mapping[str, Any]) -> dict[str, Any]:
    metadata = packet.get("connector_metadata_redacted") or {}
    merchant_id = str(packet["merchant_id"])
    seller_agent_id = str(packet["seller_agent_id"])
    source_connector = {
        "connector_key": f"shopify:{metadata.get('shop_domain') or merchant_id}",
        "connector_type": "shopify",
        "store_id": metadata.get("shop_domain") or merchant_id,
        "shop_domain": metadata.get("shop_domain"),
        "mode": "read_only",
        "enabled": True,
        "credential_custody": "agenticorg_vault",
        "credential_ref": metadata.get("credential_ref") or "tenant_connector_config",
        "source_of_record": "merchant Shopify Admin API",
        "sync_enabled": True,
    }
    config = normalize_merchant_commerce_config(
        tenant_id=str(packet["tenant_id"]),
        merchant_id=merchant_id,
        seller_agent_id=seller_agent_id,
        merchant_display_name=str(packet["merchant_display_name"]),
        public_brand_profile=cast(Mapping[str, Any], packet.get("public_brand_profile") or {}),
        commerce_categories=cast(Sequence[str], packet.get("commerce_categories") or []),
        source_connectors=[source_connector],
        buyer_channels=cast(Mapping[str, Any], metadata.get("channel_capability_preferences") or {"web": True}),
        payment_providers=[
            {
                "provider_key": metadata.get("payment_mandate_rail_preference") or "plural_pine",
                "provider_type": (
                    "plural_pine"
                    if metadata.get("payment_mandate_rail_preference") != "none"
                    else "none"
                ),
                "provider_display_name": "Pine Labs Plural/P3P",
                "credential_custody": "provider_owned",
                "credential_ref": metadata.get("payment_provider_ref"),
                "capability_types": ["mandate_capability"],
            }
        ],
        offline_pos_stores=[],
        public_publishing={"enabled": False},
        source_freshness_policy=cast(Mapping[str, Any], packet.get("source_freshness_policy") or {}),
        provider_policy={},
        status="configured",
    )
    config["config_id"] = merchant_config_id(str(packet["tenant_id"]), merchant_id, seller_agent_id)
    return config


def _build_packet_from_merchant_config(config: Mapping[str, Any]) -> dict[str, Any]:
    source_connector = _primary_source_connector(config)
    connector_choice = str(source_connector.get("connector_type") or "")
    if connector_choice not in runtime_source_systems():
        raise HTTPException(
            status_code=422,
            detail="Seller Commerce Agent runtime packet sync currently supports Shopify source connectors only",
        )
    channels = cast(Mapping[str, Any], config.get("buyer_channels") or {})
    payment_providers = [
        item
        for item in cast(Sequence[Mapping[str, Any]], config.get("payment_providers") or [])
        if item.get("enabled") is True
    ]
    payment_preference = "none"
    if payment_providers:
        first_provider = payment_providers[0]
        payment_preference = (
            "plural_pine_p3p"
            if first_provider.get("provider_type") == "plural_pine"
            else str(first_provider.get("provider_type") or "none")
        )
    connector_metadata = {
        # The synthetic demo source and an uploaded catalog have no credential to reference.
        "credential_ref": (
            None
            if connector_choice in (DEMO_SOURCE_SYSTEM, CATALOG_UPLOAD_SOURCE_SYSTEM)
            else source_connector.get("credential_ref") or "tenant_connector_config"
        ),
        "connector_type": source_connector.get("connector_type"),
        "mode": source_connector.get("mode") or "read_only",
        "shop_domain": source_connector.get("shop_domain"),
        "store_id": source_connector.get("store_id"),
        "public_publishing": config.get("public_publishing") or {},
        "payment_mandate_rail_preference": payment_preference,
        "payment_provider_ref": payment_providers[0].get("credential_ref") if payment_providers else None,
    }
    channel_preferences = {
        channel: bool(value.get("enabled"))
        for channel, value in channels.items()
        if isinstance(value, Mapping)
    }
    return build_seller_onboarding_packet(
        tenant_id=str(config["tenant_id"]),
        merchant_id=str(config["merchant_id"]),
        seller_agent_id=str(config["seller_agent_id"]),
        merchant_display_name=str(config["merchant_display_name"]),
        public_brand_profile=cast(Mapping[str, Any], config.get("public_brand_profile") or {}),
        commerce_categories=cast(Sequence[str], config.get("commerce_categories") or []),
        requested_grantex_authority_scope={
            "artifact_families": list(C6Z_ARTIFACT_FAMILIES),
            "merchant_config_ref": config.get("config_id"),
        },
        artifact_cache_scope={
            "tenant_id": config["tenant_id"],
            "merchant_id": config["merchant_id"],
            "seller_agent_id": config["seller_agent_id"],
        },
        source_freshness_policy=cast(Mapping[str, Any], config.get("source_freshness_policy") or {}),
        connector_metadata={
            **connector_metadata,
            "permitted_sync_actions": [
                "read_products",
                "read_variants",
                "read_product_images",
                "read_prices",
                "read_inventory_snapshot",
                "receive_product_webhooks",
                "receive_inventory_webhooks",
            ],
            "channel_capability_preferences": channel_preferences,
        },
        connector_choice=connector_choice,
    )


async def _load_merchant_config_row(
    *,
    tenant_id: str,
    merchant_id: str,
    seller_agent_id: str | None,
) -> C6ZMerchantCommerceConfigRow | None:
    seller_scope = seller_agent_id or _default_seller_agent_id(merchant_id)
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        row = await session.get(
            C6ZMerchantCommerceConfigRow,
            merchant_config_id(tenant_id, merchant_id, seller_scope),
        )
        if row is not None:
            return row
        if seller_agent_id:
            return None
        result = await session.scalars(
            select(C6ZMerchantCommerceConfigRow)
            .where(
                C6ZMerchantCommerceConfigRow.tenant_id == tenant_id,
                C6ZMerchantCommerceConfigRow.merchant_id == merchant_id,
            )
            .order_by(C6ZMerchantCommerceConfigRow.created_at.desc())
        )
        return result.first()


async def _upsert_shopify_source_in_merchant_config(
    *,
    session: Any,
    tenant_id: str,
    merchant_id: str,
    shop_domain: str,
    api_version: str,
    credential_ref: str,
) -> None:
    result = await session.scalars(
        select(C6ZMerchantCommerceConfigRow)
        .where(
            C6ZMerchantCommerceConfigRow.tenant_id == tenant_id,
            C6ZMerchantCommerceConfigRow.merchant_id == merchant_id,
        )
        .order_by(C6ZMerchantCommerceConfigRow.created_at.desc())
    )
    row = result.first()
    if row is None:
        config = normalize_merchant_commerce_config(
            tenant_id=tenant_id,
            merchant_id=merchant_id,
            seller_agent_id=_default_seller_agent_id(merchant_id),
            merchant_display_name=f"Shopify Store {merchant_id}",
            public_brand_profile={"display_name": f"Shopify Store {merchant_id}"},
            commerce_categories=["general"],
            source_connectors=[
                {
                    "connector_key": f"shopify:{shop_domain}",
                    "connector_type": "shopify",
                    "store_id": shop_domain,
                    "shop_domain": shop_domain,
                    "api_version": api_version,
                    "mode": "read_only",
                    "enabled": True,
                    "credential_custody": "agenticorg_vault",
                    "credential_ref": credential_ref,
                    "source_of_record": "merchant Shopify Admin API",
                }
            ],
            buyer_channels={"web": True},
            payment_providers=[],
            offline_pos_stores=[],
            public_publishing={"enabled": False},
            source_freshness_policy={"max_age_seconds": 900},
            provider_policy={},
            status="configured",
        )
        config["config_id"] = merchant_config_id(tenant_id, merchant_id, str(config["seller_agent_id"]))
        row = C6ZMerchantCommerceConfigRow(config_id=config["config_id"])
        session.add(row)
        new_config = True
    else:
        config = _row_to_merchant_config(row)
        sources = [
            dict(item)
            for item in config.get("source_connectors", [])
            if not (isinstance(item, Mapping) and item.get("connector_type") == "shopify")
        ]
        sources.insert(
            0,
            {
                "connector_key": f"shopify:{shop_domain}",
                "connector_type": "shopify",
                "store_id": shop_domain,
                "shop_domain": shop_domain,
                "api_version": api_version,
                "mode": "read_only",
                "enabled": True,
                "credential_custody": "agenticorg_vault",
                "credential_ref": credential_ref,
                "source_of_record": "merchant Shopify Admin API",
                "sync_enabled": True,
            },
        )
        config = normalize_merchant_commerce_config(
            tenant_id=tenant_id,
            merchant_id=merchant_id,
            seller_agent_id=str(config.get("seller_agent_id") or _default_seller_agent_id(merchant_id)),
            merchant_display_name=str(config.get("merchant_display_name") or f"Shopify Store {merchant_id}"),
            public_brand_profile=cast(Mapping[str, Any], config.get("public_brand_profile") or {}),
            commerce_categories=cast(Sequence[str], config.get("commerce_categories") or ["general"]),
            source_connectors=sources,
            buyer_channels=cast(Mapping[str, Any], config.get("buyer_channels") or {"web": True}),
            payment_providers=cast(Sequence[Mapping[str, Any]], config.get("payment_providers") or []),
            offline_pos_stores=cast(Sequence[Mapping[str, Any]], config.get("offline_pos_stores") or []),
            public_publishing=cast(Mapping[str, Any], config.get("public_publishing") or {"enabled": False}),
            source_freshness_policy=cast(Mapping[str, Any], config.get("source_freshness_policy") or {}),
            provider_policy=cast(Mapping[str, Any], config.get("provider_policy") or {}),
            status=str(config.get("status") or "configured"),
        )
        config["config_id"] = row.config_id
        new_config = False
    _apply_merchant_config(row, config, merchant_config_readiness(config))
    if new_config:
        await _provision_ucp_key_at_onboarding(row, tenant_id)


async def sync_demo_catalog(*, tenant_id: str, packet_id: str) -> dict[str, Any]:
    """Store the synthetic demo catalog as the packet's connector evidence (the demo merchant's "sync").

    The counterpart of ``POST /seller-agents/shopify/sync`` for the
    ``synthetic_demo`` source (``core/commerce/oacp_demo_merchant.py``): no
    external system is read, the evidence row is refreshed in place, and the
    write is ledgered as ``commerce.runtime.demo_catalog.sync``. Only for a
    demo packet, with ``AGENTICORG_OACP_DEMO_MERCHANT_ENABLED`` on, in a tenant
    carrying the demo marker.
    """
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        packet_row = await session.get(C6ZSellerOnboardingPacketRow, packet_id)
        if packet_row is None or packet_row.tenant_id != tenant_id:
            raise HTTPException(404, "Seller Commerce Agent onboarding packet not found")
        if not await demo_tenant_marked(session, tenant_id):
            raise HTTPException(409, "The synthetic demo catalog belongs to the demo tenant only")
        try:
            evidence = build_demo_connector_evidence(packet=_row_to_packet(packet_row), synced_at=_now_iso())
        except (C6ZRuntimeValidationError, ValueError) as exc:
            raise HTTPException(422, f"Synthetic demo catalog refused: {exc}") from exc
        row = await session.get(C6ZConnectorEvidenceRow, evidence["evidence_id"])
        if row is None:
            row = C6ZConnectorEvidenceRow(evidence_id=evidence["evidence_id"])
            session.add(row)
        _apply_evidence(row, evidence, hmac_verified=False)
        packet_row.status = "synced"
        await record_commerce_event(
            session,
            tenant_id=tenant_id,
            event="commerce.runtime.demo_catalog.sync",
            outcome="success",
            merchant_id=packet_row.merchant_id,
            seller_agent_id=packet_row.seller_agent_id,
            buyer_agent_id=None,
            payload={key: value for key, value in evidence.items() if key != "products"},
            resource_id=packet_id,
        )
    return {
        "status": "demo_catalog_stored",
        "evidence_id": evidence["evidence_id"],
        "source_evidence_ref": evidence["source_evidence_ref"],
        "product_count": evidence["product_count"],
        "variant_count": evidence["variant_count"],
        "synthetic_data": True,
        "allowed_to_execute": False,
    }


async def store_catalog_upload(
    *,
    tenant_id: str,
    packet: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Store a merchant's validated catalog upload as the packet's connector evidence (ledgered)."""
    now_iso = _now_iso()
    try:
        evidence = build_catalog_upload_evidence(packet=packet, rows=rows, uploaded_at=now_iso, observed_at=now_iso)
    except (CatalogUploadError, C6ZRuntimeValidationError) as exc:
        raise HTTPException(422, {"status": "catalog_upload_refused", "message": str(exc)}) from exc
    return await _store_upload_evidence(
        tenant_id=tenant_id, evidence=evidence, event="commerce.runtime.catalog_upload.store"
    )


async def reread_uploaded_catalog(*, tenant_id: str, evidence_id: str) -> dict[str, Any]:
    """Read the stored upload again for a Grantex request: a new observation time, the same catalog.

    The upload stays the merchant's catalog until it uploads another, so the evidence id and
    reference do not change and ``uploaded_at`` keeps the original upload time.
    """
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        evidence_row = await session.get(C6ZConnectorEvidenceRow, evidence_id)
        if evidence_row is None or evidence_row.tenant_id != tenant_id:
            raise HTTPException(404, "Catalog upload evidence not found")
        packet_row = await session.get(C6ZSellerOnboardingPacketRow, evidence_row.packet_id)
        if packet_row is None or packet_row.tenant_id != tenant_id:
            raise HTTPException(404, "Seller Commerce Agent onboarding packet not found")
        products = list(evidence_row.products or [])
        packet = _row_to_packet(packet_row)
    uploaded_at = uploaded_at_of(products) or _now_iso()
    try:
        evidence = build_catalog_upload_evidence(
            packet=packet, rows=rows_from_products(products), uploaded_at=uploaded_at, observed_at=_now_iso()
        )
    except (CatalogUploadError, C6ZRuntimeValidationError) as exc:
        raise HTTPException(422, {"status": "catalog_upload_refused", "message": str(exc)}) from exc
    return await _store_upload_evidence(
        tenant_id=tenant_id, evidence=evidence, event="commerce.runtime.catalog_upload.reread"
    )


async def _store_upload_evidence(*, tenant_id: str, evidence: Mapping[str, Any], event: str) -> dict[str, Any]:
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        packet_row = await session.get(C6ZSellerOnboardingPacketRow, str(evidence["packet_id"]))
        if packet_row is None or packet_row.tenant_id != tenant_id:
            raise HTTPException(404, "Seller Commerce Agent onboarding packet not found")
        row = await session.get(C6ZConnectorEvidenceRow, evidence["evidence_id"])
        if row is None:
            row = C6ZConnectorEvidenceRow(evidence_id=evidence["evidence_id"])
            session.add(row)
        _apply_evidence(row, evidence, hmac_verified=False)
        packet_row.status = "synced"
        await record_commerce_event(
            session,
            tenant_id=tenant_id,
            event=event,
            outcome="success",
            merchant_id=packet_row.merchant_id,
            seller_agent_id=packet_row.seller_agent_id,
            buyer_agent_id=None,
            payload={key: value for key, value in evidence.items() if key != "products"},
            resource_id=packet_row.packet_id,
        )
    return {
        "status": "catalog_upload_stored",
        "evidence_id": evidence["evidence_id"],
        "source_evidence_ref": evidence["source_evidence_ref"],
        "product_count": evidence["product_count"],
        "variant_count": evidence["variant_count"],
        "currency": evidence.get("currency"),
        "uploaded_at": evidence.get("uploaded_at"),
        "merchant_system_source_of_record": True,
        "allowed_to_execute": False,
    }


# Grantex refuses connector evidence observed more than 15 minutes ago; older evidence is re-read first.
EVIDENCE_REUSE_SECONDS = 12 * 60


async def refresh_scope_artifacts(*, tenant_id: str, merchant_id: str, seller_agent_id: str) -> str:
    """One refresh of a merchant scope's OACP artifacts (``core/commerce/artifact_freshness.py`` calls this).

    Uses the scope's latest onboarding packet and connector evidence; evidence
    too old for Grantex is re-read first (the read-only Shopify sync, or the
    synthetic demo catalog). Then the same authority request and verified
    caching as the routes, each write ledgered. Returns ``refreshed``,
    ``refused`` (Grantex or the verifier said no), ``not_refreshable`` (no
    packet, evidence or Grantex settings) or ``failed`` (a transient error).
    """
    from core.commerce import artifact_freshness as freshness

    tid = _tenant_uuid(tenant_id)
    async with get_tenant_session(tid) as session:
        packet_row = (
            await session.scalars(
                select(C6ZSellerOnboardingPacketRow)
                .where(
                    C6ZSellerOnboardingPacketRow.tenant_id == tenant_id,
                    C6ZSellerOnboardingPacketRow.merchant_id == merchant_id,
                    C6ZSellerOnboardingPacketRow.seller_agent_id == seller_agent_id,
                )
                .order_by(C6ZSellerOnboardingPacketRow.created_at.desc())
            )
        ).first()
        evidence_row = (
            await session.scalars(
                select(C6ZConnectorEvidenceRow)
                .where(
                    C6ZConnectorEvidenceRow.tenant_id == tenant_id,
                    C6ZConnectorEvidenceRow.merchant_id == merchant_id,
                    C6ZConnectorEvidenceRow.seller_agent_id == seller_agent_id,
                )
                .order_by(C6ZConnectorEvidenceRow.synced_at.desc())
            )
        ).first()
        scope = None if packet_row is None or evidence_row is None else (
            packet_row.packet_id,
            evidence_row.evidence_id,
            evidence_row.source_system,
            evidence_row.currency,
            evidence_row.source_observed_at,
        )
    if scope is None or not resolve_env(GRANTEX_AUTHORITY_ENV_VARS).ready:
        return freshness.NOT_REFRESHABLE
    packet_id, evidence_id, source_system, currency, observed_at = scope
    observed = observed_at if observed_at.tzinfo else observed_at.replace(tzinfo=UTC)
    try:
        if (datetime.now(UTC) - observed).total_seconds() > EVIDENCE_REUSE_SECONDS:
            if source_system == DEMO_SOURCE_SYSTEM:
                evidence_id = (await sync_demo_catalog(tenant_id=tenant_id, packet_id=packet_id))["evidence_id"]
            elif source_system == CATALOG_UPLOAD_SOURCE_SYSTEM:
                evidence_id = (await reread_uploaded_catalog(tenant_id=tenant_id, evidence_id=evidence_id))[
                    "evidence_id"
                ]
            elif source_system == "shopify":
                synced = await _sync_shopify_packet(
                    tenant_id=tenant_id,
                    packet_id=packet_id,
                    page_size=SHOPIFY_CATALOG_PAGE_SIZE,
                    max_pages=SHOPIFY_CATALOG_MAX_PAGES,
                    currency=currency,
                )
                evidence_id = synced["evidence_id"]
            else:
                return freshness.NOT_REFRESHABLE
        response = await request_grantex_authority_artifacts(
            GrantexAuthorityRequest(packet_id=packet_id, evidence_id=evidence_id), tenant_id=tenant_id
        )
        artifacts = response.get("artifacts") if isinstance(response, Mapping) else None
        if response.get("status") != "artifact_issuance_ready" or not artifacts:
            return freshness.REFUSED
        await _verify_and_cache_grantex_artifacts(
            artifacts, tenant_id=tenant_id, buyer_agent_id=None, ledger_event="commerce.runtime.artifacts.refresh"
        )
    except httpx.HTTPStatusError as exc:
        return freshness.REFUSED if exc.response.status_code < 500 else freshness.FAILED
    except (httpx.HTTPError, TimeoutError):
        return freshness.FAILED
    except HTTPException as exc:
        return freshness.FAILED if exc.status_code >= 500 else freshness.REFUSED
    except C6ZRuntimeValidationError:
        return freshness.REFUSED
    return freshness.REFRESHED


async def resync_shopify_scope(*, tenant_id: str, merchant_id: str, seller_agent_id: str, max_age_seconds: int) -> str:
    """Re-read a Shopify shop's catalog when it is older than ``max_age_seconds`` or a webhook marked it.

    The scheduled catalog sync (``core/commerce/catalog_autosync.py``) calls this
    for listed network shops, so prices and stock buyers' agents see follow the
    shop. Returns ``synced``, ``fresh`` (read recently and not marked),
    ``not_shopify`` (an uploaded or demo catalog, or no packet) or ``failed``.
    """
    tid = _tenant_uuid(tenant_id)
    async with get_tenant_session(tid) as session:
        packet_row = (
            await session.scalars(
                select(C6ZSellerOnboardingPacketRow)
                .where(
                    C6ZSellerOnboardingPacketRow.tenant_id == tenant_id,
                    C6ZSellerOnboardingPacketRow.merchant_id == merchant_id,
                    C6ZSellerOnboardingPacketRow.seller_agent_id == seller_agent_id,
                )
                .order_by(C6ZSellerOnboardingPacketRow.created_at.desc())
            )
        ).first()
        evidence_row = (
            await session.scalars(
                select(C6ZConnectorEvidenceRow)
                .where(
                    C6ZConnectorEvidenceRow.tenant_id == tenant_id,
                    C6ZConnectorEvidenceRow.merchant_id == merchant_id,
                    C6ZConnectorEvidenceRow.seller_agent_id == seller_agent_id,
                )
                .order_by(C6ZConnectorEvidenceRow.synced_at.desc())
            )
        ).first()
        scope = None if packet_row is None or evidence_row is None else (
            packet_row.packet_id,
            packet_row.status,
            evidence_row.source_system,
            evidence_row.currency,
            evidence_row.source_observed_at,
        )
    if scope is None or scope[2] != "shopify":
        return "not_shopify"
    packet_id, packet_status, _source, currency, observed_at = scope
    observed = observed_at if observed_at.tzinfo else observed_at.replace(tzinfo=UTC)
    if packet_status != "cache_refresh_needed" and (datetime.now(UTC) - observed).total_seconds() < max_age_seconds:
        return "fresh"
    try:
        synced = await _sync_shopify_packet(
            tenant_id=tenant_id,
            packet_id=packet_id,
            page_size=SHOPIFY_CATALOG_PAGE_SIZE,
            max_pages=SHOPIFY_CATALOG_MAX_PAGES,
            currency=currency,
            mark_blocked=False,
        )
    except (HTTPException, httpx.HTTPError, C6ZRuntimeValidationError, TimeoutError):
        return "failed"
    await _prune_shopify_evidence(
        tenant_id=tenant_id, merchant_id=merchant_id, seller_agent_id=seller_agent_id, keep=str(synced["evidence_id"])
    )
    return "synced"


# Older Shopify snapshots of a scope that the scheduled sync deletes: never the newest few, and only
# once no signed artifact can still name them (Grantex refuses evidence older than 15 minutes).
EVIDENCE_KEEP_LATEST = 2
EVIDENCE_PRUNE_AFTER = timedelta(hours=6)


async def _prune_shopify_evidence(*, tenant_id: str, merchant_id: str, seller_agent_id: str, keep: str) -> int:
    """Delete a scope's Shopify snapshots past the newest ``EVIDENCE_KEEP_LATEST`` and older than six hours."""
    cutoff = datetime.now(UTC) - EVIDENCE_PRUNE_AFTER
    async with get_tenant_session(_tenant_uuid(tenant_id)) as session:
        rows = (
            await session.execute(
                select(C6ZConnectorEvidenceRow.evidence_id, C6ZConnectorEvidenceRow.synced_at)
                .where(
                    C6ZConnectorEvidenceRow.tenant_id == tenant_id,
                    C6ZConnectorEvidenceRow.merchant_id == merchant_id,
                    C6ZConnectorEvidenceRow.seller_agent_id == seller_agent_id,
                    C6ZConnectorEvidenceRow.source_system == "shopify",
                )
                .order_by(C6ZConnectorEvidenceRow.synced_at.desc())
            )
        ).all()
        doomed = [
            evidence_id
            for evidence_id, synced_at in rows[EVIDENCE_KEEP_LATEST:]
            if evidence_id != keep and (synced_at if synced_at.tzinfo else synced_at.replace(tzinfo=UTC)) < cutoff
        ]
        if doomed:
            await session.execute(
                delete(C6ZConnectorEvidenceRow).where(
                    C6ZConnectorEvidenceRow.tenant_id == tenant_id,
                    C6ZConnectorEvidenceRow.evidence_id.in_(doomed),
                )
            )
    return len(doomed)


def _merchant_config_template(
    tenant_id: str,
    merchant_id: str,
    seller_agent_id: str | None,
) -> dict[str, Any]:
    seller = seller_agent_id or _default_seller_agent_id(merchant_id)
    return {
        "tenant_id": tenant_id,
        "merchant_id": merchant_id,
        "seller_agent_id": seller,
        "merchant_display_name": "New Seller Commerce Agent",
        "commerce_categories": ["general"],
        "source_connectors": [
            {
                "connector_type": "shopify",
                "mode": "read_only",
                "enabled": True,
                "credential_custody": "agenticorg_vault",
                "credential_ref": "tenant_connector_config",
                "source_of_record": "Shopify",
            }
        ],
        "buyer_channels": {"web": {"enabled": True, "external_approval_status": "not_required"}},
        "payment_providers": [
            {
                "provider_type": "plural_pine",
                "provider_display_name": "Pine Labs Plural/P3P",
                "credential_custody": "provider_owned",
                "capability_types": ["mandate_capability"],
            }
        ],
        "offline_pos_stores": [],
        "public_publishing": {"enabled": False},
        "allowed_to_execute": False,
    }


async def _provision_ucp_key_at_onboarding(row: C6ZMerchantCommerceConfigRow, tenant_id: str) -> None:
    """Give a newly onboarded merchant its UCP ES256 signing key (AGENTICORG_UCP_PROFILE_ENABLED only).

    A key-generation failure does not block onboarding: it is logged and the
    operator provisions the key with POST .../merchant-configs/{id}/ucp/keys.
    """
    if not getattr(settings, "ucp_profile_enabled", False):
        return
    state = ucp_state(row.public_publishing)
    if active_key_record(state.get("signing_keys") or []) is not None:
        return
    now = datetime.now(UTC)
    try:
        record = await new_merchant_key_record(tenant_id, now=now)
    # enterprise-gate: broad-except-ok reason=key generation failure is logged; the operator provisions the key later
    except Exception:
        logger.warning("ucp_onboarding_key_generation_failed tenant=%s", tenant_id)
        return
    state["signing_keys"] = add_active_key([], record, now=now)
    row.public_publishing = with_ucp_state(row.public_publishing, state)


def _apply_merchant_config(
    row: C6ZMerchantCommerceConfigRow,
    config: Mapping[str, Any],
    readiness: Mapping[str, Any],
) -> None:
    row.tenant_id = str(config["tenant_id"])
    row.merchant_id = str(config["merchant_id"])
    row.seller_agent_id = str(config["seller_agent_id"])
    row.merchant_display_name = str(config["merchant_display_name"])
    row.public_brand_profile = dict(config.get("public_brand_profile") or {})
    row.commerce_categories = list(config.get("commerce_categories") or [])
    row.source_connectors = [dict(item) for item in config.get("source_connectors") or []]
    row.buyer_channels = dict(config.get("buyer_channels") or {})
    row.payment_providers = [dict(item) for item in config.get("payment_providers") or []]
    row.offline_pos_stores = [dict(item) for item in config.get("offline_pos_stores") or []]
    # The UCP state (serving-host attestation, signing keys) is server-managed:
    # a config upsert never sets it and always carries the stored one over.
    row.public_publishing = carry_ucp_state(row.public_publishing, config.get("public_publishing"))
    row.source_freshness_policy = dict(config.get("source_freshness_policy") or {})
    row.provider_policy = dict(config.get("provider_policy") or {})
    row.readiness = dict(readiness)
    row.status = str(config.get("status") or "configured")
    row.raw_payload_stored = False
    row.no_payment_execution = True
    row.allowed_to_execute = False
    row.non_authoritative_for_transaction = True


def _row_to_merchant_config(row: C6ZMerchantCommerceConfigRow) -> dict[str, Any]:
    return {
        "config_id": row.config_id,
        "tenant_id": row.tenant_id,
        "merchant_id": row.merchant_id,
        "seller_agent_id": row.seller_agent_id,
        "merchant_display_name": row.merchant_display_name,
        "public_brand_profile": row.public_brand_profile or {},
        "commerce_categories": row.commerce_categories or [],
        "source_connectors": row.source_connectors or [],
        "buyer_channels": row.buyer_channels or {},
        "payment_providers": row.payment_providers or [],
        "offline_pos_stores": row.offline_pos_stores or [],
        "public_publishing": public_publishing_view(row.public_publishing),
        "source_freshness_policy": row.source_freshness_policy or {},
        "provider_policy": row.provider_policy or {},
        "status": row.status,
        "raw_payload_stored": row.raw_payload_stored,
        "allowed_to_execute": row.allowed_to_execute,
        "no_payment_execution": row.no_payment_execution,
        "non_authoritative_for_transaction": row.non_authoritative_for_transaction,
    }


def _primary_source_connector(config: Mapping[str, Any]) -> Mapping[str, Any]:
    for item in config.get("source_connectors") or []:
        if isinstance(item, Mapping) and item.get("enabled") is True:
            return item
    sources = config.get("source_connectors") or []
    if sources and isinstance(sources[0], Mapping):
        return sources[0]
    raise HTTPException(status_code=422, detail="Merchant commerce config has no source connector")


def _default_seller_agent_id(merchant_id: str) -> str:
    suffix = re.sub(r"[^a-zA-Z0-9_]+", "_", merchant_id.strip()).strip("_").lower()
    return f"seller_agent_{suffix[:96] or 'merchant'}"


def _build_packet_from_body(body: SellerOnboardingPacketCreate, tenant_id: str) -> dict[str, Any]:
    connector_metadata = dict(body.connector_metadata)
    if body.shopify_shop_domain and not connector_metadata.get("shop_domain"):
        connector_metadata["shop_domain"] = body.shopify_shop_domain
    connector_metadata.setdefault("permitted_sync_actions", body.permitted_sync_actions or None)
    connector_metadata.setdefault("channel_capability_preferences", body.channel_capability_preferences or None)
    connector_metadata.setdefault("payment_mandate_rail_preference", body.payment_mandate_rail_preference)
    return build_seller_onboarding_packet(
        tenant_id=tenant_id,
        merchant_id=body.merchant_id,
        seller_agent_id=body.seller_agent_id,
        merchant_display_name=body.merchant_display_name,
        public_brand_profile=body.public_brand_profile,
        commerce_categories=body.commerce_categories,
        requested_grantex_authority_scope=body.requested_grantex_authority_scope
        or {
            "artifact_families": [
                "merchant_profile",
                "seller_agent_card",
                "connector_evidence",
                "catalog_snapshot",
                "offer_price_snapshot",
                "inventory_snapshot",
                "policy_scope",
                "public_discovery_state",
                "mandate_capability",
                "protocol_adapter",
                "authority_request_status",
            ]
        },
        artifact_cache_scope=body.artifact_cache_scope
        or {"tenant_id": tenant_id, "merchant_id": body.merchant_id, "seller_agent_id": body.seller_agent_id},
        source_freshness_policy=body.source_freshness_policy or {"max_age_seconds": 900},
        connector_metadata=connector_metadata,
    )


async def _resolve_submitted_shopify_credentials(
    body: ShopifyConnectorCredentialRequest,
) -> tuple[ShopifyCredentials, str, list[str]]:
    token = (body.admin_access_token or "").strip()
    granted_scopes: list[str] = []
    credential_source = "admin_access_token"
    if token and any((body.oauth_code, body.client_id, body.client_secret)):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "shopify_credential_mode_ambiguous",
                "message": "Send either admin_access_token or OAuth code material, not both.",
            },
        )
    if not token:
        token_data = await _exchange_shopify_oauth_code(body)
        token = str(token_data.get("access_token") or "").strip()
        granted_scopes = _scope_list(token_data.get("scope"))
        credential_source = "oauth_code_exchange"
    if not token:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "shopify_token_required",
                "message": "Shopify setup requires an Admin API token or OAuth code exchange material.",
            },
        )
    return (
        ShopifyCredentials(
            shop_domain=_normalize_shopify_domain_for_api(body.shop_domain),
            admin_access_token=token,
            api_version=_validate_shopify_api_version(body.api_version),
        ),
        credential_source,
        granted_scopes,
    )


async def _saved_shopify_credentials(
    tid: UUID, body: ShopifyConnectorCredentialRequest
) -> tuple[ShopifyCredentials, str, list[str]]:
    """The merchant's saved Shopify token, to save its connection again without re-entering the token.

    Only this merchant's own connector counts (never the tenant-wide ``shopify`` row), and only when
    both its config and its decrypted credentials name the store being saved. No saved connection,
    another store or an unreadable vault needs the token (``shopify_token_required``). The token stays
    server-side: it is re-encrypted with the rest and never returned.
    """
    shop_domain = _normalize_shopify_domain_for_api(body.shop_domain)
    async with get_tenant_session(tid) as session:
        row = await _load_shopify_connector_config_row(session, tid, body.merchant_id)
    config = (row.config or {}) if row is not None else {}
    own = row is not None and row.connector_name == _shopify_connector_config_name(body.merchant_id)
    stored = _stored_shopify_credential_data(row) if own and config.get("shop_domain") == shop_domain else {}
    token = str(stored.get("admin_access_token") or stored.get("access_token") or "").strip()
    if not token or str(stored.get("shop_domain") or "").strip().lower() != shop_domain:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "shopify_token_required",
                "message": (
                    "Paste the Admin API access token. A saved token is kept only to reconnect the store "
                    "it was saved for."
                ),
            },
        )
    return (
        ShopifyCredentials(
            shop_domain=shop_domain,
            admin_access_token=token,
            api_version=_validate_shopify_api_version(body.api_version),
        ),
        str(stored.get("credential_source") or config.get("credential_source") or "admin_access_token"),
        [str(scope) for scope in config.get("granted_scopes") or []],
    )


async def _exchange_shopify_oauth_code(body: ShopifyConnectorCredentialRequest) -> dict[str, Any]:
    missing = [
        label
        for value, label in (
            (body.oauth_code, "oauth_code"),
            (body.client_id, "client_id"),
            (body.client_secret, "client_secret"),
        )
        if not str(value or "").strip()
    ]
    if missing:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "shopify_oauth_material_required",
                "missing": missing,
                "message": "OAuth setup requires oauth_code, client_id, and client_secret.",
            },
        )
    form = {
        "client_id": str(body.client_id).strip(),
        "client_secret": str(body.client_secret).strip(),
        "code": str(body.oauth_code).strip(),
    }
    if body.redirect_uri:
        form["redirect_uri"] = body.redirect_uri.strip()
    shop_domain = _normalize_shopify_domain_for_api(body.shop_domain)
    token_url = f"https://{shop_domain}/admin/oauth/access_token"
    try:
        await validate_public_url_async(
            token_url,
            allowed_schemes=("https",),
            allowed_domains=("myshopify.com",),
            require_dns=True,
        )
    except EgressValidationError as exc:
        raise HTTPException(status_code=400, detail="Shopify OAuth token endpoint is not allowed") from exc
    async with httpx.AsyncClient(
        timeout=20.0,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        response = await client.post(
            token_url,
            data=form,
            headers={"Accept": "application/json"},
        )
    body_json: dict[str, Any]
    try:
        body_json = cast(dict[str, Any], response.json())
    except ValueError:
        body_json = {"message": response.text[:200]}
    if response.status_code >= 400:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "shopify_oauth_code_rejected",
                "status_code": response.status_code,
                "message": _safe_external_error(body_json),
            },
        )
    if "access_token" not in body_json:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "shopify_oauth_token_missing",
                "message": "Shopify accepted the OAuth request but did not return an access token.",
            },
        )
    return body_json


async def _validate_shopify_read_credentials(credentials: ShopifyCredentials) -> None:
    client = ShopifyAdminGraphQLClient(credentials)
    try:
        await client.fetch_products(page_size=1, max_pages=1)
    except (httpx.HTTPError, C6ZRuntimeValidationError) as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "shopify_read_validation_failed",
                "message": "Shopify rejected the read-only product sync validation.",
                "external_validation_performed": True,
                "credential_values_redacted": True,
            },
        ) from exc


async def _resolve_shopify_credentials_for_packet(
    *,
    session: Any,
    tenant_id: UUID,
    packet: Mapping[str, Any],
) -> tuple[ShopifyCredentials, str]:
    row = await _load_shopify_connector_config_row(session, tenant_id, str(packet["merchant_id"]))
    if row is not None and row.credentials_encrypted:
        enc = row.credentials_encrypted.get("_encrypted") if isinstance(row.credentials_encrypted, dict) else None
        if not isinstance(enc, str) or not enc:
            raise HTTPException(status_code=424, detail="Shopify connector credential vault is empty")
        row_tenant = getattr(row, "tenant_id", None) or tenant_id
        row_company = getattr(row, "company_id", None)
        row_connector = getattr(row, "connector_name", None) or ""
        aad = connector_config_aad(row_tenant, row_company, str(row_connector)) if row_connector else None
        try:
            credential_data = json.loads(
                await _decrypt_shopify_secret_async(
                    enc,
                    tenant_id=row_tenant,
                    aad=aad,
                )
            )
        # enterprise-gate: broad-except-ok reason=shopify-credential-decrypt-failure-fails-closed-redacted
        except Exception as exc:
            raise HTTPException(
                status_code=424,
                detail={
                    "status": "blocked_shopify_credential_decrypt_failed",
                    "credential_values_redacted": True,
                    "allowed_to_execute": False,
                },
            ) from exc
        token = str(
            credential_data.get("admin_access_token")
            or credential_data.get("access_token")
            or "",
        ).strip()
        if not token:
            raise HTTPException(status_code=424, detail="Shopify connector token is missing")
        credentials = ShopifyCredentials(
            shop_domain=_normalize_shopify_domain_for_api(
                credential_data.get("shop_domain")
                or (row.config or {}).get("shop_domain")
                or ((packet.get("connector_metadata_redacted") or {}).get("shop_domain"))
                or "",
            ),
            admin_access_token=token,
            api_version=_validate_shopify_api_version(
                str(credential_data.get("api_version") or (row.config or {}).get("api_version") or "2026-04")
            ),
        )
        _require_packet_shop_domain(packet, credentials.shop_domain, required=False)
        return credentials, "tenant_connector_config"

    # A tenant without its own stored connector never reads the deployment's Shopify store,
    # except the platform operator's tenant, explicitly named, for exactly that shop.
    operator_tenant = (settings.shopify_env_operator_tenant_id or "").strip()
    if operator_tenant and operator_tenant == str(tenant_id) and resolve_env(SHOPIFY_ENV_VARS).ready:
        try:
            credentials = resolve_shopify_credentials()
        except C6ZRuntimeValidationError as exc:
            raise HTTPException(status_code=424, detail="The operator Shopify settings are unusable") from exc
        _require_packet_shop_domain(packet, credentials.shop_domain, required=True)
        return credentials, "environment_operator"
    raise HTTPException(
        status_code=424,
        detail={
            "status": "blocked_missing_shopify_credentials",
            "message": "Connect this merchant's Shopify store (shop domain and Admin API token) first.",
            "expected_connector_config": _shopify_connector_config_name(str(packet["merchant_id"])),
            "external_validation_performed": False,
        },
    )


def _require_packet_shop_domain(packet: Mapping[str, Any], shop_domain: str, *, required: bool) -> None:
    """Refuse credentials for a different store than the one the onboarding packet names."""
    named = str((packet.get("connector_metadata_redacted") or {}).get("shop_domain") or "").strip().lower()
    if not named and not required:
        return
    if named != shop_domain:
        raise HTTPException(
            status_code=409,
            detail={
                "status": "blocked_shop_domain_mismatch",
                "message": "The Shopify credentials are for a different store than this merchant's onboarding packet.",
                "external_validation_performed": False,
            },
        )


async def _load_shopify_connector_config_row(
    session: Any,
    tenant_id: UUID,
    merchant_id: str,
) -> ConnectorConfig | None:
    names = (_shopify_connector_config_name(merchant_id), "shopify")
    result = await session.execute(
        select(ConnectorConfig).where(
            ConnectorConfig.tenant_id == tenant_id,
            ConnectorConfig.company_id.is_(None),
            ConnectorConfig.connector_name.in_(names),
        )
    )
    rows = list(result.scalars().all())
    if not rows:
        return None
    merchant_specific = _shopify_connector_config_name(merchant_id)
    for row in rows:
        if row.connector_name == merchant_specific:
            return row
    for row in rows:
        config = row.config or {}
        if not config.get("merchant_id") or config.get("merchant_id") == merchant_id:
            return row
    return None


def _shopify_connector_config_name(merchant_id: str) -> str:
    suffix = re.sub(r"[^a-zA-Z0-9_]+", "_", merchant_id.strip()).strip("_").lower()
    if not suffix:
        suffix = "merchant"
    return f"commerce_shopify_{suffix[:72]}"


def _normalize_shopify_domain_for_api(value: Any) -> str:
    text = str(value or "").strip().lower()
    text = text.removeprefix("https://").removeprefix("http://").strip("/")
    if not text or "/" in text or "." not in text or ":" in text:
        raise HTTPException(status_code=400, detail="Shopify shop_domain must be a host name")
    labels = text.split(".")
    if (
        len(labels) != 3
        or labels[1:] != ["myshopify", "com"]
        or not all(labels)
        or labels[0].startswith("-")
        or labels[0].endswith("-")
    ):
        raise HTTPException(
            status_code=400,
            detail="Shopify shop_domain must be a public *.myshopify.com host",
        )
    try:
        validate_public_url(
            f"https://{text}",
            allowed_schemes=("https",),
            require_dns=False,
            allowed_domains=("myshopify.com",),
        )
    except EgressValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail="Shopify shop_domain must be a public *.myshopify.com host",
        ) from exc
    return text


def _validate_shopify_api_version(value: str) -> str:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}", text):
        raise HTTPException(status_code=400, detail="Shopify api_version must look like YYYY-MM")
    return text


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _request_binding(body: BaseModel, fields: Sequence[str]) -> dict[str, Any]:
    """What an arbiter decision binds when no handoff could be prepared: the request's own scope."""
    data = body.model_dump()
    return {
        name: data.get(name)
        for name in ("merchant_id", "seller_agent_id", "buyer_agent_id", "idempotency_key", *fields)
    }


async def _merchant_config_for_arbiter(
    tenant_id: str,
    merchant_id: str,
    seller_agent_id: str | None,
) -> dict[str, Any] | None:
    row = await _load_merchant_config_row(
        tenant_id=tenant_id,
        merchant_id=merchant_id,
        seller_agent_id=seller_agent_id,
    )
    return None if row is None else _row_to_merchant_config(row)


def _arbiter_context(
    *,
    tenant_id: str,
    merchant_id: str,
    seller_agent_id: str,
    buyer_agent_id: str | None,
    now: datetime,
    payload: Mapping[str, Any],
    price: Any,
    currency: Any,
    quantity: int,
    authority: BuyerAuthorityEvidence | None,
    cache_records: Sequence[Any],
    merchant_config: Mapping[str, Any] | None,
) -> ArbiterContext:
    """The arbiter's inputs for one request. Missing evidence stays missing: the arbiter refuses on it."""
    return ArbiterContext(
        tenant_id=tenant_id,
        merchant_id=merchant_id,
        seller_agent_id=seller_agent_id,
        buyer_agent_id=buyer_agent_id,
        now=now,
        payload=payload,
        amount_minor_units=amount_minor_units(price, currency, quantity),
        currency=str(currency).upper() if currency else None,
        quantity=quantity,
        mandate=None
        if authority is None
        else MandateEvidence(
            ref=authority.mandate_ref, hash=authority.mandate_hash, expires_at=authority.mandate_expires_at
        ),
        consent=None
        if authority is None
        else ConsentEvidence(ref=authority.consent_ref, status=authority.consent_status),
        passport=None
        if authority is None
        else PassportEvidence(
            ref=authority.passport_ref,
            max_amount_minor_units=authority.passport_max_amount_minor_units,
            currency=authority.passport_currency,
            expires_at=authority.passport_expires_at,
        ),
        artifacts=artifact_evidence_from_records(cache_records),
        merchant_limits=merchant_limits_from_config(merchant_config),
        # No server-side verification of buyer authority exists before Phase 4 mandates:
        # the request's references are caller-asserted (rule buyer_authority_verified).
        authority_verification_ref=None,
        require_verified_authority=arbiter_require_verified_authority_enabled(),
    )


async def _escalate(
    tenant_id: str,
    decision: Decision,
    merchant_config: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """The merchant's escalate_to_human option, after the refusal is sealed; never changes the outcome."""
    limits = merchant_limits_from_config(merchant_config)
    if limits is None:
        return None
    return await escalate_refusal(
        tenant_id=tenant_id,
        decision=decision,
        escalate_to_human=limits.escalate_to_human,
        review_agent_id=limits.review_agent_id,
    )


async def _record_authority_request(
    session: Any,
    tenant_id: str,
    packet_row: C6ZSellerOnboardingPacketRow,
    payload: Mapping[str, Any],
    *,
    outcome: str,
) -> None:
    await record_commerce_event(
        session,
        tenant_id=tenant_id,
        event="commerce.runtime.grantex.authority_request",
        outcome=outcome,
        merchant_id=packet_row.merchant_id,
        seller_agent_id=packet_row.seller_agent_id,
        buyer_agent_id=None,
        payload=payload,
        resource_id=packet_row.packet_id,
    )


async def _record_refresh_outcome(tenant_id: str, body: RefreshArtifactsRequest, status: str) -> None:
    await record_commerce_event_in_own_transaction(
        tenant_id=tenant_id,
        event="commerce.runtime.artifacts.refresh",
        outcome="blocked",
        merchant_id=body.merchant_id,
        seller_agent_id=body.seller_agent_id,
        buyer_agent_id=body.buyer_agent_id,
        payload={"status": status, "merchant_id": body.merchant_id, "seller_agent_id": body.seller_agent_id},
    )


async def _record_capability(
    session: Any,
    tenant_id: str,
    body: MandateCapabilityRequest,
    evidence: Any,
) -> None:
    arguments: dict[str, Any] = {
        "tenant_id": tenant_id,
        "event": "commerce.runtime.providers.plural_pine.verify",
        "outcome": "success" if evidence.external_validation_performed else "blocked",
        "merchant_id": body.merchant_id,
        "seller_agent_id": body.seller_agent_id,
        "buyer_agent_id": body.buyer_agent_id,
        "payload": evidence.__dict__,
        "resource_id": evidence.evidence_id,
    }
    if session is None:
        await record_commerce_event_in_own_transaction(**arguments)
    else:
        await record_commerce_event(session, **arguments)


async def _record_pos_confirmation(
    session: Any,
    tenant_id: str,
    packet_row: C6ZOfflinePosHandoffPacketRow,
    confirmation: Mapping[str, Any],
    event: str,
) -> None:
    await record_commerce_event(
        session,
        tenant_id=tenant_id,
        event=event,
        outcome="success",
        merchant_id=packet_row.merchant_id,
        seller_agent_id=packet_row.seller_agent_id,
        buyer_agent_id=packet_row.buyer_agent_id,
        payload=confirmation,
        resource_id=str(confirmation.get("confirmation_id") or packet_row.packet_id),
    )


async def _blocked_bridge_recorded(
    tenant_id: str,
    channel: str,
    missing_env_vars: tuple[str, ...],
    event: str,
) -> dict[str, Any]:
    blocked = _blocked_bridge(channel, missing_env_vars)
    await record_commerce_event_in_own_transaction(
        tenant_id=tenant_id,
        event=event,
        outcome="blocked",
        merchant_id=None,
        seller_agent_id=None,
        buyer_agent_id=None,
        payload=blocked,
    )
    return blocked


def _webhook_ledger_payload(
    topic: str,
    shop_domain: str,
    webhook_id: str | None,
    raw_body: bytes,
    stale_packets_marked: int,
) -> dict[str, Any]:
    return {
        "topic": topic,
        "shop_domain": shop_domain,
        "idempotency_key": shopify_webhook_idempotency_key(
            topic=topic, shop_domain=shop_domain, webhook_id=webhook_id, raw_body=raw_body
        ),
        "stale_packets_marked": stale_packets_marked,
    }


def _offline_pos_handoff_blocker() -> dict[str, str]:
    return {
        "code": "offline_pos_handoff_packet_blocked",
        "action": OFFLINE_POS_HANDOFF_BLOCKED_ACTION,
    }


def _scope_list(value: Any) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in str(value).split(",") if part.strip()]


def _safe_external_error(value: Any) -> str:
    text = json.dumps(value, sort_keys=True) if not isinstance(value, str) else value
    lowered = text.lower()
    sensitive_markers = (
        "access_token",
        "authorization",
        "bearer ",
        "client_secret",
        "password",
        "secret",
        "shpat_",
    )
    if any(marker in lowered for marker in sensitive_markers):
        return "<redacted external error body contained sensitive marker>"
    return text[:500]


def _apply_packet(row: C6ZSellerOnboardingPacketRow, packet: Mapping[str, Any]) -> None:
    row.tenant_id = str(packet["tenant_id"])
    row.merchant_id = str(packet["merchant_id"])
    row.seller_agent_id = str(packet["seller_agent_id"])
    row.merchant_display_name = str(packet["merchant_display_name"])
    row.public_brand_profile = dict(packet["public_brand_profile"])
    row.commerce_categories = list(packet["commerce_categories"])
    row.connector_choice = str(packet.get("connector_choice") or "shopify")
    row.connector_mode = "read_only"
    row.requested_grantex_authority_scope = dict(packet["requested_grantex_authority_scope"])
    row.artifact_cache_scope = dict(packet["artifact_cache_scope"])
    row.source_freshness_policy = dict(packet["source_freshness_policy"])
    row.connector_metadata_redacted = dict(packet["connector_metadata_redacted"])
    row.status = str(packet["status"])
    row.no_payment_execution = True
    row.no_public_discovery_enablement = True
    row.allowed_to_execute = False
    row.non_authoritative_for_transaction = True


def _apply_evidence(row: C6ZConnectorEvidenceRow, evidence: Mapping[str, Any], *, hmac_verified: bool) -> None:
    row.packet_id = str(evidence["packet_id"])
    row.tenant_id = str(evidence["tenant_id"])
    row.merchant_id = str(evidence["merchant_id"])
    row.seller_agent_id = str(evidence["seller_agent_id"])
    row.source_system = str(evidence.get("source_system") or "shopify")
    row.source_mode = "read_only"
    row.source_evidence_ref = str(evidence["source_evidence_ref"])
    row.source_observed_at = _parse_dt(str(evidence["source_observed_at"]))
    row.synced_at = _parse_dt(str(evidence["synced_at"]))
    row.currency = None if evidence.get("currency") is None else str(evidence["currency"])
    row.products = [dict(product) for product in evidence["products"]]
    row.product_count = int(evidence["product_count"])
    row.variant_count = int(evidence["variant_count"])
    row.idempotency_key = None if evidence.get("idempotency_key") is None else str(evidence["idempotency_key"])
    row.hmac_verified = hmac_verified
    row.raw_payload_stored = False
    row.no_payment_execution = True
    row.no_public_discovery_enablement = True
    row.allowed_to_execute = False
    row.non_authoritative_for_transaction = True


async def _mandate_capability_evidence(session: Any, tenant_id: str, packet: Mapping[str, Any]) -> dict | None:
    """The latest Plural capability result as Grantex mandate-capability evidence (G43), or None.

    Behind ``AGENTICORG_GRANTEX_MANDATE_CAPABILITY_EVIDENCE_ENABLED`` (default off). Built from
    the stored verifier result and the merchant's ``mandate_capability``; never from the request.
    """
    from core.commerce import mandate_capability_evidence

    if not settings.grantex_mandate_capability_evidence_enabled:
        return None
    merchant_id = str(packet["merchant_id"])
    seller_agent_id = str(packet.get("seller_agent_id") or _default_seller_agent_id(merchant_id))
    result = (
        await session.execute(
            select(C6ZProviderCapabilityEvidenceRow)
            .where(
                C6ZProviderCapabilityEvidenceRow.tenant_id == tenant_id,
                C6ZProviderCapabilityEvidenceRow.merchant_id == merchant_id,
                C6ZProviderCapabilityEvidenceRow.provider == "plural_pine",
            )
            .order_by(C6ZProviderCapabilityEvidenceRow.checked_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if result is None:
        return None
    config_id = merchant_config_id(tenant_id, merchant_id, seller_agent_id)
    config = await session.get(C6ZMerchantCommerceConfigRow, config_id)
    policy = (config.provider_policy or {}) if config is not None else {}
    ucp = policy.get("ucp") if isinstance(policy, Mapping) else None
    capability = ucp.get("mandate_capability") if isinstance(ucp, Mapping) else None
    return mandate_capability_evidence.build(
        result,
        tenant_id=tenant_id,
        merchant_id=merchant_id,
        mandate_capability=capability,
        now=datetime.now(UTC),
    )


def _apply_capability(
    row: C6ZProviderCapabilityEvidenceRow,
    evidence: Any,
    tenant_id: str,
    merchant_id: str,
    seller_agent_id: str | None,
    buyer_agent_id: str | None,
) -> None:
    row.tenant_id = tenant_id
    row.merchant_id = merchant_id
    row.seller_agent_id = seller_agent_id
    row.buyer_agent_id = buyer_agent_id
    row.provider = evidence.provider
    row.capability_type = evidence.capability_type
    row.result_status = evidence.result_status
    row.checked_at = _parse_dt(evidence.checked_at)
    row.expires_at = _parse_dt(evidence.expires_at)
    row.redacted_evidence_ref = evidence.redacted_evidence_ref
    row.provider_environment = evidence.provider_environment
    row.external_validation_performed = evidence.external_validation_performed
    row.missing_env_vars = list(evidence.missing_env_vars)
    row.raw_payload_stored = False
    row.no_payment_execution = True
    row.no_live_provider_enablement = True
    row.allowed_to_execute = False
    row.non_authoritative_for_transaction = True


def _apply_pos_handoff(
    row: C6ZOfflinePosHandoffPacketRow,
    packet: Mapping[str, Any],
    buyer_agent_id: str | None,
) -> None:
    row.tenant_id = str(packet["tenant_id"])
    row.merchant_id = str(packet["merchant_id"])
    row.seller_agent_id = str(packet["seller_agent_id"])
    row.buyer_agent_id = buyer_agent_id
    row.buyer_session_ref = str(packet["buyer_session_ref"])
    row.store_id = str(packet["store_id"])
    row.pos_location = dict(packet.get("pos_location") or {})
    row.packet = dict(packet)
    row.status = str(packet["status"])
    row.expires_at = _parse_dt(str((packet.get("freshness_timestamps") or {})["expires_at"]))
    row.idempotency_key = str(packet["idempotency_key"])
    row.raw_payload_stored = False
    row.raw_payment_payload_stored = False
    row.no_payment_execution = True
    row.no_order_creation = True
    row.allowed_to_execute = False
    row.non_authoritative_for_transaction = True


def _apply_pos_confirmation(
    row: C6ZOfflinePosConfirmationRow,
    confirmation: Mapping[str, Any],
    reconciliation: Mapping[str, Any],
) -> None:
    row.packet_id = str(confirmation["packet_id"])
    row.tenant_id = str(confirmation["tenant_id"])
    row.merchant_id = str(confirmation["merchant_id"])
    row.seller_agent_id = str(confirmation["seller_agent_id"])
    row.store_id = str(confirmation["store_id"])
    row.confirmation_status = str(confirmation["confirmation_status"])
    row.callback_verified = bool(confirmation["callback_verified"])
    row.simulator_mode = bool(confirmation["simulator_mode"])
    row.confirmation = dict(confirmation)
    row.reconciliation = dict(reconciliation)
    row.provider_pos_evidence_ref = (
        None
        if confirmation.get("provider_pos_evidence_ref") is None
        else str(confirmation["provider_pos_evidence_ref"])
    )
    row.receipt_evidence_ref = (
        None if confirmation.get("receipt_evidence_ref") is None else str(confirmation["receipt_evidence_ref"])
    )
    row.inventory_refresh_required = bool(confirmation["inventory_refresh_required"])
    row.artifact_refresh_required = bool(confirmation["artifact_refresh_required"])
    row.confirmed_at = _parse_dt(str(confirmation["confirmed_at"]))
    row.raw_payload_stored = False
    row.raw_payment_payload_stored = False
    row.no_payment_execution = True
    row.allowed_to_execute = False
    row.non_authoritative_for_transaction = True


def _row_to_packet(row: C6ZSellerOnboardingPacketRow) -> dict[str, Any]:
    connector_metadata = row.connector_metadata_redacted or {}
    return {
        "packet_id": row.packet_id,
        "tenant_id": row.tenant_id,
        "merchant_id": row.merchant_id,
        "seller_agent_id": row.seller_agent_id,
        "merchant_display_name": row.merchant_display_name,
        "public_brand_profile": row.public_brand_profile or {},
        "commerce_categories": row.commerce_categories or [],
        "connector_choice": row.connector_choice,
        "connector_mode": row.connector_mode,
        "requested_grantex_authority_scope": row.requested_grantex_authority_scope or {},
        "artifact_cache_scope": row.artifact_cache_scope or {},
        "source_freshness_policy": row.source_freshness_policy or {},
        "connector_metadata_redacted": connector_metadata,
        "shopify_shop_domain": connector_metadata.get("shop_domain"),
        "permitted_sync_actions": connector_metadata.get("permitted_sync_actions") or [],
        "channel_capability_preferences": connector_metadata.get("channel_capability_preferences") or {},
        "payment_mandate_rail_preference": (
            connector_metadata.get("payment_mandate_rail_preference") or "plural_pine_p3p"
        ),
        "status": row.status,
        "no_payment_execution": row.no_payment_execution,
        "no_public_discovery_enablement": row.no_public_discovery_enablement,
        "allowed_to_execute": row.allowed_to_execute,
        "non_authoritative_for_transaction": row.non_authoritative_for_transaction,
    }


def _row_to_evidence(row: C6ZConnectorEvidenceRow) -> dict[str, Any]:
    evidence = {
        "evidence_id": row.evidence_id,
        "packet_id": row.packet_id,
        "tenant_id": row.tenant_id,
        "merchant_id": row.merchant_id,
        "seller_agent_id": row.seller_agent_id,
        "source_system": row.source_system,
        "source_mode": row.source_mode,
        "source_evidence_ref": row.source_evidence_ref,
        "source_observed_at": row.source_observed_at.isoformat().replace("+00:00", "Z"),
        "synced_at": row.synced_at.isoformat().replace("+00:00", "Z"),
        "currency": row.currency,
        "products": row.products or [],
        "product_count": row.product_count,
        "variant_count": row.variant_count,
        "idempotency_key": row.idempotency_key,
        "raw_payload_stored": row.raw_payload_stored,
        "no_payment_execution": row.no_payment_execution,
        "no_public_discovery_enablement": row.no_public_discovery_enablement,
        "allowed_to_execute": row.allowed_to_execute,
        "non_authoritative_for_transaction": row.non_authoritative_for_transaction,
    }
    if row.source_system == DEMO_SOURCE_SYSTEM:
        # The synthetic demo source carries no external data: say so wherever the evidence goes.
        evidence["synthetic_data"] = True
    if row.source_system == CATALOG_UPLOAD_SOURCE_SYSTEM:
        # The merchant uploaded the catalog itself: no store system stands behind it.
        evidence["merchant_system_source_of_record"] = True
        evidence["uploaded_at"] = uploaded_at_of(row.products or [])
    return evidence


def _row_to_capability_summary(row: C6ZProviderCapabilityEvidenceRow) -> dict[str, Any]:
    return {
        "evidence_id": row.evidence_id,
        "tenant_id": row.tenant_id,
        "merchant_id": row.merchant_id,
        "seller_agent_id": row.seller_agent_id,
        "buyer_agent_id": row.buyer_agent_id,
        "provider": row.provider,
        "capability_type": row.capability_type,
        "result_status": row.result_status,
        "checked_at": row.checked_at.isoformat().replace("+00:00", "Z"),
        "expires_at": row.expires_at.isoformat().replace("+00:00", "Z"),
        "redacted_evidence_ref": row.redacted_evidence_ref,
        "provider_environment": row.provider_environment,
        "external_validation_performed": row.external_validation_performed,
        "missing_env_vars": row.missing_env_vars or [],
        "raw_payload_stored": row.raw_payload_stored,
        "no_payment_execution": row.no_payment_execution,
        "no_live_provider_enablement": row.no_live_provider_enablement,
        "allowed_to_execute": row.allowed_to_execute,
        "non_authoritative_for_transaction": row.non_authoritative_for_transaction,
    }


def _tenant_uuid(tenant_id: str) -> UUID:
    try:
        return UUID(tenant_id)
    except ValueError as exc:
        raise HTTPException(400, "Tenant context must be a UUID") from exc


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")


def _parse_dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
