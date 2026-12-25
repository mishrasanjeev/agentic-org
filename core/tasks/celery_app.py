"""Celery application — AgenticOrg scheduled report engine.

Broker and result backend default to Redis.  Override with the
``AGENTICORG_REDIS_URL`` environment variable (same key the rest of
the platform uses via ``core.config.Settings``).
"""

from __future__ import annotations

import os
from typing import Any

import structlog.contextvars
from celery import Celery
from celery.schedules import crontab
from celery.signals import (
    beat_init,
    before_task_publish,
    setup_logging,
    task_postrun,
    task_prerun,
    worker_init,
    worker_process_init,
    worker_process_shutdown,
)

from core.redis_resilience import celery_redis_options
from observability import tracing
from observability.streaming import observe_queue_wait, stamp_enqueued

_redis_url: str = os.getenv("AGENTICORG_REDIS_URL", "redis://localhost:6379/1")

# ``include=`` is what actually registers the @app.task decorators with
# the worker. The historical ``app.autodiscover_tasks(["core.tasks"])``
# call below looks for a module literally named ``tasks`` inside the
# ``core.tasks`` package (i.e. ``core/tasks/tasks.py``) and silently
# does nothing when it can't find one — which is the case here, since
# our tasks live in ``core/tasks/{report,workflow,budget,rpa,...}_tasks.py``.
# Verified 2026-05-02: every beat-dispatched task hit the worker as
# ``Received unregistered task of type 'core.tasks.budget_tasks...'``
# until this list was set.
app = Celery(
    "agenticorg",
    broker=_redis_url,
    backend=_redis_url,
    include=[
        "core.cron.tasks",
        "core.tasks.audit_chain_tasks",
        "core.tasks.budget_tasks",
        "core.tasks.case_push_tasks",
        "core.tasks.channel_tasks",
        "core.tasks.commerce_ledger_tasks",
        "core.tasks.custom_domain_tasks",
        "core.tasks.demo_tasks",
        "core.tasks.gateway_tasks",
        "core.tasks.health_snapshot",
        "core.tasks.insights_tasks",
        "core.tasks.invoice_tasks",
        "core.tasks.knowledge_tasks",
        "core.tasks.lineage_tasks",
        "core.tasks.merchant_notification_tasks",
        "core.tasks.onboarding_desk_tasks",
        "core.tasks.memory_tasks",
        "core.tasks.network_tasks",
        "core.tasks.oacp_freshness_tasks",
        "core.tasks.payment_handoff_tasks",
        "core.tasks.report_tasks",
        "core.tasks.rpa_tasks",
        "core.tasks.spend_tasks",
        "core.tasks.synthetic_tasks",
        "core.tasks.timeline_tasks",
        "core.tasks.token_refresh",
        "core.tasks.ucp_order_webhook_tasks",
        "core.tasks.workflow_tasks",
    ],
)

