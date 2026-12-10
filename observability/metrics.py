"""Prometheus metrics — safe for multi-tenant scale.

Design rules (gap analysis #14):
  - NO raw tenant IDs, agent IDs, or tool names as metric labels.
    Those are high-cardinality identifiers that explode Prometheus
    storage and leak customer info into the observability plane.
  - Use low-cardinality dimensions only: domain, status, model, role,
    priority, connector_name (capped set of 54).
  - High-cardinality identifiers belong in structured logs and traces
    (structlog + OpenTelemetry), not metrics.
"""

from prometheus_client import Counter, Gauge, Histogram

# ── Task execution ──────────────────────────────────────────────────

tasks_total = Counter(
    "agenticorg_tasks_total",
    "Total tasks executed",
    ["domain", "agent_type", "status"],
)
task_latency = Histogram(
    "agenticorg_task_latency_seconds",
    "Task execution latency",
    ["domain", "agent_type"],
)

agent_runs_stopped_total = Counter(
    "agenticorg_agent_runs_stopped_total",
    "Agent runs stopped by an execution limit, by reason (step_limit, duration_limit, tool_call_limit, loop_detected)",
    ["reason"],
)

# ── HITL ────────────────────────────────────────────────────────────
# Every Gauge uses a live* multiprocess_mode so mark_process_dead removes dead
# Celery/Gunicorn workers instead of leaving stale alerts behind after OOM/SIGKILL.

hitl_rate = Gauge(
    "agenticorg_hitl_rate",
    "HITL intervention rate",
    ["domain", "agent_type"],
    multiprocess_mode="liveall",
)
hitl_overdue = Gauge(
    "agenticorg_hitl_overdue_count",
    "Overdue HITL items",
    ["assignee_role", "priority"],
    multiprocess_mode="livemax",
)

# ── Agent quality ───────────────────────────────────────────────────

confidence_avg = Gauge(
    "agenticorg_agent_confidence_avg",
    "Average confidence score",
    ["agent_type"],
    multiprocess_mode="liveall",
)
tool_success_rate = Gauge(
    "agenticorg_tool_success_rate",
    "Tool success rate observed during agent runs",
    ["agent_type"],
    multiprocess_mode="liveall",
)
shadow_accuracy = Gauge(
    "agenticorg_shadow_accuracy",
    "Shadow comparison accuracy",
    ["domain"],
    multiprocess_mode="liveall",
)

# ── Connectors / tools ─────────────────────────────────────────────

tool_error_rate = Gauge(
    "agenticorg_tool_error_rate",
    "Tool error rate",
    ["connector_name", "error_code"],
    multiprocess_mode="liveall",
)
circuit_breaker_state = Gauge(
    "agenticorg_circuit_breaker_state",
    "Circuit breaker state (0=closed, 1=open)",
    ["connector_name"],
    multiprocess_mode="livemax",
)

# ── Grant enforcement ───────────────────────────────────────────────
# One series per (mode, reason): mode is ``warn`` (the call was allowed and
# would have been denied) or ``deny`` (the call was refused); reason is the
# fixed denial vocabulary in auth/grant_enforcement.py. Grant ids, tools and
# tenants go to the structured log event, never to labels.

grant_enforcement_denials_total = Counter(
    "agenticorg_grant_enforcement_denials_total",
    "Agent tool calls denied, or that would be denied in warn mode, by grant enforcement",
    ["mode", "reason"],
)
operator_override_blocks_total = Counter(
    "agenticorg_operator_override_blocks_total",
    "Model, agent, workflow and tool calls refused by an operator override",
    ["target_kind", "mode"],
)
model_gateway_decisions_total = Counter(
    "agenticorg_model_gateway_decisions_total",
    "Model gateway decisions by outcome (applied, passthrough, refused)",
    ["outcome"],
)
model_gateway_limit_outcomes_total = Counter(
    "agenticorg_model_gateway_limit_outcomes_total",
    "Model gateway per-model limit checks by limit (concurrency, rate) and outcome (allowed, rejected, unavailable)",
    ["limit", "outcome"],
)

guardrail_outcomes_total = Counter(
    "agenticorg_guardrail_outcomes_total",
    "Guardrail outcomes by stage, detector, action and mode (flag_only, enforced)",
    ["stage", "detector", "action", "mode"],
)

# ── Tamper-evident audit (core/governance/audit_chain.py) ──────────

