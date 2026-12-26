"""FastAPI application - AgenticOrg."""

from __future__ import annotations

import asyncio as _asyncio
import logging as _logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI

from api.error_handlers import register_error_handlers
from api.middleware import DeprecationHeaderMiddleware
from api.middleware.marketing_cors import MarketingCORSMiddleware
from api.middleware.merchant_host import MerchantHostMiddleware
from api.middleware.request_id import RequestIDMiddleware
from api.middleware.security_headers import SecurityHeadersMiddleware
from api.middleware.spend_gate import SpendRequestGate
from api.route_enforcement import enforce_route_metadata
from api.v1 import (
    a2a,
    a2a_interop,
    aa_callback,
    abm,
    agent_debug,
    agent_registry,
    agent_teams,
    agents,
    api_keys,
    approval_policies,
    approvals,
    audit,
    billing,
    branding,
    bridge,
    ca_billing,
    ca_operations,
    capability_readiness,
    case_push,
    cdc_webhooks,
    channels,
    chat,
    client_portal,
    commerce_acp,
    commerce_ledger,
    commerce_merchant_setup,
    commerce_payments,
    commerce_public,
    commerce_runtime,
    commerce_ucp,
    commerce_ucp_publishing,
    companies,
    compliance,
    composio,
    config,
    connectors,
    content,
    content_safety,
    content_structuring,
    content_translation,
    conversation,
    conversation_supervisor,
    costs,
    cron,
    customer_agent,
    delegations,
    departments,
    eval_datasets,
    evals,
    feature_flags,
    finops,
    governance,
    governance_inventory,
    governance_model_cards,
    governance_policies,
    governance_risk_tiers,
    governed_cases,
    guardrails,
    health,
    idp,
    idp_analysis,
    idp_review,
    idp_statements,
    insights,
    insights_alerts,
    insights_benchmarks,
    insights_bi,
    insights_budgets,
    insights_entities,
    insights_explore,
    insights_exports,
    insights_platform,
    insights_saved_views,
    insights_value,
    integrations_status,
    invoices,
    knowledge,
    kpis,
    lineage,
    mcp,
    mcp_stream,
    media,
    memory,
    merchant_custom_domains,
    model_gateway,
    oauth_connector,
    observability,
    onboarding_desk,
    operator_overrides,
    packs,
    personalisation,
    product_facts,
    professional_tax,
    prompt_templates,
    push,
    remote_mcp,
    report_schedules,
    residency,
    rpa,
    rpa_schedules,
    runs,
    sales,
    schemas,
    sop,
    speech,
    speech_assist,
    spend,
    sso,
    tenant_ai_credentials,
    tenant_ai_settings,
    tool_registry,
    tool_registry_custom,
    trace_vault,
    txn,
    ucp_discovery,
    voice,
    voice_duplex,
    voice_runtime,
    voice_stream,
    webhooks,
    workbench,
    workbench_console,
    workbench_queue,
    workbench_search,
    workflow_variants,
    workflows,
)
from api.v1 import (
    auth as v1_auth,
)
from api.v1 import auth_mfa as v1_auth_mfa
from api.v1 import demo as v1_demo
from api.v1 import network as v1_network
from api.v1 import org as v1_org
from api.v1 import shop_site as v1_shop_site
from api.v1 import (
    status as status_mod,
)
from api.websocket.feed import router as ws_feed_router
from auth.csrf_middleware import CSRFMiddleware
from auth.grantex_middleware import GrantexAuthMiddleware
from bridge.server_handler import router as ws_bridge_router
from core.config import is_strict_runtime_env, settings
from core.logging_config import configure_logging

# Single-line JSON logs + request correlation (bug sheet 2026-09-14 #8).
# Must run before the app (and any logger) is created in this process.
configure_logging()