# ── Celery configuration ────────────────────────────────────────────
app.conf.update(
    # Serialisation
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    # Timezone (IST for India-market customers)
    timezone="Asia/Kolkata",
    enable_utc=True,
    # Reliability
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_reject_on_worker_lost=True,
    task_soft_time_limit=int(os.getenv("AGENTICORG_CELERY_SOFT_TIME_LIMIT_SECONDS", "600")),
    task_time_limit=int(os.getenv("AGENTICORG_CELERY_TIME_LIMIT_SECONDS", "660")),
    # Result expiry (24 h)
    result_expires=86_400,
    # Task routing
    task_routes={
        "core.tasks.report_tasks.generate_scheduled_reports": {"queue": "reports"},
        "core.tasks.report_tasks.generate_report": {"queue": "reports"},
        "core.tasks.report_tasks.deliver_report": {"queue": "delivery"},
        "core.tasks.report_tasks.cleanup_old_reports": {"queue": "maintenance"},
        # Insights background exports build next to the report jobs (core/insights/export_jobs.py).
        "core.tasks.insights_tasks.build_export": {"queue": "reports"},
        "core.tasks.workflow_tasks.*": {"queue": "workflows"},
        "core.tasks.channel_tasks.*": {"queue": "workflows"},
        "core.tasks.network_tasks.*": {"queue": "workflows"},
        "core.tasks.payment_handoff_tasks.notify_order": {"queue": "delivery"},
        "core.tasks.merchant_notification_tasks.deliver_merchant_notifications": {"queue": "delivery"},
        "core.tasks.onboarding_desk_tasks.open_case": {"queue": "workflows"},
        "core.tasks.knowledge_tasks.*": {"queue": "maintenance"},
        # Retain the historical short task names so messages already in
        # Redis remain executable during rolling deploys.
        "resume_workflow_wait": {"queue": "workflows"},
        "resume_halted_workflow": {"queue": "workflows"},
        "timeout_workflow_event": {"queue": "workflows"},
        "timeout_workflow_hitl": {"queue": "workflows"},
        # RPA scheduler (feat/rpa-framework-rbi): runs go to a
        # dedicated queue so long scrapes don't starve the short
        # report jobs.
        "core.tasks.rpa_tasks.*": {"queue": "rpa"},
        # Isolated workload queues (Wave 3): separate interactive runs, deep
        # multi-step runs, browser RPA, CPU-heavy IDP/OCR, and webhook outbox
        # deliveries so slow pools cannot starve short HTTP/interactive work.
        "core.tasks.agent_run_tasks.execute_interactive_agent_run": {"queue": "agents-interactive"},
        "core.tasks.agent_run_tasks.execute_long_agent_run": {"queue": "agents-long"},
        "core.tasks.rpa_tasks.execute_browser_session": {"queue": "rpa-browser"},
        "core.tasks.idp_tasks.*": {"queue": "idp-ocr"},
        "core.tasks.case_push_tasks.dispatch_case_pushes": {"queue": "webhooks-outbox"},
        "core.tasks.case_push_tasks.requery_provider_event": {"queue": "webhooks-outbox"},
        "core.tasks.workflow_tasks.analyze_approval_feedback": {"queue": "workflows"},
    },
)

# Canonical soft/hard time-limit budgets per isolated Celery queue (seconds).
CELERY_QUEUE_TIME_LIMITS: dict[str, tuple[int, int]] = {
    "agents-interactive": (180, 240),
    "agents-long": (1500, 1800),
    "rpa-browser": (180, 240),
    "idp-ocr": (300, 360),
    "webhooks-outbox": (60, 90),
}

# Opt-in Redis keepalive and idle health checks for the broker and result
# backend (core/redis_resilience.py). Read from the environment at import time,
# like the broker URL above; empty, so Celery and kombu keep their defaults,
# unless AGENTICORG_REDIS_SOCKET_KEEPALIVE or
# AGENTICORG_REDIS_HEALTH_CHECK_INTERVAL_SECONDS is set.
app.conf.update(celery_redis_options(os.environ))