audit_chain_links_total = Counter(
    "agenticorg_audit_chain_links_total",
    "Audit rows sealed into a tenant's hash chain",
)

audit_chain_verifications_total = Counter(
    "agenticorg_audit_chain_verifications_total",
    "Audit chain verifications by result (empty, verified, broken, error)",
    ["result"],
)

# ── Knowledge retrieval quality (core/rag/metrics.py) ──────────────

knowledge_searches_total = Counter(
    "agenticorg_knowledge_searches_total",
    "Knowledge searches by retrieval path (ragflow, hybrid, vector_keyword) and outcome (hits, empty)",
    ["path", "outcome"],
)
knowledge_search_relevance = Histogram(
    "agenticorg_knowledge_search_relevance",
    "Mean share of the query terms the returned chunks carry, by retrieval path",
    ["path"],
    buckets=(0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0),
)
knowledge_search_latency_seconds = Histogram(
    "agenticorg_knowledge_search_latency_seconds",
    "Knowledge search latency by retrieval path",
    ["path"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0),
)

# ── Synthetic checks (observability/synthetic.py) ──────────────────

synthetic_checks_total = Counter(
    "agenticorg_synthetic_checks_total",
    "Synthetic check runs by kind (model, knowledge, guardrail, audit_chain) and result (ok, failed, error)",
    ["kind", "result"],
)

# ── Model calls (agent path and direct router) ─────────────────────

model_calls_total = Counter(
    "agenticorg_model_calls_total",
    "Model calls by provider, model and outcome (completed, failed)",
    ["provider", "model", "outcome"],
)
model_call_latency_seconds = Histogram(
    "agenticorg_model_call_latency_seconds",
    "Model call latency by provider and model",
    ["provider", "model"],
    buckets=(0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 60.0),
)
model_call_tokens_total = Counter(
    "agenticorg_model_call_tokens_total",
    "Tokens by provider, model and direction (input, output, total)",
    ["provider", "model", "direction"],
)
model_call_cost_usd_total = Counter(
    "agenticorg_model_call_cost_usd_total",
    "Model call cost in USD by provider and model",
    ["provider", "model"],
)
model_call_output_tokens_per_second = Histogram(
    "agenticorg_model_call_output_tokens_per_second",
    "Output tokens per second of model calls by provider and model",
    ["provider", "model"],
    buckets=(5, 10, 20, 40, 80, 160, 320),
)
model_call_errors_total = Counter(
    "agenticorg_model_call_errors_total",
    "Failed model calls by provider, model and error type",
    ["provider", "model", "error_type"],
)
model_fallbacks_total = Counter(
    "agenticorg_model_fallbacks_total",
    "Model calls answered by a fallback model, by provider, from and to model",
    ["provider", "from_model", "to_model"],
)
model_admission_wait_seconds = Histogram(
    "agenticorg_model_admission_wait_seconds",
    "Time a model call waited at admission under the per-model limits",
    ["provider", "model"],
    buckets=(0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0),
)
output_schema_checks_total = Counter(
    "agenticorg_output_schema_checks_total",
    "Agent answers checked against a declared output schema, by result (valid, repaired, retry, escalated, unusable)",
    ["result"],
)
context_window_trims_total = Counter(
    "agenticorg_context_window_trims_total",
    "Model calls whose conversation was trimmed to fit the context window, by result (fitted, still_over)",
    ["result"],
)
model_first_token_seconds = Histogram(
    "agenticorg_model_first_token_seconds",
    "Time from a model call's start to its first token (measured only while stream timing is on)",
    ["provider", "model"],
    buckets=(0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0),
)
task_queue_wait_seconds = Histogram(
    "agenticorg_task_queue_wait_seconds",
    "Time a background task waited between publish and start, by queue",
    ["queue"],
    buckets=(0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 15.0, 60.0, 300.0, 900.0),
)
residency_refusals_total = Counter(
    "agenticorg_residency_refusals_total",
    "Providers refused by residency enforcement, by reason",
    ["reason"],
)
grant_enforcement_mode_fallbacks_total = Counter(
    "agenticorg_grant_enforcement_mode_fallbacks_total",
    "Runs whose grants.enforce_closed mode could not be read from the flag store",
    ["outcome"],
)

# ── LLM cost ────────────────────────────────────────────────────────

llm_tokens_total = Counter(
    "agenticorg_llm_tokens_total",
    "Total LLM tokens consumed",
    ["model"],
)
llm_cost_total = Counter(
    "agenticorg_llm_cost_usd_total",
    "Total LLM cost in USD",
    ["model"],
)