# Logged once at every API start. A fixed string: no tenant, user or environment data.
LICENCE_NOTICE = (
    "AgenticOrg platform is licensed under the Orchestrum Personal Use License 1.0. "
    "Use by or for an organisation needs a signed agreement with Orchestrum Technologies LLP; "
    "see LICENSE and COMMERCIAL-LICENSE.md in the source repository, or "
    "https://agenticorg.ai/docs/licensing."
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    from connectors.plugins import load_configured_plugins
    from core.crypto.credential_vault import assert_vault_key_configured
    from core.database import init_db
    from core.langgraph.checkpointer import close_checkpointer, open_checkpointer

    _logging.getLogger(__name__).warning(LICENCE_NOTICE)

    # No credential-vault key outside local and test runtimes stops startup
    # here instead of sealing credentials under a key published in this repo.
    assert_vault_key_configured()
    # Tracing is off unless configured; on, a strict runtime with no OTLP
    # endpoint stops here (observability/tracing.py).
    from observability.tracing import init_tracing_from_settings, shutdown_tracing

    init_tracing_from_settings()
    await init_db()
    # A configured Postgres checkpoint store that cannot be reached, or whose
    # schema is not migrated, stops startup here instead of degrading to
    # process memory (core/langgraph/checkpointer.py).
    await open_checkpointer()

    # Native connectors and agents register at import; plugins load after them
    # so a plugin can never replace a native implementation.
    load_configured_plugins()
    from core.rpa.tools import register_rpa_connector

    register_rpa_connector()

    # Per-run grant cache (PRD F-1): one Redis client for this loop and the
    # revocation listener. Never blocks startup; Celery workers create their
    # client lazily on first use instead.
    from auth.token_pool import token_pool

    await token_pool.init()

    # Pre-warm Grantex JWKS cache so first real enforce() call is <1ms
    try:
        from core.langgraph.grantex_auth import get_grantex_client

        grantex = get_grantex_client()
        # Dummy enforce() - will fail on token validation but triggers JWKS fetch (~300ms)
        await _asyncio.to_thread(
            grantex.enforce,
            grant_token="warmup",
            connector="salesforce",
            tool="get_contact",
        )
    # enterprise-gate: broad-except-ok reason=grantex-warmup-expected-to-fail-validation
    except Exception:  # noqa: S110
        pass  # Expected to fail - we only care about the JWKS fetch side effect

    # The Prometheus registry is served on its own port for the in-instance collector
    # (observability/metrics_export.py). It is never routed from outside the instance, and a
    # failure to start it is logged, not raised: metrics must not keep the API from serving.
    from observability.metrics_export import start_metrics_server, stop_metrics_server

    start_metrics_server()

    # Spend metering (off by default): while on, load the metering code now so the first
    # metered call does not pay for the imports. Nothing at all while off; it never raises.
    from core import spend

    spend.prewarm()

    yield
    # Spend metering (off by default): stop this process's usage writer and hand
    # what it still holds to a worker, before the metrics server stops so the
    # shutdown counts are still scraped. A failure never skips the cleanup below.
    try:
        from core import spend

        await spend.drain(timeout=5.0)
    # enterprise-gate: broad-except-ok reason=spend-drain-failure-is-logged-shutdown-continues
    except Exception as exc:
        _logging.getLogger(__name__).warning("spend_drain_failed: %s", type(exc).__name__)
    stop_metrics_server()
    shutdown_tracing()
    from api.v1.health import close_health_resources
    from core.database import close_db

    await token_pool.close()
    await close_health_resources()
    await close_checkpointer()
    await close_db()


_is_strict_runtime = is_strict_runtime_env(settings.env)

app = FastAPI(
    # route_meta(scope=, rate_limit=, audit_event=) is enforced at request
    # time for every route (api/route_enforcement.py) — the annotations are no
    # longer documentation-only. scope="function": the commerce ledger check
    # runs after the handler and before the response is sent.
    dependencies=[Depends(enforce_route_metadata, scope="function")],
    title="AgenticOrg",
    description=("AI Virtual Employee Platform. Real-time counts: GET /api/v1/product-facts."),
    version=product_facts._version_from_pyproject(),
    lifespan=lifespan,
    docs_url=None if _is_strict_runtime else "/docs",
    redoc_url=None if _is_strict_runtime else "/redoc",
    openapi_url=None if _is_strict_runtime else "/openapi.json",
)

# CORS: open in dev, explicit allowlist in production.
# If the env var is unset in production, fall back to the app's own domains
# and log a warning rather than crashing the process - a hard crash here
# would prevent rolling deploys from completing (discovered in prod deploy
# of GAP-15 fix).
if _is_strict_runtime and not settings.cors_allowed_origins:
    _logging.getLogger("agenticorg.cors").warning(
        "CORS_ALLOWED_ORIGINS not set in %s - falling back to default allowlist. "
        "Set the env var to silence this warning.",
        settings.env,
    )
_cors_origins = (
    ["*"]
    if settings.env == "development"
    else (
        [o.strip() for o in settings.cors_allowed_origins.split(",") if o.strip()]
        if settings.cors_allowed_origins
        else ["https://agenticorg.ai", "https://app.agenticorg.ai", "https://www.agenticorg.ai"]
    )
)
# Starlette runs ``add_middleware``-registered middleware in reverse insertion
# order — the LAST add_middleware call is outermost (runs first on request).
# Request flow:
#   RequestID -> SecurityHeaders -> MerchantHost -> MarketingCORS -> Deprecation
#   -> AcpErrorShape -> GrantexAuth -> CSRF -> SpendRequestGate -> route
# Placing MarketingCORS outside GrantexAuth and CSRF guarantees that 401/403/429
# auth/CSRF refusals still carry CORS headers for cross-origin browser clients,
# while SpendRequestGate remains innermost (inside auth, CSRF, and CORS).
app.add_middleware(SpendRequestGate)
app.add_middleware(CSRFMiddleware)
app.add_middleware(GrantexAuthMiddleware)
# ACP routes answer every pre-route refusal (auth, scope, rate limit, flag) as an ACP Error.
app.add_middleware(commerce_acp.AcpErrorShapeMiddleware)
app.add_middleware(DeprecationHeaderMiddleware)
app.add_middleware(
    MarketingCORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Let browser clients read the correlation id for support tickets.
    expose_headers=["X-Request-ID"],
)
# Merchant custom domains behind Firebase Hosting (api/middleware/merchant_host.py): on the
# agent paths, a verified X-Forwarded-Host becomes Host, and a response without Cache-Control
# gets no-store (so Firebase never caches it). Outside the auth middleware so it also covers auth
# refusals; a no-op unless AGENTICORG_CUSTOM_DOMAIN_FIREBASE_ENABLED is on.
app.add_middleware(MerchantHostMiddleware)
app.add_middleware(SecurityHeadersMiddleware, enable_hsts=_is_strict_runtime)
# Outermost (last add_middleware): binds request_id into structlog
# contextvars before auth/CSRF run so every log line of the request —
# including 401/403 rejections — carries the same correlation id.
app.add_middleware(RequestIDMiddleware)

register_error_handlers(app)

app.include_router(health.router, prefix="/api/v1", tags=["Health"])
app.include_router(product_facts.router, prefix="/api/v1", tags=["Product Facts"])
app.include_router(integrations_status.router, prefix="/api/v1", tags=["Integrations"])
app.include_router(v1_auth.router, prefix="/api/v1", tags=["Auth"])
app.include_router(v1_auth_mfa.router, prefix="/api/v1", tags=["Auth"])
app.include_router(agents.router, prefix="/api/v1", tags=["Agents"])
app.include_router(runs.router, prefix="/api/v1", tags=["Runs"])
app.include_router(prompt_templates.router, prefix="/api/v1", tags=["Prompt Templates"])
app.include_router(sales.router, prefix="/api/v1", tags=["Sales"])
app.include_router(agent_teams.router, prefix="/api/v1", tags=["Agent Teams"])
app.include_router(workflows.router, prefix="/api/v1", tags=["Workflows"])
app.include_router(workflow_variants.router, prefix="/api/v1", tags=["Workflows"])
app.include_router(sop.router, prefix="/api/v1", tags=["SOP"])
app.include_router(a2a.router, prefix="/api/v1", tags=["A2A"])
app.include_router(a2a_interop.discovery_router)
app.include_router(a2a_interop.router, prefix="/api/v1", tags=["A2A"])
app.include_router(mcp.router, prefix="/api/v1", tags=["MCP"])
app.include_router(approvals.router, prefix="/api/v1", tags=["Approvals"])
app.include_router(approval_policies.router, prefix="/api/v1", tags=["Approvals"])
app.include_router(audit.router, prefix="/api/v1", tags=["Audit"])
app.include_router(schemas.router, prefix="/api/v1", tags=["Schemas"])
app.include_router(remote_mcp.router, prefix="/api/v1")
app.include_router(channels.router, prefix="/api/v1")
app.include_router(channels.webhook_router, prefix="/api/v1")
app.include_router(connectors.router, prefix="/api/v1", tags=["Connectors"])
app.include_router(commerce_public.public_router, prefix="/api/v1", tags=["Public Commerce"])
app.include_router(commerce_ledger.router, prefix="/api/v1", tags=["Commerce Ledger"])
app.include_router(commerce_runtime.merchant_config_router, prefix="/api/v1", tags=["Commerce Runtime"])
app.include_router(commerce_runtime.router, prefix="/api/v1", tags=["Commerce Runtime"])
app.include_router(commerce_ucp.runtime_router, prefix="/api/v1", tags=["Commerce Runtime"])
# Payment hand-off settings, Plural credentials, orders; the public Plural return page and webhook.
app.include_router(commerce_payments.merchant_router, prefix="/api/v1", tags=["Commerce Payments"])
app.include_router(commerce_payments.public_router, prefix="/api/v1", tags=["Commerce Payments"])
# UCP REST binding at https://<merchant serving host>/ucp (AGENTICORG_UCP_CHECKOUT_ENABLED).
app.include_router(commerce_ucp.router)
app.include_router(commerce_ucp_publishing.router, prefix="/api/v1", tags=["Commerce UCP"])
app.include_router(commerce_merchant_setup.router, prefix="/api/v1", tags=["Merchant Setup"])
# Per-merchant Shopify product webhooks (path token plus the merchant's own HMAC secret).
app.include_router(commerce_merchant_setup.webhook_router, prefix="/api/v1", tags=["Merchant Setup"])
app.include_router(merchant_custom_domains.router, prefix="/api/v1", tags=["Commerce Custom Domains"])
app.include_router(v1_network.router, prefix="/api/v1", tags=["Network"])
app.include_router(v1_network.merchant_router, prefix="/api/v1", tags=["Network"])
app.include_router(merchant_custom_domains.operator_router, prefix="/api/v1", tags=["Commerce Custom Domains"])
# Certificate probe target on any host (AGENTICORG_CUSTOM_DOMAINS_ENABLED).
app.include_router(merchant_custom_domains.host_check_router)
app.include_router(commerce_acp.runtime_router, prefix="/api/v1", tags=["Commerce Runtime"])
# ACP checkout sessions at https://<merchant serving host>/acp (AGENTICORG_ACP_CHECKOUT_ENABLED).
app.include_router(commerce_acp.router)
# UCP business surfaces live at the merchant serving host's root (/.well-known/ucp, /ucp/...).
app.include_router(ucp_discovery.well_known_router)
app.include_router(ucp_discovery.ucp_router)
# A listed network shop's storefront and product feed on its own host: the merchant-host middleware
# sends /, /products/*, /sitemap.xml, /robots.txt, /llms.txt and /feeds/* there (api/v1/shop_site.py).
app.include_router(v1_shop_site.router)
app.include_router(oauth_connector.router, prefix="/api/v1", tags=["Connectors"])
app.include_router(compliance.router, prefix="/api/v1", tags=["Compliance"])
app.include_router(config.router, prefix="/api/v1", tags=["Config"])
app.include_router(governance.router, prefix="/api/v1", tags=["Governance"])
app.include_router(v1_demo.router, prefix="/api/v1", tags=["Demo"])
app.include_router(v1_org.router, prefix="/api/v1", tags=["Organization"])
app.include_router(api_keys.router, prefix="/api/v1", tags=["API Keys"])
app.include_router(evals.router, prefix="/api/v1", tags=["Evals"])
app.include_router(eval_datasets.router, prefix="/api/v1", tags=["Evals"])
app.include_router(agent_registry.router, prefix="/api/v1", tags=["Agent Registry"])
app.include_router(agent_debug.router, prefix="/api/v1", tags=["Agents"])
app.include_router(governance_inventory.router, prefix="/api/v1", tags=["Governance"])
app.include_router(governance_model_cards.router, prefix="/api/v1", tags=["Governance"])
app.include_router(governance_risk_tiers.router, prefix="/api/v1", tags=["Governance"])
app.include_router(governance_policies.router, prefix="/api/v1", tags=["Governance"])
app.include_router(finops.router, prefix="/api/v1", tags=["FinOps"])
app.include_router(memory.router, prefix="/api/v1", tags=["Memory"])
app.include_router(media.router, prefix="/api/v1", tags=["Media"])
app.include_router(tool_registry.router, prefix="/api/v1", tags=["Tools"])
app.include_router(tool_registry_custom.router, prefix="/api/v1", tags=["Tools"])
app.include_router(mcp_stream.router, prefix="/api/v1", tags=["MCP"])
app.include_router(trace_vault.router, prefix="/api/v1", tags=["Observability"])
app.include_router(kpis.router, prefix="/api/v1", tags=["KPIs"])
app.include_router(chat.router, prefix="/api/v1", tags=["Chat"])
app.include_router(conversation.router, prefix="/api/v1")
app.include_router(conversation_supervisor.router, prefix="/api/v1")
app.include_router(customer_agent.router, prefix="/api/v1")
app.include_router(content.router, prefix="/api/v1")
app.include_router(content_structuring.router, prefix="/api/v1")
app.include_router(content_translation.router, prefix="/api/v1")
app.include_router(idp.router, prefix="/api/v1")
app.include_router(idp_review.router, prefix="/api/v1")
app.include_router(idp_analysis.router, prefix="/api/v1")
app.include_router(idp_statements.router, prefix="/api/v1")
app.include_router(workbench.router, prefix="/api/v1")
app.include_router(workbench_queue.router, prefix="/api/v1")
app.include_router(workbench_console.router, prefix="/api/v1")
app.include_router(workbench_search.router, prefix="/api/v1")
app.include_router(speech.router, prefix="/api/v1")
app.include_router(speech_assist.router, prefix="/api/v1")
app.include_router(txn.router, prefix="/api/v1")
app.include_router(lineage.router, prefix="/api/v1")
app.include_router(personalisation.router, prefix="/api/v1")
app.include_router(onboarding_desk.router, prefix="/api/v1")
app.include_router(spend.router, prefix="/api/v1")
app.include_router(insights.router, prefix="/api/v1")
app.include_router(insights_alerts.router, prefix="/api/v1")
app.include_router(insights_exports.router, prefix="/api/v1")
app.include_router(insights_bi.router, prefix="/api/v1")
app.include_router(insights_explore.router, prefix="/api/v1")
app.include_router(insights_saved_views.router, prefix="/api/v1")
app.include_router(insights_budgets.router, prefix="/api/v1")
app.include_router(insights_benchmarks.router, prefix="/api/v1")
app.include_router(insights_entities.router, prefix="/api/v1")
app.include_router(insights_platform.router, prefix="/api/v1")
app.include_router(insights_value.router, prefix="/api/v1")
app.include_router(companies.router, prefix="/api/v1", tags=["Companies"])
app.include_router(ca_operations.router, prefix="/api/v1", tags=["CA Operations"])
app.include_router(
    capability_readiness.router,
    prefix="/api/v1",
    tags=["Capability Readiness"],
)
app.include_router(professional_tax.router, prefix="/api/v1", tags=["Professional Tax"])
app.include_router(client_portal.router, prefix="/api/v1", tags=["Client Portal"])
app.include_router(ca_billing.router, prefix="/api/v1", tags=["CA Client Billing"])
app.include_router(cron.router, prefix="/api/v1", tags=["Cron"])
app.include_router(aa_callback.router, prefix="/api/v1", tags=["Account Aggregator"])
app.include_router(bridge.router, prefix="/api/v1", tags=["Bridge"])
app.include_router(push.router, prefix="/api/v1", tags=["Push Notifications"])
app.include_router(report_schedules.router, prefix="/api/v1", tags=["Report Schedules"])
app.include_router(abm.router, prefix="/api/v1", tags=["ABM"])
app.include_router(webhooks.router, prefix="/api/v1", tags=["Webhooks"])
app.include_router(billing.router, prefix="/api/v1", tags=["Billing"])
app.include_router(composio.router, prefix="/api/v1", tags=["Composio Marketplace"])
app.include_router(packs.router, prefix="/api/v1", tags=["Industry Packs"])
app.include_router(rpa.router, prefix="/api/v1", tags=["RPA"])
app.include_router(rpa_schedules.router, prefix="/api/v1", tags=["RPA"])
app.include_router(tenant_ai_credentials.router, prefix="/api/v1", tags=["Tenant AI Credentials"])
app.include_router(tenant_ai_settings.router, prefix="/api/v1", tags=["Tenant AI Settings"])
app.include_router(tenant_ai_settings.registry_router, prefix="/api/v1", tags=["Tenant AI Settings"])
app.include_router(cdc_webhooks.router, prefix="/api/v1", tags=["CDC Webhooks"])
app.include_router(governed_cases.router, prefix="/api/v1", tags=["Governed Cases"])
app.include_router(case_push.router, prefix="/api/v1", tags=["Governed Cases"])
app.include_router(content_safety.router, prefix="/api/v1", tags=["Content Safety"])
app.include_router(knowledge.router, prefix="/api/v1", tags=["Knowledge Base"])
app.include_router(departments.router, prefix="/api/v1", tags=["Organization"])
app.include_router(delegations.router, prefix="/api/v1", tags=["Organization"])
app.include_router(feature_flags.router, prefix="/api/v1", tags=["Feature Flags"])
app.include_router(operator_overrides.router, prefix="/api/v1", tags=["Operator Overrides"])
app.include_router(residency.router, prefix="/api/v1", tags=["Residency"])
app.include_router(model_gateway.router, prefix="/api/v1", tags=["Model Gateway"])
app.include_router(observability.router, prefix="/api/v1", tags=["Observability"])
app.include_router(guardrails.router, prefix="/api/v1", tags=["Guardrails"])
app.include_router(costs.router, prefix="/api/v1", tags=["Costs"])
app.include_router(invoices.router, prefix="/api/v1", tags=["Billing"])
app.include_router(branding.public_router, prefix="/api/v1", tags=["Branding"])
app.include_router(branding.admin_router, prefix="/api/v1", tags=["Branding"])
app.include_router(status_mod.public_router, prefix="/api/v1", tags=["Status"])
app.include_router(sso.public_router, prefix="/api/v1", tags=["SSO"])
app.include_router(sso.admin_router, prefix="/api/v1", tags=["SSO"])
app.include_router(voice.router, prefix="/api/v1", tags=["Voice"])
app.include_router(voice_runtime.router, prefix="/api/v1", tags=["Voice Runtime"])
app.include_router(voice_stream.router, prefix="/api/v1", tags=["Voice Streaming"])
app.include_router(voice_duplex.router, prefix="/api/v1", tags=["Voice Duplex"])
app.include_router(ws_feed_router, prefix="/api/v1", tags=["WebSocket"])
app.include_router(ws_bridge_router, prefix="/api/v1", tags=["WebSocket"])