# ── Beat schedule — periodic tasks ──────────────────────────────────
app.conf.beat_schedule = {
    "knowledge-upload-recovery": {
        "task": "core.tasks.knowledge_tasks.sweep",
        "schedule": 60.0,
        "options": {"queue": "maintenance"},
    },
    "sweep-demo-delivery": {
        "task": "core.tasks.demo_tasks.sweep",
        "schedule": 60.0,
        "options": {"queue": "delivery", "expires": 60},
    },
    "sweep-channel-inbox": {
        "task": "core.tasks.channel_tasks.sweep",
        "schedule": 15.0,
        "options": {"queue": "workflows"},
    },
    "sweep-onboarding-desk-outreach": {
        # Consent-gated merchant onboarding outreach (core/onboarding_desk/outreach.py).
        # A no-op unless AGENTICORG_ONBOARDING_DESK_ENABLED is true and a tenant's
        # branding turns on automatic contact.
        "task": "core.tasks.onboarding_desk_tasks.sweep_outreach",
        "schedule": 60.0,
        "options": {"queue": "delivery", "expires": 60},
    },
    "sweep-case-pushes": {
        # Governed case hand-off retries and missed kicks (core/cases/push.py).
        # A no-op unless AGENTICORG_CASE_PUSH_SWEEP_ENABLED is true.
        "task": "core.tasks.case_push_tasks.sweep_case_pushes",
        "schedule": 30.0,
        "options": {"queue": "delivery"},
    },
    "poll-plural-handoffs": {
        # Plural hosted-checkout payment links whose webhook has not arrived: read the
        # order status and apply it (core/commerce/plural_hosted.py). A no-op unless
        # AGENTICORG_UCP_CHECKOUT_ENABLED or AGENTICORG_ACP_CHECKOUT_ENABLED.
        "task": "core.tasks.payment_handoff_tasks.poll_plural_handoffs",
        "schedule": 60.0,
        "options": {"queue": "delivery", "expires": 60},
    },
    "reconcile-plural-refunds": {
        # Hosted Plural refunds whose outcome is unknown (a timeout, a 5xx, a pending status):
        # read the order from Plural and record what it says (core/commerce/hosted_refunds.py).
        # A no-op unless AGENTICORG_UCP_CHECKOUT_ENABLED or AGENTICORG_ACP_CHECKOUT_ENABLED.
        "task": "core.tasks.payment_handoff_tasks.reconcile_plural_refunds",
        "schedule": 300.0,
        "options": {"queue": "maintenance", "expires": 300},
    },
    "sweep-merchant-notifications": {
        # The merchant commerce email outbox (core/commerce/merchant_notifications.py): new-order
        # and payment-attention emails a lost kick, a crash or a failed SMTP send left unsent.
        "task": "core.tasks.merchant_notification_tasks.sweep_merchant_notifications",
        "schedule": 60.0,
        "options": {"queue": "maintenance", "expires": 60},
    },
    "sweep-ucp-order-webhooks": {
        # UCP order webhook retries and missed kicks, and expired Idempotency-Key
        # records (core/commerce/ucp). A no-op unless AGENTICORG_UCP_CHECKOUT_ENABLED.
        "task": "core.tasks.ucp_order_webhook_tasks.sweep_order_webhooks",
        "schedule": 30.0,
        "options": {"queue": "delivery"},
    },
    "recover-halted-workflows": {
        # Runs held by an operator override whose retrying process went away
        # (core/tasks/workflow_tasks.py). A no-op unless
        # AGENTICORG_OPERATOR_HALT_RECOVERY_SWEEP_ENABLED is true.
        "task": "core.tasks.workflow_tasks.recover_halted_workflows",
        "schedule": 60.0,
        "options": {"queue": "workflows"},
    },
    "sweep-lineage-sync-sources": {
        # Every tenant's due sync sources (core/tasks/lineage_tasks.py). A no-op
        # unless AGENTICORG_LINEAGE_ENABLED and AGENTICORG_LINEAGE_SYNC_SWEEP_ENABLED.
        "task": "core.tasks.lineage_tasks.sweep_sync_sources",
        "schedule": 300.0,
        "options": {"queue": "maintenance"},
    },
    "spend-check-partitions": {
        # AI spend usage partitions (core/tasks/spend_tasks.py): warns when fewer
        # than six named months remain. 01:10 IST. A no-op unless
        # AGENTICORG_SPEND_INTELLIGENCE_ENABLED and AGENTICORG_SPEND_SWEEPS_ENABLED.
        "task": "core.tasks.spend_tasks.check_partitions",
        "schedule": crontab(hour=1, minute=10),
        "options": {"queue": "maintenance"},
    },
    "spend-settle-fx": {
        # Settles the last seven days' pending FX conversions of every tenant that
        # has any, after the day's reference rate is published (19:30 IST). A no-op
        # unless spend intelligence and its sweeps are on.
        "task": "core.tasks.spend_tasks.settle_fx_daily",
        "schedule": crontab(hour=19, minute=30),
        "options": {"queue": "maintenance"},
    },
    "spend-recompute-commitments": {
        # Queues a commitment drawdown recompute for each tenant with an active
        # commitment (merged into a queued one; one runs at a time). A no-op
        # unless spend intelligence and its sweeps are on.
        "task": "core.tasks.spend_tasks.recompute_commitments",
        "schedule": 900.0,
        "options": {"queue": "maintenance"},
    },
    "spend-sweep-jobs": {
        # Queues again the spend jobs a lost worker left running (no heartbeat
        # for ten minutes) and resends queued jobs nothing of their kind is
        # running for. A no-op unless spend intelligence and its sweeps are on.
        "task": "core.tasks.spend_tasks.sweep_jobs",
        "schedule": 900.0,
        "options": {"queue": "maintenance"},
    },
    "spend-sample-storage": {
        # Samples every tenant's knowledge, document and recording storage as
        # GB-day usage records for the day (23:30 IST; a run up to six hours late
        # still records its day, missed days are filled as estimates). A no-op
        # unless spend intelligence and its sweeps are on.
        "task": "core.tasks.spend_tasks.sample_storage",
        "schedule": crontab(hour=23, minute=30),
        "options": {"queue": "maintenance"},
    },
    "spend-allocate-gpu-hours": {
        # Spreads each closed in-house GPU pool hour (75 minutes after it starts)
        # across the tenants' calls it served, by tokens. Hourly at :20. A no-op
        # unless spend intelligence and its sweeps are on.
        "task": "core.tasks.spend_tasks.allocate_gpu_hours",
        "schedule": crontab(minute=20),
        "options": {"queue": "maintenance"},
    },
    "insights-rollup-today": {
        # Rebuilds each tenant's local today in insights_daily from run_facts
        # (core/tasks/insights_tasks.py). A no-op unless AGENTICORG_INSIGHTS_ENABLED.
        "task": "core.tasks.insights_tasks.rollup_today",
        "schedule": 900.0,
        "options": {"queue": "maintenance", "expires": 900},
    },
    "insights-expire-exports": {
        # Deletes Insights export files past their seven days and marks builds that never finished as failed
        # (core/insights/export_jobs.py). Runs for every tenant so files go on time even with Insights off.
        "task": "core.tasks.insights_tasks.expire_exports",
        "schedule": crontab(hour=3, minute=15),
        "options": {"queue": "maintenance", "expires": 3600},
    },
    "insights-evaluate-alerts": {
        # Opens, refreshes and resolves each tenant's Insights alerts and emails new act alerts once
        # (core/insights/alerts.py). A no-op unless AGENTICORG_INSIGHTS_ENABLED.
        "task": "core.tasks.insights_tasks.evaluate_alerts",
        "schedule": 900.0,
        "options": {"queue": "maintenance", "expires": 900},
    },
    "insights-rollup-closed-days": {
        # Rolls each tenant's local yesterday from 02:00 local when it has no rollup
        # or newer facts, and catches up unrolled days. Hourly at :05. A no-op
        # unless AGENTICORG_INSIGHTS_ENABLED.
        "task": "core.tasks.insights_tasks.rollup_closed_days",
        "schedule": crontab(minute=5),
        "options": {"queue": "maintenance"},
    },
    "insights-compute-benchmarks": {
        # Publishes the opted-in cross-tenant cohort figures (at least 20 tenants each) for the last 30
        # complete UTC days (core/insights/benchmarks.py). A no-op unless AGENTICORG_INSIGHTS_ENABLED.
        "task": "core.tasks.insights_tasks.compute_benchmarks",
        "schedule": crontab(hour=4, minute=10),
        "options": {"queue": "maintenance", "expires": 3600},
    },
    "insights-reconcile-yesterday": {
        # Reconciles each tenant's local yesterday against its run facts from 02:30
        # local, until reconciled. Hourly at :35. A no-op unless
        # AGENTICORG_INSIGHTS_ENABLED.
        "task": "core.tasks.insights_tasks.reconcile_yesterday",
        "schedule": crontab(minute=35),
        "options": {"queue": "maintenance"},
    },
    "generate-scheduled-reports": {
        "task": "core.tasks.report_tasks.generate_scheduled_reports",
        "schedule": 300.0,  # every 5 minutes
        "options": {"queue": "reports"},
    },
    "cleanup-old-reports": {
        "task": "core.tasks.report_tasks.cleanup_old_reports",
        "schedule": crontab(hour=2, minute=0),  # daily at 2:00 AM IST
        "options": {"queue": "maintenance"},
    },
    "prune-model-gateway-records": {
        # Routing records past AGENTICORG_MODEL_GATEWAY_RECORDS_RETENTION_DAYS (core/tasks/gateway_tasks.py).
        "task": "core.tasks.gateway_tasks.prune_model_gateway_records",
        "schedule": crontab(hour=3, minute=0),  # daily at 3:00 AM IST
        "options": {"queue": "maintenance"},
    },
    "prune-run-spans": {
        # Run spans past AGENTICORG_TRACING_TIMELINE_RETENTION_DAYS (core/tasks/timeline_tasks.py).
        "task": "core.tasks.timeline_tasks.prune_run_spans",
        "schedule": crontab(hour=3, minute=20),  # daily at 3:20 AM IST
        "options": {"queue": "maintenance"},
    },
    "seal-audit-chains": {
        # Links each tenant's new audit rows onto its hash chain; a no-op unless
        # AGENTICORG_AUDIT_CHAIN_ENABLED is true (core/tasks/audit_chain_tasks.py).
        "task": "core.tasks.audit_chain_tasks.seal_audit_chains",
        "schedule": 300.0,  # every 5 minutes
        "options": {"queue": "maintenance"},
    },
    "verify-audit-chains": {
        # Recomputes every tenant's chain and reports the first break of each.
        "task": "core.tasks.audit_chain_tasks.verify_audit_chains",
        "schedule": crontab(hour=4, minute=0),  # daily at 4:00 AM IST
        "options": {"queue": "maintenance"},
    },
    "apply-oacp-retention": {
        # Deletes OACP review manifests whose retention disposition is due; a no-op unless
        # AGENTICORG_OACP_RETENTION_APPLY_ENABLED is true (core/tasks/commerce_ledger_tasks.py).
        "task": "core.tasks.commerce_ledger_tasks.apply_oacp_retention",
        "schedule": crontab(hour=4, minute=30),  # daily at 4:30 AM IST
        "options": {"queue": "maintenance"},
    },
    "sweep-oacp-artifact-freshness": {
        # Refreshes only merchant scopes read in the last 15 minutes; a no-op unless
        # AGENTICORG_OACP_ON_DEMAND_REFRESH_ENABLED and AGENTICORG_OACP_REFRESH_SWEEP_ENABLED
        # are true (core/tasks/oacp_freshness_tasks.py).
        "task": "core.tasks.oacp_freshness_tasks.sweep_artifact_freshness",
        "schedule": 300.0,  # every 5 minutes
        "options": {"queue": "maintenance"},
    },
    "sync-network-shop-catalogs": {
        # Re-reads listed network shops' Shopify catalogs once they are an hour old (or a Shopify
        # product webhook marked them), so buyers' agents see current prices and stock; a no-op
        # while AGENTICORG_NETWORK_ENABLED is off or AGENTICORG_NETWORK_CATALOG_SYNC_MINUTES is 0
        # (core/tasks/network_tasks.py, core/commerce/catalog_autosync.py).
        "task": "core.tasks.network_tasks.sync_shop_catalogs",
        "schedule": 600.0,  # every 10 minutes
        # A run still queued when the next is due is dropped (a Redis lock also keeps runs apart).
        "options": {"queue": "maintenance", "expires": 540},
    },
    "advance-custom-domains": {
        # Moves merchant custom domains toward live (mapping and certificate checks,
        # operator email); a no-op unless AGENTICORG_CUSTOM_DOMAINS_ENABLED is true
        # (core/tasks/custom_domain_tasks.py).
        "task": "core.tasks.custom_domain_tasks.advance_custom_domains",
        "schedule": 300.0,  # every 5 minutes
        "options": {"queue": "maintenance", "expires": 300},
    },
    "run-synthetic-checks": {
        # Runs each tenant's due synthetic checks; a no-op unless
        # AGENTICORG_SYNTHETIC_CHECKS_ENABLED is true (core/tasks/synthetic_tasks.py).
        "task": "core.tasks.synthetic_tasks.run_synthetic_checks",
        "schedule": 300.0,  # every 5 minutes
        "options": {"queue": "maintenance"},
    },
    "prune-synthetic-results": {
        # Results past AGENTICORG_SYNTHETIC_CHECKS_RETENTION_DAYS (core/tasks/synthetic_tasks.py).
        "task": "core.tasks.synthetic_tasks.prune_synthetic_results",
        "schedule": crontab(hour=3, minute=40),  # daily at 3:40 AM IST
        "options": {"queue": "maintenance"},
    },
    "prune-expired-memories": {
        # Long-term memory entries past their retention (core/tasks/memory_tasks.py).
        # A no-op unless AGENTICORG_RUNTIME_MEMORY_ENABLED is true.
        "task": "core.tasks.memory_tasks.prune_expired_memories",
        "schedule": crontab(hour=3, minute=50),  # daily at 3:50 AM IST
        "options": {"queue": "maintenance"},
    },
    "run-budget-evaluator": {
        "task": "core.tasks.budget_tasks.run_budget_evaluator",
        "schedule": 300.0,  # every 5 minutes
        "options": {"queue": "maintenance"},
    },
    "expire-plural-subscriptions": {
        # Plural hosted checkout is a one-time order, not a mandate: each
        # payment buys a fixed period recorded on billing_subscriptions.
        # Downgrade rows whose period has ended so entitlement expires.
        "task": "core.tasks.budget_tasks.expire_plural_subscriptions",
        "schedule": 3600.0,  # hourly
        "options": {"queue": "maintenance"},
    },
    "refresh-expiring-tokens": {
        "task": "core.tasks.token_refresh.refresh_expiring_tokens",
        "schedule": 900.0,  # every 15 minutes
        "options": {"queue": "maintenance"},
    },
    "generate-monthly-invoices": {
        # Beat crontabs are evaluated in the app timezone (Asia/Kolkata).
        # 06:30 IST on the 1st == 01:00 UTC on the 1st, i.e. AFTER the
        # billed month has closed in UTC (the generator's task-count
        # window is UTC). The previous 01:00 IST slot was 19:30 UTC on
        # the LAST day of the month: late tasks were missed and the
        # invoice_number uniqueness constraint blocked regeneration.
        "task": "core.tasks.invoice_tasks.generate_monthly_invoices",
        "schedule": crontab(hour=6, minute=30, day_of_month="1"),
        "options": {"queue": "maintenance"},
    },
    "dispatch-due-rpa-schedules": {
        # Poll every 5 minutes for RPA schedules whose next_run_at has
        # passed. Each dispatch enqueues a ``run_rpa_schedule`` per
        # due row; the worker handles backoff + last_run_* updates.
        "task": "core.tasks.rpa_tasks.dispatch_due_rpa_schedules",
        "schedule": 300.0,
        "options": {"queue": "rpa"},
    },
    "record-health-snapshot": {
        # Phase 5 SLA telemetry: one /health snapshot recorded into
        # health_check_history every 5 minutes so /health/checks +
        # /health/uptime can return real history instead of a single
        # live probe. See core/tasks/health_snapshot.py.
        "task": "core.tasks.health_snapshot.record_health_snapshot",
        "schedule": 300.0,  # every 5 minutes
        "options": {"queue": "maintenance"},
    },
    "compliance-alerts-daily": {
        # Moved from the dead core.cron.celery_beat app (nothing ran it).
        "task": "core.cron.tasks.run_compliance_alerts",
        "schedule": crontab(hour=6, minute=0),  # 6:00 AM IST daily
        "options": {"queue": "maintenance"},
    },
    "shadow-reconciliation-report": {
        "task": "core.tasks.report_tasks.generate_report",
        "schedule": crontab(hour=8, minute=0, day_of_week="monday"),  # weekly Mon 8 AM IST
        "args": [
            {
                "report_type": "shadow_reconciliation",
                "params": {},
                "company_id": "__all__",
                "tenant_id": "__system__",
                "delivery_channels": [],
                "format": "pdf",
            },
        ],
        "options": {"queue": "reports"},
    },
}