# ── STP / automation rate ───────────────────────────────────────────

stp_rate = Gauge(
    "agenticorg_stp_rate",
    "Straight-through processing rate",
    ["domain"],
    multiprocess_mode="liveall",
)

# Scaling

agent_replicas = Gauge(
    "agenticorg_agent_replicas",
    "Agent replicas running",
    ["agent_type"],
    multiprocess_mode="livemax",
)
# ── Tamper-evident chains and spend caps (PRD §10 alerts) ───────────

chain_verifications_total = Counter(
    "agenticorg_chain_verifications_total",
    "Verifications of a tamper-evident chain, by chain and outcome. A failure means stored "
    "evidence no longer matches the digest recorded for it: it is never a transient error.",
    ["chain", "outcome"],
)
budget_cap_events_total = Counter(
    "agenticorg_budget_cap_events_total",
    "Spend caps crossed, by outcome: warned (past the configured warning point) or exhausted "
    "(at or past the cap itself, where work starts being refused).",
    ["outcome"],
)

# ── HITL conditions ─────────────────────────────────────────────────

hitl_condition_parse_failures_total = Counter(
    "agenticorg_hitl_condition_parse_failures_total",
    "HITL conditions outside the supported grammar, by stage, reason code and outcome",
    ["stage", "reason", "outcome"],
)

# ── AI spend intelligence (core/spend/) ─────────────────────────────
# Usage-type and reason labels only: never a tenant, user, agent, tool or email.

spend_usage_submitted_total = Counter(
    "agenticorg_spend_usage_submitted_total",
    "Usage events handed to the writer queue",
    ["usage_type"],
)
spend_usage_records_total = Counter(
    "agenticorg_spend_usage_records_total",
    "Usage records by type and outcome (written, duplicate, skipped)",
    ["usage_type", "outcome"],
)
spend_usage_write_failures_total = Counter(
    "agenticorg_spend_usage_write_failures_total",
    "Usage events not written by the writer, by reason (queue_full, db_error, spilled, spill_failed, "
    "shutdown_lost, paused, no_tenant (a tenant id that is not a UUID), hook_error, tenant_mismatch)",
    ["usage_type", "reason"],
)
# A call with no tenant at all (a tenantless router call) is routine and counted here as no_tenant,
# not as a write failure, so it never holds the write-failure alert open.
spend_unmetered_calls_total = Counter(
    "agenticorg_spend_unmetered_calls_total",
    "Calls that produced no usage quantity or had no tenant to meter (failed_no_usage, timeout_estimated, "
    "cancelled, no_tenant)",
    ["usage_type", "reason"],
)
# Gap counts (usage already counted above when it went unmetered) that a shutdown dropped before
# they reached spend_meter_gaps. Kept apart from the write failures: the loss was counted once already.
spend_meter_gaps_lost_total = Counter(
    "agenticorg_spend_meter_gaps_lost_total",
    "Meter gap counts dropped at shutdown before they were written, by the gap's reason",
    ["usage_type", "reason"],
)
# Gap counts the in-process gap aggregator could not keep: it was full (core/spend/writer.py
# MAX_GAP_KEYS, during a database outage or a stalled writer) and held no coarser key of the same
# tenant, day, usage type and reason to fold them into. The gap report undercounts by this much.
spend_meter_gaps_overflow_total = Counter(
    "agenticorg_spend_meter_gaps_overflow_total",
    "Meter gap counts dropped because the in-process gap aggregator was full, by the gap's reason",
    ["usage_type", "reason"],
)
# livemax: a Celery child that dies with a backlog leaves no series behind (mark_process_dead
# removes live* gauge files), and the backlog alert reads max() across processes.
spend_usage_pending = Gauge(
    "agenticorg_spend_usage_pending",
    "Usage events queued or awaiting retry in this process",
    multiprocess_mode="livemax",
)
spend_hook_seconds = Histogram(
    "agenticorg_spend_hook_seconds",
    "Time the spend hook adds to a metered call (event build and queue put)",
    ["usage_type"],
    buckets=(0.00005, 0.0001, 0.0005, 0.001, 0.002, 0.005, 0.01, 0.05, 0.25, 1.0),
)
spend_writer_flush_seconds = Histogram(
    "agenticorg_spend_writer_flush_seconds",
    "Duration of one writer flush",
    [],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