# ── Auto-discover tasks from the core.tasks package ─────────────────
app.autodiscover_tasks(["core.tasks"])


# ── Structured logging + request correlation (bug sheet 2026-09-14 #8) ─
# Celery replaces the root logger's handlers at worker/beat startup unless
# something is connected to ``setup_logging``; route it through the same
# single-line JSON configuration the API uses.
REQUEST_ID_HEADER = "request_id"
# enterprise-gate: process-local-ok reason=per-worker-process-contextvar-reset-tokens-keyed-by-task-id
_task_context_tokens: dict[str, Any] = {}
# enterprise-gate: process-local-ok reason=per-worker-process-open-task-spans-keyed-by-task-id
_task_spans: dict[str, tracing.SpanHandle] = {}


@setup_logging.connect
def _configure_celery_logging(**_kwargs: Any) -> None:
    from core.logging_config import configure_logging

    configure_logging()


@worker_process_init.connect
def _mark_worker_process(**_kwargs: Any) -> None:
    """Tell the async runner this process is a worker.

    ``run_async`` uses its persistent loop only here; in a process that serves
    requests it takes a private engine instead, so the shared pool never holds
    a connection bound to the runner loop (FINDINGS A-54).
    """
    from core.tasks.async_runner import mark_worker_process

    mark_worker_process()


@worker_init.connect
def _refuse_worker_with_invalid_tracing(**_kwargs: Any) -> None:
    """A worker never starts with tracing on and misconfigured.

    Runs in the main worker process before the pool starts. Celery's
    ``Signal.send`` logs and swallows any ``Exception`` a receiver raises, so
    the refusal is raised as ``SystemExit``, which it does not catch. The
    tracer itself is installed per child process (``_start_tracing``): an
    exporter's thread would not survive the fork.
    """
    from core.config import settings

    if not settings.tracing_enabled:
        return
    try:
        tracing.validate_settings()
    except tracing.TracingError as exc:
        raise SystemExit(f"Refusing to start the worker: {exc}") from exc


@worker_process_init.connect
def _start_tracing(**_kwargs: Any) -> None:
    """Install the tracer the settings describe in this child (off by default; a misconfiguration stops the child)."""
    try:
        tracing.init_tracing_from_settings()
    except tracing.TracingError as exc:
        raise SystemExit(f"Refusing to start the worker process: {exc}") from exc


@worker_process_shutdown.connect
def _stop_tracing(**_kwargs: Any) -> None:
    tracing.shutdown_tracing()


@beat_init.connect
def _mark_beat_process(**_kwargs: Any) -> None:
    """Beat runs the same task bodies in its own process."""
    from core.tasks.async_runner import mark_worker_process

    mark_worker_process()


@worker_init.connect
def _refuse_worker_without_vault_key(**_kwargs: Any) -> None:
    """A worker never starts without a usable credential-vault key.

    Runs in the main worker process before the pool starts. Celery's
    ``Signal.send`` logs and swallows any ``Exception`` a receiver raises,
    so the refusal is raised as ``SystemExit``, which it does not catch.
    """
    from core.crypto.credential_vault import VaultKeyNotConfiguredError, assert_vault_key_configured

    try:
        assert_vault_key_configured()
    except ValueError as exc:
        reason = str(exc) if isinstance(exc, VaultKeyNotConfiguredError) else f"{type(exc).__name__}: {exc}"
        raise SystemExit(f"Refusing to start the worker: {reason}") from exc


@worker_process_init.connect
def _load_plugins_in_worker(**_kwargs: Any) -> None:
    """Workers run agents and connectors too, so they load the same plugins as the API."""
    from connectors.plugins import load_configured_plugins

    load_configured_plugins()


@worker_process_init.connect
def _prewarm_spend_meter(**_kwargs: Any) -> None:
    """While spend metering is on, load its code in this child so the first metered call does not.

    Nothing at all while off; ``prewarm`` never raises (a failure is logged and
    the first metered call imports the code itself).
    """
    from core import spend

    spend.prewarm()


# The agent checkpoint store is deliberately NOT opened in worker_process_init:
# Celery prefork kills a child that has not reported ready within a few
# seconds, so a slow or unreachable checkpoint database would respawn-loop
# every worker and stop all queues. The first agent run opens it lazily on the
# worker's persistent run_async loop and fails that run closed with a reason
# code (core/langgraph/checkpointer.py::get_checkpointer).


@worker_process_shutdown.connect
def _close_checkpointer_in_worker(**_kwargs: Any) -> None:
    """Close the checkpoint pool, if a run opened one, on the loop that owns it."""
    from core.langgraph.checkpointer import close_checkpointer
    from core.tasks.async_runner import run_async

    try:
        run_async(close_checkpointer())
    # enterprise-gate: broad-except-ok reason=process-exit-cleanup-only-connections-die-with-the-worker
    except Exception as exc:
        structlog.get_logger().warning("langgraph_checkpointer_worker_close_failed", error_type=type(exc).__name__)


@worker_process_shutdown.connect
def _drain_spend_writer(**_kwargs: Any) -> None:
    """Stop this worker's spend usage writer, if metering started one, and spill what is left."""
    try:
        from core import spend

        spend.drain_blocking(5.0)
    # enterprise-gate: broad-except-ok reason=process-exit-spend-drain-failure-is-logged
    except Exception as exc:
        structlog.get_logger().warning("spend_writer_worker_drain_failed", error_type=type(exc).__name__)


@before_task_publish.connect
def propagate_request_id_to_task(headers: dict[str, Any] | None = None, **_kwargs: Any) -> None:
    """Copy the caller's ``request_id`` contextvar, and the trace context in progress, into the task headers."""
    if headers is None:
        return
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    if request_id and not headers.get(REQUEST_ID_HEADER):
        headers[REQUEST_ID_HEADER] = str(request_id)
    tracing.inject_headers(headers)


@before_task_publish.connect
def stamp_task_publish_time(headers: dict[str, Any] | None = None, **_kwargs: Any) -> None:
    """Queue wait: record when the task was published, so the worker can meter how long it waited."""
    if headers is not None:
        stamp_enqueued(headers)


def _trace_headers_from_task(task: Any) -> dict[str, str]:
    """The W3C trace context the publisher put in the task headers, if any."""
    request = getattr(task, "request", None)
    found: dict[str, str] = {}
    for source in (request, getattr(request, "headers", None)):
        get = getattr(source, "get", None)
        if not callable(get):
            continue
        for key in tracing.TRACE_CONTEXT_HEADERS:
            value = get(key)
            if value and key not in found:
                found[key] = str(value)
    return found


def _request_id_from_task(task: Any, task_id: str) -> str:
    request = getattr(task, "request", None)
    for source in (request, getattr(request, "headers", None)):
        get = getattr(source, "get", None)
        if callable(get):
            value = get(REQUEST_ID_HEADER)
            if value:
                return str(value)
    return str(task_id)


@task_prerun.connect
def bind_task_log_context(task_id: str = "", task: Any = None, **_kwargs: Any) -> None:
    """Bind ``request_id`` (propagated header, else the task id) + task name."""
    request_id = _request_id_from_task(task, task_id)
    tokens = structlog.contextvars.bind_contextvars(
        request_id=request_id,
        task_id=str(task_id),
        task_name=str(getattr(task, "name", "") or ""),
    )
    _task_context_tokens[str(task_id)] = tokens
    # Tracing (off by default): the task span continues the publisher's trace.
    _task_spans[str(task_id)] = tracing.start(
        "agenticorg.task.run",
        kind=tracing.SpanKind.CONSUMER,
        parent=_trace_headers_from_task(task) if tracing.enabled() else None,
        **{"task.name": str(getattr(task, "name", "") or ""), "task.id": str(task_id), "request.id": request_id},
    )
    waited = observe_queue_wait(task)
    if waited is not None:
        _task_spans[str(task_id)].set(**{"task.queue_wait_ms": int(waited * 1000)})


@task_postrun.connect
def clear_task_log_context(task_id: str = "", state: Any = None, **_kwargs: Any) -> None:
    """Restore the pre-task context (a bare worker context becomes empty again)."""
    task_span = _task_spans.pop(str(task_id), None)
    if task_span is not None:
        task_span.set(**{"task.state": str(state or "")})
        task_span.end()
    tokens = _task_context_tokens.pop(str(task_id), None)
    if tokens is None:
        structlog.contextvars.clear_contextvars()
        return
    try:
        structlog.contextvars.reset_contextvars(**tokens)
    except ValueError:
        # Token created in another context (thread pool hand-off): fail safe.
        structlog.contextvars.clear_contextvars()


# ── Foundation #7 PR-E: hermetic-CI seam ────────────────────────────
# Eager mode + invocation capture are NOT activated at module
# import time — that latches the config on the singleton ``app``
# even after the env var is later cleared, which silently turns
# integration tests into eager runs. Activation is delegated to
# ``core.test_doubles.fake_celery.activate(app)``, which the test
# conftest calls explicitly. Tests (or the integration-tests CI
# job) can call ``fake_celery.deactivate(app)`` to opt back to
# real broker dispatch without leaving eager-mode latched.
