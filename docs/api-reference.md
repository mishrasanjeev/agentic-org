# API Reference

> **Historical reference warning (2026-07-15):** This hand-maintained page is illustrative and may lag the runtime. Generated OpenAPI and route metadata are authoritative for paths, schemas, and current authentication requirements. Use [Current Product Status](PRODUCT_STATUS.md) for shipped/configuration-dependent boundaries. Do not infer that every endpoint below is enabled, tenant-safe, or production-proven; verify a retained test/release artifact. The request-flow diagram is a target model, not evidence that every route traverses every shown control.

Base URL: `http://localhost:8000`
OpenAPI docs: `http://localhost:8000/docs`

All endpoints require authentication via Bearer JWT token or API key (except `/api/v1/health`). API keys use the `ao_sk_` prefix, are bcrypt-hashed, scoped, and revocable. Generate them from Settings > API Keys in the dashboard (admin-only).

## Request Flow

Every API request passes through a standard middleware pipeline before reaching the handler:

```mermaid
sequenceDiagram
    autonumber
    participant Client
    participant CORS as CORS Middleware
    participant Auth as Auth Middleware
    participant Tenant as Tenant Context
    participant RateLimit as Rate Limiter
    participant Route as Route Handler
    participant DB as PostgreSQL (RLS)
    participant Audit as Audit Log

    Client->>CORS: HTTP Request
    CORS->>Auth: Forward (origin validated)

    Auth->>Auth: Extract Bearer JWT
    Auth->>Auth: Validate signature + expiry
    Auth->>Auth: Check required scopes

    alt Invalid/Expired Token
        Auth-->>Client: 401 Unauthorized
    else Missing Scope
        Auth-->>Client: 403 Forbidden (E1007)
    end

    Auth->>Tenant: Inject tenant_id from JWT claims
    Tenant->>Tenant: Set PostgreSQL RLS context
    Tenant->>RateLimit: Forward with tenant context

    RateLimit->>RateLimit: Token bucket check
    alt Rate Exceeded
        RateLimit-->>Client: 429 Too Many Requests
    end

    RateLimit->>Route: Execute handler

    Route->>DB: Query (RLS-filtered by tenant)
    DB-->>Route: Results

    Route->>Audit: Log action (HMAC signed)
    Route-->>Client: JSON Response
```

---

## Authentication

```mermaid
sequenceDiagram
    participant Client
    participant Grantex as Grantex Auth Server
    participant API as AgenticOrg API

    Client->>Grantex: POST /oauth2/token<br/>(client_credentials grant)
    Note right of Client: client_id + client_secret<br/>+ requested scopes
    Grantex-->>Client: JWT access token<br/>(contains tenant_id, scopes, exp)

    Client->>API: GET /api/v1/agents<br/>Authorization: Bearer {token}
    API->>API: Validate JWT
    API-->>Client: 200 OK + response
```

```bash
# Obtain platform token
curl -X POST https://auth.yourorg.com/oauth2/token \
  -d "grant_type=client_credentials" \
  -d "client_id=$GRANTEX_CLIENT_ID" \
  -d "client_secret=$GRANTEX_CLIENT_SECRET" \
  -d "scope=agenticorg:orchestrate agenticorg:agents:read"

# Use token in requests
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/agents
```

### Scope Hierarchy

```mermaid
graph TD
    Root["agenticorg:*<br/><i>superadmin</i>"]
    Root --> Orchestrate["agenticorg:orchestrate<br/><i>run workflows</i>"]
    Root --> AgentsAll["agenticorg:agents:*"]
    Root --> WorkflowsAll["agenticorg:workflows:*"]
    Root --> ComplianceAll["agenticorg:compliance:*"]

    AgentsAll --> AgentsRead["agenticorg:agents:read"]
    AgentsAll --> AgentsWrite["agenticorg:agents:write"]
    AgentsAll --> AgentsAdmin["agenticorg:agents:admin<br/><i>promote, pause, delete</i>"]

    WorkflowsAll --> WfRead["agenticorg:workflows:read"]
    WorkflowsAll --> WfWrite["agenticorg:workflows:write"]
    WorkflowsAll --> WfRun["agenticorg:workflows:run"]

    ComplianceAll --> DSAR["agenticorg:compliance:dsar"]
    ComplianceAll --> Evidence["agenticorg:compliance:evidence"]
    ComplianceAll --> AuditRead["agenticorg:compliance:audit:read"]

    style Root fill:#fce4ec,stroke:#c62828,stroke-width:2px
    style AgentsAll fill:#fff3e0,stroke:#e65100
    style WorkflowsAll fill:#e1f5fe,stroke:#01579b
    style ComplianceAll fill:#f3e5f5,stroke:#6a1b9a
```

### Password Reset

**Forgot Password**
```
POST /api/v1/auth/forgot-password
```
Public endpoint (no auth required). Sends a password reset email if the email is registered. Always returns 200 to prevent email enumeration. Rate-limited to 3 requests per email per hour.

**Request Body:**
```json
{
  "email": "user@company.com"
}
```

**Response:** `200 OK`
```json
{
  "status": "ok",
  "message": "If that email is registered, a reset link has been sent."
}
```

**Reset Password**
```
POST /api/v1/auth/reset-password
```
Public endpoint (no auth required). Validates the reset JWT token and sets a new password. Token is single-use (blacklisted after use) and expires in 1 hour.

**Request Body:**
```json
{
  "token": "eyJhbGciOi...",
  "password": "NewSecurePass1"
}
```

**Response:** `200 OK`
```json
{
  "status": "ok",
  "message": "Password has been reset. You can now sign in."
}
```

**Error Responses:**
| Status | Detail |
|--------|--------|
| 400 | Invalid or expired reset token |
| 400 | Password must be at least 8 characters with uppercase, lowercase, and a number |

---

## Agents

### Create Agent
```
POST /api/v1/agents
```
Creates a new agent in `shadow` status. Requires `agenticorg:agents:write` scope.

**Request Body:**
```json
{
  "name": "Invoice Validator — GST Specialist",
  "agent_type": "invoice_validator_gst",
  "domain": "finance",
  "llm_model": "claude-3-5-sonnet-20241022",
  "confidence_floor": 0.90,
  "hitl_condition": "total > 500000 OR einvoice_failed==true",
  "authorized_tools": ["oracle_fusion:read:purchase_order", "gstn_api:read:validate_gstin"],
  "initial_status": "shadow",
  "shadow_comparison_agent": "ap-processor-001",
  "shadow_min_samples": 100,
  "shadow_accuracy_floor": 0.95,
  "cost_controls": {
    "daily_token_budget": 500000,
    "monthly_cost_cap_usd": 200,
    "on_budget_exceeded": "pause_and_alert"
  }
}
```

**Response:** `201 Created`
```json
{
  "agent_id": "uuid",
  "status": "shadow",
  "token_issued": true
}
```

### Generate Agent
```
POST /api/v1/agents/generate
```
Generates one or more launchable agent configurations from a plain-English
description. If `deploy` is true, the top suggestion is created as a shadow
agent. Generated `agent_type`, `domain`, and tool selections are validated
against the same runtime catalog used by A2A, MCP, and workflow generation.

**Request Body:**
```json
{
  "description": "Create a contract intelligence agent that uses Confluence knowledge and Jira issues to review renewal risk.",
  "deploy": false,
  "company_id": "optional-company-uuid"
}
```

**Response:** `200 OK`
```json
{
  "suggestions": [
    {
      "employee_name": "Contract Intelligence Analyst",
      "agent_type": "contract_intelligence",
      "domain": "ops",
      "suggested_tools": ["search_content_fulltext", "create_page", "search_issues"]
    }
  ],
  "deployed": false,
  "agent_id": null
}
```

### Agent CRUD Flow

```mermaid
flowchart LR
    Create["POST /agents<br/><i>creates in shadow</i>"] --> Read["GET /agents/{id}<br/><i>read details</i>"]
    Read --> Update["PUT/PATCH /agents/{id}<br/><i>update config</i>"]
    Update --> Promote["POST /agents/{id}/promote<br/><i>advance lifecycle</i>"]
    Promote --> Pause["POST /agents/{id}/pause<br/><i>kill switch</i>"]
    Pause --> Resume["POST /agents/{id}/resume"]

    Create --> Clone["POST /agents/{id}/clone<br/><i>inherit scopes</i>"]
    Promote --> Rollback["POST /agents/{id}/rollback<br/><i>revert version</i>"]

    style Create fill:#f1f8e9,stroke:#33691e
    style Pause fill:#fce4ec,stroke:#c62828
    style Promote fill:#e1f5fe,stroke:#01579b
```

### Clone Agent
```
POST /api/v1/agents/{parent_id}/clone
```
Clone an existing agent with overrides. Child cannot elevate parent's scopes.

### Kill Switch
```
POST /api/v1/agents/{id}/pause
```
Immediately pauses agent, revokes token, stops accepting new tasks. Effective in <30 seconds.

---

## Connectors

### Get Connector
```
GET /api/v1/connectors/{conn_id}
```
Returns full connector details including auth type and tool functions.

### Update Connector
```
PUT /api/v1/connectors/{conn_id}
```
Update connector authentication, base URL, rate limit, or status.

**Request Body:**
```json
{
  "auth_type": "bolt_bot_token",
  "auth_config": {"bot_token": "xoxb-..."},
  "secret_ref": "gcp-secret-manager://slack-bot-token",
  "rate_limit_rpm": 200
}
```

**Response:** `200 OK` — Returns updated connector object.

**Error Responses:**
| Status | Detail |
|--------|--------|
| 404 | Connector not found |
| 409 | Connector name already exists (on create) |

### Connector Registry
```
GET /api/v1/connectors/registry
```
Returns the full connector registry with all 54 connectors, their categories, tool counts, and auth types. No write scope required.

**Response:** `200 OK`
```json
{
  "total_connectors": 54,
  "total_tools": 340,
  "categories": ["finance", "hr", "marketing", "ops", "comms"],
  "connectors": [
    {
      "name": "gstn",
      "category": "finance",
      "auth_type": "gsp_dsc",
      "tool_count": 8,
      "tools": ["validate_gstin", "file_gstr1", "file_gstr3b", "..."]
    }
  ]
}
```

### Retest Connector
```
POST /api/v1/connectors/{conn_id}/retest
```
Triggers a health check and connectivity test for the specified connector. Returns updated status (healthy/degraded/down).

**Request Body:** (optional)
```json
{
  "timeout_seconds": 10
}
```

**Response:** `200 OK`
```json
{
  "connector_id": "uuid",
  "status": "healthy",
  "latency_ms": 142,
  "last_tested": "2026-03-31T10:00:00Z"
}
```

---

## API Keys

All three routes need `agenticorg:admin`.

### List API Keys
```
GET /api/v1/org/api-keys
```
Returns every API key of the current organization, active and revoked, newest
first. The secret is never returned.

**Response:** `200 OK`
```json
[
  {
    "id": "uuid",
    "name": "Production SDK Key",
    "prefix": "ao_sk_1a2b3c",
    "scopes": ["agents:read", "agents:write", "connectors.read", "mcp:read", "mcp:call", "a2a:read"],
    "status": "active",
    "last_used_at": "2026-03-31T09:30:00+00:00",
    "expires_at": null,
    "created_at": "2026-03-15T08:00:00+00:00"
  }
]
```

### Create API Key
```
POST /api/v1/org/api-keys
```
Generates a new API key. The full key (`ao_sk_` followed by 40 hex characters) is returned only once; it is bcrypt-hashed before storage. The caller must be an administrator user of the organization: an administrator API key gets `403`. Maximum 10 active keys per organization (`400` beyond that).

**Request Body:**
```json
{
  "name": "My SDK Key",
  "scopes": ["agents:read", "agents:write", "connectors.read", "mcp:read", "mcp:call", "a2a:read"],
  "expires_days": 90
}
```

`scopes` may be omitted or empty: the key then gets the default scopes shown
above (`agents:read`, `agents:write`, `connectors.read`, `mcp:read`,
`mcp:call`, `a2a:read`). `expires_days` may be omitted or `null` for a key
that never expires. A scope that looks like the administrator scope but is not
exactly `agenticorg:admin` (for example `agenticorg:admin:full`) gets `422`.

**Response:** `201 Created`
```json
{
  "id": "uuid",
  "name": "My SDK Key",
  "prefix": "ao_sk_1a2b3c",
  "key": "ao_sk_...",
  "scopes": ["agents:read", "agents:write", "connectors.read", "mcp:read", "mcp:call", "a2a:read"],
  "expires_at": "2026-06-29T10:00:00+00:00",
  "created_at": "2026-03-31T10:00:00+00:00"
}
```

### Revoke API Key
```
DELETE /api/v1/org/api-keys/{key_id}
```
Permanently revokes an API key. An unknown key gets `404` and a key that is
already revoked gets `400`. Keys cannot be edited: to change a key's scopes,
create a replacement and revoke the old key.

**Response:** `200 OK`
```json
{
  "status": "revoked",
  "key_id": "uuid"
}
```

### Available Scopes

| Scope | Description |
|-------|-------------|
| `agents:read` | List and view agents |
| `agents:write` | Create and change agents, and run one by id (`POST /agents/{id}/run`) |
| `agents:run` | Legacy alias of `agents:write`, still accepted on keys issued before 2026-09-13 |
| `connectors.read` | List connectors and their tools |
| `connectors:read` | Legacy alias of `connectors.read` |
| `mcp:read` | Reserved for MCP reads; tool discovery (`GET /mcp/tools`) is public |
| `mcp:call` | Execute MCP tool calls (`POST /mcp/call`); accepted as `mcp:write` |
| `mcp:write` | Execute MCP tool calls (`POST /mcp/call`) |
| `a2a:read` | Read legacy AgenticOrg task status (`GET /a2a/tasks/{id}`); generic cards are public |
| `a2a:write` | Run a non-commerce agent by type through the legacy task API or A2A v1 `message:send` |

A key may also carry any other route family scope listed in
`docs/operations/grant-enforcement.md`, or `agenticorg:admin` for an
administrator key. The A2A and MCP scopes are checked only when the deployment
sets `AGENTICORG_ROUTE_SCOPE_A2A_MCP=true`; until then any authenticated key
reaches those routes. The default key scopes include `mcp:call` and `a2a:read`
but not `a2a:write`.

The A2A v1 `POST /api/v1/a2a/message:send` enforces the generic-agent
`a2a:write` or admin scope independently of that legacy feature switch.
Merchant-issued buyer credentials are accepted only for seller-specific,
non-binding A2A text answers and a private extended card. See
[A2A interoperability](a2a-interoperability.md) for the wire format,
credential issuance/revocation, and supported subset.

---

## Dashboards

### CFO KPIs
```
GET /api/v1/kpis/cfo
```
Returns all CFO dashboard KPI data. Requires JWT with CFO or CEO role.

**Query Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `company_id` | uuid | No | Filter by company (for multi-company setups). Defaults to user's active company. |
| `period` | string | No | Time period: `today`, `this_week`, `this_month`, `this_quarter`, `this_year`. Default: `this_month`. |
| `compare` | boolean | No | Include comparison to previous period. Default: `true`. |

**Response:** `200 OK`
```json
{
  "period": "2026-03",
  "company_id": "uuid",
  "kpis": {
    "cash_runway_months": 14.2,
    "burn_rate_monthly": 2850000,
    "burn_rate_trend": [2700000, 2900000, 2850000],
    "dso_days": 42,
    "dso_previous": 45,
    "dpo_days": 38,
    "dpo_previous": 35,
    "ar_aging": {
      "current": 12500000,
      "30_days": 4200000,
      "60_days": 1800000,
      "90_days": 650000,
      "120_plus": 320000
    },
    "ap_aging": {
      "current": 8900000,
      "30_days": 3100000,
      "60_days": 980000,
      "90_days": 210000,
      "120_plus": 45000
    },
    "pnl": {
      "revenue": 68500000,
      "cogs": 41100000,
      "gross_margin": 27400000,
      "operating_expenses": 18200000,
      "ebitda": 9200000
    },
    "bank_balances": [
      {"bank": "HDFC", "account": "****1234", "balance": 18500000, "currency": "INR"},
      {"bank": "ICICI", "account": "****5678", "balance": 6200000, "currency": "INR"}
    ],
    "tax_calendar": [
      {"filing": "GSTR-3B", "due_date": "2026-04-20", "status": "pending", "gstin": "29XXXXX1234X1Z5"},
      {"filing": "TDS 26Q", "due_date": "2026-04-30", "status": "not_started"}
    ]
  },
  "updated_at": "2026-04-02T06:15:00Z"
}
```

### CMO KPIs
```
GET /api/v1/kpis/cmo
```
Returns all CMO dashboard KPI data. Requires JWT with CMO or CEO role.

**Query Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `company_id` | uuid | No | Filter by company. Defaults to user's active company. |
| `period` | string | No | Time period: `today`, `this_week`, `this_month`, `this_quarter`. Default: `this_month`. |
| `compare` | boolean | No | Include comparison to previous period. Default: `true`. |

**Response:** `200 OK`
```json
{
  "period": "2026-03",
  "company_id": "uuid",
  "kpis": {
    "cac": {
      "blended": 4200,
      "by_channel": {
        "google_ads": 3800,
        "meta_ads": 5100,
        "linkedin_ads": 7200,
        "organic": 1200
      },
      "previous_blended": 4500
    },
    "mqls": {
      "count": 342,
      "previous": 298,
      "conversion_to_sql_pct": 28.4
    },
    "sqls": {
      "count": 97,
      "previous": 84,
      "conversion_to_opp_pct": 45.2
    },
    "pipeline_value": {
      "total": 28500000,
      "by_stage": {
        "discovery": 8200000,
        "proposal": 10300000,
        "negotiation": 6800000,
        "closed_won": 3200000
      }
    },
    "roas_by_channel": {
      "google_ads": {"spend": 450000, "revenue": 1800000, "roas": 4.0},
      "meta_ads": {"spend": 280000, "revenue": 840000, "roas": 3.0},
      "linkedin_ads": {"spend": 180000, "revenue": 360000, "roas": 2.0}
    },
    "email_performance": {
      "open_rate_pct": 24.3,
      "ctr_pct": 3.8,
      "unsubscribe_pct": 0.12,
      "deliverability_pct": 98.7
    },
    "brand_sentiment": {
      "positive": 68,
      "neutral": 24,
      "negative": 8,
      "trend": "improving"
    },
    "content_top_pages": [
      {"path": "/blog/ai-invoice-processing-india", "views": 12400, "avg_time_sec": 245, "conversions": 18}
    ]
  },
  "updated_at": "2026-04-02T06:30:00Z"
}
```

---

## Insights

The Insights API serves the same numbers as the Insights dashboard, with the same filters, so finance and BI
teams never screen-scrape. Every route needs a signed-in user of the tenant; role and domain scope apply exactly
as in the UI (a CFO's run metrics keep to the finance domain, the audit explorer is for auditors and
administrators). Reads use the `reporting-read` rate-limit class (300 per minute), exports and export jobs
`reporting-export` (30 per minute). Interactive OpenAPI docs are off in production; this section is the contract.

Every metric response carries `definition`, `source`, `data_quality` (`measured`, `estimated`, `seeded`,
`simulated`, `mixed` or `no_data`) and `computed_at`. Missing data is `no_data` with a `hint` saying what to
record; nothing is filled in.

### Catalogue, views and status

| Method and path | Returns |
| --- | --- |
| `GET /api/v1/insights/catalog` | The views and metrics the caller may read, with definitions, units, groupings and filters |
| `GET /api/v1/insights/views/{view}` | A landing view: its tiles, charts and needs-you list for the period |
| `GET /api/v1/insights/status` | Whether Insights is on for the tenant, the caller's views, and `late_data` when yesterday's rollup is missing |

### One metric

```
GET /api/v1/insights/metrics/{metric_key}
    ?from=2026-10-01&to=2026-10-31        tenant-local days (default: the last 30 days)
    &granularity=day|week|month
    &compare=previous|none                previous period of the same length (default previous)
    &company_id=<uuid>                    one of the tenant's companies
    &group_by=agent                       one dimension the metric offers
    &group_by=agent&group_by=status       run metrics: two dimensions (group_by[]=... also accepted)
    &filter[domain]=finance,hr            run metrics: limit a run dimension to these values
```

Run metrics (`runs.volume`, `runs.success_rate`, `runs.straight_through_rate`, `runs.latency`) take `filter[...]`
on `agent`, `agent_type`, `domain`, `entrypoint`, `task_type`, `environment` and `status`, and two `group_by`
dimensions at once; their grouped `rows` then carry `groups` (each dimension's raw value) beside the display
`group`. A filter never widens the caller's scope: a CFO asking for `filter[domain]=hr` gets `no_data`.

Refusals are 422 with `{"error", "message"}`: `group_by_not_allowed`, `filter_not_allowed`, `invalid_filter`,
`invalid_period`, `invalid_company_id`. A metric outside the caller's views is 403 `insights_view_forbidden`.

`GET /api/v1/insights/metrics/{metric_key}/export?format=csv|xlsx|json` takes the same parameters and returns the
file (at most 50,000 rows; above that, 413 with `background: true`: ask for a background export). XLSX files
carry a Filters sheet and a Definitions sheet. Personal data is masked by the tenant's masking setting;
`include_pii=true` (administrators and auditors) asks for raw values and is recorded. Every export writes a signed
`insights.export` audit row (who, what, filters, row count, format).

### Explorers and run evidence

| Method and path | Returns |
| --- | --- |
| `GET /api/v1/insights/explorers` | The explorers the caller may open, with their columns, filters and sorts |
| `GET /api/v1/insights/explore/{key}` | One page: `filter[column]=a,b`, `sort`, `order=asc\|desc`, `page`, `page_size` (at most 200), plus `from`, `to`, `company_id` |
| `GET /api/v1/insights/explore/{key}/export?format=csv\|xlsx\|json` | Every filtered row (at most 50,000), audited as above |
| `GET /api/v1/insights/runs/{fact_id}?at=<started_at>` | One run's evidence: trace waterfall, the first failure, model gateway records, approval, audit rows |
| `GET /api/v1/insights/runs/{fact_id}/bundle?at=<started_at>` | The run evidence as canonical JSON; `X-Content-SHA256` is its SHA-256 |

Explorer keys: `agents`, `runs`, `workflows`, `approvals`, `cost`, `value`, `quality`, `connectors`, `audit`. A
run of another tenant, or outside the caller's domains, is 404.

### Entity pages and search

| Method and path | Returns |
| --- | --- |
| `GET /api/v1/insights/entities/{kind}/{id}` | `kind` is `agent`, `workflow`, `connector`, `company`, `user` or `cost_centre`: `title`, `facts`, `cards` (metrics scoped to the entity for `from`/`to`), `timeline` (audit log), `links` |
| `GET /api/v1/insights/search?q=` | Entities the caller may open whose name matches `q` (at least two characters), and a run when `q` is its id |

Who may open each kind: agents (administrators, CxO roles, developers, domain leads, analysts and auditors, within
their domains), workflows and connectors (administrators and the COO), companies (administrators, CFO, COO,
auditor), people (administrators and auditors), cost centres (administrators and the CFO). Another kind is 403; an
entity of another tenant or outside the caller's domains is 404.

### Saved views and what changed

| Method and path | Purpose |
| --- | --- |
| `GET /api/v1/insights/saved-views?view_key=` | The caller's saved views and the shared ones, on views the caller may open |
| `POST /api/v1/insights/saved-views` | `{"view_key", "name", "filters", "shared"}`; `view_key` is a landing view or `explore:<explorer>`; 409 when the name is taken |
| `PATCH /api/v1/insights/saved-views/{id}` | The owner renames, refilters, shares or unshares it |
| `DELETE /api/v1/insights/saved-views/{id}` | The owner, or an administrator for a shared view |
| `GET /api/v1/insights/changes` | Counts since the caller's last visit (7 days on a first visit, 30 at most), each with a link |
| `POST /api/v1/insights/changes/seen` | Records the visit |

### Background exports, packs and sign-off

| Method and path | Purpose |
| --- | --- |
| `POST /api/v1/insights/exports` | Ask for a file: `{"kind", "format", "params", "include_pii"}`; 202 with the job |
| `GET /api/v1/insights/exports` | The caller's files (and files shared with them by a scheduled report), newest first |
| `GET /api/v1/insights/exports/{id}` | One job's status, row count, verification status and signature |
| `GET /api/v1/insights/exports/{id}/download` | The file, streamed through the API (no signed URL); audited |
| `POST /api/v1/insights/exports/{id}/sign` | An auditor or administrator signs a ready evidence pack once: `{"statement"}` |

Kinds: `metric` (params as the metric route: `key`, `from`, `to`, `granularity`, `group_by` as a list,
`filter` as an object), `explorer` (`key`, `query`), `run_bundle`, `view_pdf` (`view`), `view_pptx` (`view`,
format `pptx`: the view as a PowerPoint deck), `finance_pack`
(administrators and the CFO), `partner_pack` (administrators and the CFO: one PDF per client company and an XLSX rollup) and `evidence_pack` (administrators and auditors, at most 366 days). Files are kept
7 days; at most 500,000 rows per file. Someone else's file, or another tenant's, is 404. Metric and explorer
files are `csv`, `xlsx`, `json` or `parquet` (typed columns; the definitions and filters in the file's key-value
metadata as `insights.*` and `insights.filters`); the inline metric and explorer exports take the same formats.

### Value, alerts and BI access

| Method and path | Purpose |
| --- | --- |
| `GET /api/v1/insights/value` | Baselines, hourly rates, the ROI floor and the period's money-saved estimate (administrators and the CFO) |
| `POST /api/v1/insights/value/baselines`, `/rates`, `/confirm`; `PUT /settings` | Administrators maintain and confirm the money-saved assumptions (audited) |
| `GET /api/v1/insights/alerts?state=open\|acked` | The caller's alerts; `POST /api/v1/insights/alerts/{id}/ack` acknowledges one |
| `GET`, `POST /api/v1/insights/bi-access`; `DELETE /api/v1/insights/bi-access/{role_name}` | Per-tenant read-only BI database logins over the `insights_*` views (administrators) |

### Benchmarks

| Method and path | Purpose |
| --- | --- |
| `GET /api/v1/insights/benchmarks` | The organisation's figures for the last 30 complete days against the 25th, 50th and 75th percentiles of the opted-in cohorts it belongs to (`all`, `plan:<plan>`), each with its position; or, while it has not opted in, why there are none (administrators, the CFO and the COO) |
| `PUT /api/v1/insights/benchmarks/opt-in` | `{"opt_in": true\|false}`; an active human administrator; audited (`insights.benchmarks.opt_in`, `insights.benchmarks.opt_out`) |

Benchmarks are run success rate, cost per run (USD), approvals per 100 runs and average run time, over production
runs that were measured (never demo data). A tenant counts from 100 runs in the window; a cohort is published from
20 tenants. Both floors are enforced by the database function `public.insights_benchmark_cohorts` (migration
v6z117), which returns percentiles only; the published table holds no tenant id. Figures are recomputed nightly at
04:10 UTC.

### Budgets

| Method and path | Purpose |
| --- | --- |
| `GET /api/v1/insights/budgets?company_id=` | The organisation's budgets (one company's with `company_id`), each with this period's ledger spend, percent used and state; administrators, the CFO and auditors |
| `POST /api/v1/insights/budgets` | `{"name", "period", "threshold_usd", "warn_at_percent", "company_id", "cost_center_id", "notify_channels"}`; administrators and the CFO, signed in (not an API key); 409 when the name is taken |
| `PATCH /api/v1/insights/budgets/{id}` | Change any of those fields; a new limit, period or scope may warn again this period |
| `DELETE /api/v1/insights/budgets/{id}` | Delete it; the signed `insights.budget.deleted` audit row keeps its values |

`period` is `daily`, `weekly` or `monthly` (UTC); `threshold_usd` is more than 0 and at most 10,000,000;
`warn_at_percent` is 1 to 100 (default 80); a company or cost centre must be the organisation's own. The only
channel is `email` (the company's alert address, else the first administrator); `slack` and `webhook` are
refused. Every change writes a signed `insights.budget.created|updated|deleted` audit row with the values before
and after. Breaches raise the `cost.budget` alert, and a tenant-wide monthly budget the month's forecast is above
raises `cost.forecast_over_budget`.

Scopes: every Insights role holds `insights:read`, and every one except the auditor `insights:write`. Route
enforcement asks for `insights:write` on Insights changes (acknowledging an alert, budgets) and only
`insights:read` on the `insights_personal` actions that change no organisation state (background exports, saved
views, the last visit, signing an evidence pack). BI logins and the money-saved changes are the `insights_admin`
family, whose writes need `agenticorg:admin` at the route as well. Each handler then decides who may act.

## NL Query (Chat)

### Submit Query
```
POST /api/v1/chat/query
```
Submit a natural language question. The system routes it to the appropriate agent(s), executes the query, and returns the answer with agent attribution.

**Request Body:**
```json
{
  "query": "What's my cash position?",
  "company_id": "uuid",
  "context": {
    "page": "/dashboard/cfo",
    "filters": {}
  }
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `query` | string | Yes | Natural language question |
| `company_id` | uuid | No | Company context for multi-company setups |
| `context` | object | No | Page context and active filters for better routing |

**Response:** `200 OK`
```json
{
  "query_id": "uuid",
  "query": "What's my cash position?",
  "answer": "Your current cash position across all connected accounts is Rs 2,47,00,000. HDFC: Rs 1,85,00,000, ICICI: Rs 62,00,000. Cash runway at current burn rate: 14.2 months.",
  "agents_used": [
    {"agent_id": "treasury-001", "agent_name": "Treasury Agent", "confidence": 0.96}
  ],
  "data": {
    "total_cash": 24700000,
    "accounts": [
      {"bank": "HDFC", "balance": 18500000},
      {"bank": "ICICI", "balance": 6200000}
    ]
  },
  "timestamp": "2026-04-02T10:30:00Z"
}
```

**Error Responses:**
| Status | Detail |
|--------|--------|
| 400 | Query is empty or exceeds 1000 characters |
| 403 | User does not have access to the requested data domain |
| 429 | Rate limit exceeded (default: 30 queries/minute) |

### Chat History
```
GET /api/v1/chat/history
```
Returns the chat history for the current user. Paginated.

**Query Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `limit` | integer | No | Number of entries to return. Default: 50. Max: 200. |
| `offset` | integer | No | Pagination offset. Default: 0. |
| `company_id` | uuid | No | Filter by company. |

**Response:** `200 OK`
```json
{
  "total": 142,
  "limit": 50,
  "offset": 0,
  "history": [
    {
      "query_id": "uuid",
      "query": "What's my cash position?",
      "answer": "Your current cash position across all connected accounts is Rs 2,47,00,000...",
      "agents_used": [{"agent_id": "treasury-001", "agent_name": "Treasury Agent"}],
      "timestamp": "2026-04-02T10:30:00Z"
    }
  ]
}
```

---

## Companies (Multi-Company)

### List Companies
```
GET /api/v1/companies
```
Returns all companies the current user has access to. Used for the company switcher UI.

**Response:** `200 OK`
```json
{
  "companies": [
    {
      "id": "uuid",
      "name": "Acme Corp Pvt Ltd",
      "gstin": "29XXXXX1234X1Z5",
      "pan": "XXXXX1234X",
      "is_active": true,
      "role": "cfo",
      "agent_count": 10,
      "connector_count": 8,
      "created_at": "2026-01-15T08:00:00Z"
    },
    {
      "id": "uuid",
      "name": "Beta Industries Ltd",
      "gstin": "27XXXXX5678X1Z3",
      "pan": "XXXXX5678X",
      "is_active": true,
      "role": "auditor",
      "agent_count": 6,
      "connector_count": 5,
      "created_at": "2026-02-20T10:00:00Z"
    }
  ],
  "count": 2,
  "active_company_id": "uuid"
}
```

### Create Company
```
POST /api/v1/companies
```
Creates a new company entity. Admin-only.

**Request Body:**
```json
{
  "name": "NewCo Pvt Ltd",
  "gstin": "29XXXXX9012X1Z7",
  "pan": "XXXXX9012X",
  "address": "123 MG Road, Bengaluru, KA 560001",
  "primary_contact_email": "finance@newco.com",
  "financial_year_start": "04-01"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | Yes | Company legal name |
| `gstin` | string | No | GSTIN (15-character format) |
| `pan` | string | No | PAN (10-character format) |
| `address` | string | No | Registered address |
| `primary_contact_email` | string | No | Primary contact email |
| `financial_year_start` | string | No | Financial year start date (MM-DD). Default: `04-01` (Indian FY). |

**Response:** `201 Created`
```json
{
  "id": "uuid",
  "name": "NewCo Pvt Ltd",
  "gstin": "29XXXXX9012X1Z7",
  "is_active": true,
  "created_at": "2026-04-02T10:00:00Z"
}
```

**Error Responses:**
| Status | Detail |
|--------|--------|
| 400 | Invalid GSTIN or PAN format |
| 409 | Company with this GSTIN already exists |

### Update Company
```
PATCH /api/v1/companies/{id}
```
Update company details. Admin-only.

**Request Body:** (partial update — include only fields to change)
```json
{
  "name": "NewCo Technologies Pvt Ltd",
  "address": "456 Brigade Road, Bengaluru, KA 560025"
}
```

**Response:** `200 OK` — Returns the updated company object.

**Error Responses:**
| Status | Detail |
|--------|--------|
| 404 | Company not found |
| 409 | GSTIN conflict with existing company |

---

## Report Schedules

### List Scheduled Reports
```
GET /api/v1/report-schedules
```
Returns all scheduled reports for the current company.

**Query Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `company_id` | uuid | No | Filter by company. Defaults to active company. |
| `status` | string | No | Filter by status: `active`, `paused`, `all`. Default: `all`. |

**Response:** `200 OK`
```json
{
  "schedules": [
    {
      "id": "uuid",
      "name": "Daily Cash Report",
      "report_type": "cash_position",
      "schedule_cron": "0 6 * * 1-5",
      "schedule_human": "Weekdays at 6:00 AM",
      "output_format": "pdf",
      "delivery_channels": [
        {"type": "email", "target": "cfo@company.com"},
        {"type": "slack", "target": "#finance"}
      ],
      "status": "active",
      "last_run_at": "2026-04-01T06:00:00Z",
      "last_run_status": "delivered",
      "next_run_at": "2026-04-02T06:00:00Z",
      "created_at": "2026-03-15T10:00:00Z"
    }
  ],
  "count": 3
}
```

### Create Scheduled Report
```
POST /api/v1/report-schedules
```
Creates a new scheduled report.

**Request Body:**
```json
{
  "name": "Weekly P&L Report",
  "report_type": "pnl_summary",
  "schedule_cron": "0 8 * * 1",
  "output_format": "excel",
  "delivery_channels": [
    {"type": "email", "target": "cfo@company.com"},
    {"type": "email", "target": "ceo@company.com"},
    {"type": "slack", "target": "#finance"}
  ],
  "parameters": {
    "include_budget_variance": true,
    "include_department_breakdown": true,
    "comparison_period": "previous_month"
  },
  "company_id": "uuid"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | Yes | Human-readable schedule name |
| `report_type` | string | Yes | Report type: `cash_position`, `pnl_summary`, `close_package`, `ar_aging`, `ap_aging`, `tax_calendar`, `marketing_weekly`, `ad_performance`, `marketing_roi` |
| `schedule_cron` | string | Yes | 5-field cron expression (minute hour day month weekday) |
| `output_format` | string | Yes | `pdf` or `excel` |
| `delivery_channels` | array | Yes | Array of delivery targets (email, slack, whatsapp) |
| `parameters` | object | No | Report-specific parameters |
| `company_id` | uuid | No | Company context. Defaults to active company. |

**Response:** `201 Created`
```json
{
  "id": "uuid",
  "name": "Weekly P&L Report",
  "schedule_cron": "0 8 * * 1",
  "schedule_human": "Mondays at 8:00 AM",
  "status": "active",
  "next_run_at": "2026-04-07T08:00:00Z",
  "created_at": "2026-04-02T10:00:00Z"
}
```

**Error Responses:**
| Status | Detail |
|--------|--------|
| 400 | Invalid cron expression |
| 400 | Invalid report_type |
| 400 | At least one delivery channel is required |

### Update Scheduled Report
```
PATCH /api/v1/report-schedules/{id}
```
Update a scheduled report. Supports partial updates. Use this to toggle status (active/paused), change schedule, or modify delivery channels.

**Request Body:** (partial update — include only fields to change)
```json
{
  "status": "paused"
}
```

Or to update the schedule and delivery:
```json
{
  "schedule_cron": "0 9 * * 1",
  "delivery_channels": [
    {"type": "email", "target": "cfo@company.com"},
    {"type": "whatsapp", "target": "+919876543210"}
  ]
}
```

**Response:** `200 OK` — Returns the updated schedule object.

**Error Responses:**
| Status | Detail |
|--------|--------|
| 404 | Schedule not found |
| 400 | Invalid cron expression |

### Run Report Now
```
POST /api/v1/report-schedules/{id}/run-now
```
Triggers an immediate run of a scheduled report, regardless of its cron schedule. Useful for testing or ad-hoc report generation.

**Request Body:** (optional)
```json
{
  "delivery_override": [
    {"type": "email", "target": "me@company.com"}
  ]
}
```

**Response:** `202 Accepted`
```json
{
  "run_id": "uuid",
  "schedule_id": "uuid",
  "status": "generating",
  "estimated_completion_seconds": 30,
  "message": "Report generation started. You will receive it at the configured delivery channels."
}
```

**Error Responses:**
| Status | Detail |
|--------|--------|
| 404 | Schedule not found |
| 409 | A run is already in progress for this schedule |
| 429 | Rate limit: maximum 5 ad-hoc runs per hour per schedule |

### Delete Scheduled Report
```
DELETE /api/v1/report-schedules/{id}
```
Permanently deletes a scheduled report. This cancels all future runs. Historical run data is retained in the audit log.

**Response:** `200 OK`
```json
{
  "status": "deleted",
  "schedule_id": "uuid",
  "message": "Schedule deleted. Historical run data is retained in the audit log."
}
```

**Error Responses:**
| Status | Detail |
|--------|--------|
| 404 | Schedule not found |

---

## Workflows

### Create Workflow
```
POST /api/v1/workflows
```

**Request Body (YAML-based definition):**
```json
{
  "name": "invoice-processing-v2",
  "version": "2.0",
  "trigger_type": "email_received",
  "trigger_config": {"filter": {"subject_contains": ["invoice", "bill"]}},
  "timeout_hours": 48,
  "definition": {
    "steps": [
      {"id": "extract", "type": "agent", "agent": "ap-processor", "action": "extract_invoice"},
      {"id": "validate", "type": "parallel", "wait_for": "all", "steps": ["validate_gstin", "check_duplicate"]},
      {"id": "match", "type": "agent", "agent": "ap-processor", "action": "three_way_match", "depends_on": ["validate"]},
      {"id": "gate", "type": "condition", "condition": "match.output.total > 500000", "true_path": "hitl", "false_path": "post"},
      {"id": "hitl", "type": "human_in_loop", "assignee_role": "cfo", "timeout_hours": 4},
      {"id": "post", "type": "agent", "agent": "ap-processor", "action": "post_journal_entry", "depends_on": ["gate"]}
    ]
  }
}
```

### Workflow Execution Example

The above invoice processing workflow executes as:

```mermaid
flowchart TD
    Trigger["Email Received<br/><i>subject contains 'invoice'</i>"] --> Extract["extract<br/><b>AP Processor</b><br/><i>extract_invoice</i>"]

    Extract --> Validate["validate<br/><b>parallel</b>"]

    subgraph Parallel["Parallel Validation"]
        GSTIN["validate_gstin"]
        Dedup["check_duplicate"]
    end

    Validate --> GSTIN
    Validate --> Dedup
    GSTIN --> Match
    Dedup --> Match

    Match["match<br/><b>AP Processor</b><br/><i>three_way_match</i>"] --> Gate{"gate<br/><i>total > 5L?</i>"}

    Gate -->|"Yes (> 5L INR)"| HITL["hitl<br/><b>CFO Approval</b><br/><i>4hr timeout</i>"]
    Gate -->|"No (<= 5L INR)"| Post

    HITL -->|approved| Post["post<br/><b>AP Processor</b><br/><i>post_journal_entry</i>"]
    HITL -->|rejected| Rejected["Workflow Rejected"]

    Post --> Done["Workflow Complete"]

    style Trigger fill:#e8eaf6,stroke:#283593
    style Extract fill:#f1f8e9,stroke:#33691e
    style Validate fill:#fff3e0,stroke:#e65100
    style Gate fill:#fff3e0,stroke:#e65100
    style HITL fill:#fce4ec,stroke:#c62828
    style Post fill:#f1f8e9,stroke:#33691e
    style Done fill:#e0f2f1,stroke:#00695c
    style Rejected fill:#fce4ec,stroke:#c62828
```

### Trigger Workflow Run
```
POST /api/v1/workflows/{id}/run
```

### Get Run Details
```
GET /api/v1/workflows/runs/{run_id}
```

---

## HITL Approvals

### Approval Flow

```mermaid
sequenceDiagram
    autonumber
    participant Agent
    participant NEXUS as NEXUS Orchestrator
    participant DB as HITL Queue (DB)
    participant WS as WebSocket Feed
    participant Human as Human Reviewer
    participant API as API Gateway

    Agent-->>NEXUS: TaskResult (low confidence)
    NEXUS->>NEXUS: Evaluate HITL condition
    NEXUS->>DB: Insert HITL item<br/>(assignee_role, context, deadline)
    NEXUS->>WS: Broadcast notification

    WS-->>Human: Real-time alert

    Human->>API: GET /approvals<br/>(list pending items)
    API-->>Human: HITL items with full context

    Human->>API: POST /approvals/{id}/decide
    Note right of Human: decision: approve/reject<br/>+ notes

    API->>DB: Update HITL item
    API->>NEXUS: Resume workflow
    NEXUS->>Agent: Continue / abort
```

### List Pending Approvals
```
GET /api/v1/approvals
```

### Submit Decision
```
POST /api/v1/approvals/{id}/decide
```
```json
{
  "decision": "approve",
  "notes": "Scope change email confirmed, approving amended PO."
}
```
Under an approval policy a decision can get `409` and leave the item pending: a
reviewer voting twice, a policy changed mid-approval, or - with the operator
flag `approvals.unevaluable_condition` in `deny` mode - a step condition that
cannot be evaluated for the item (`detail.reason_code`
`approval_condition_unevaluable`; a `reject` is still taken and closes the
item). See [Approval policies](approval-policies.md).

---

## Compliance

### DSAR Access Request
```
POST /api/v1/dsar/access
```
```json
{"subject_email": "user@example.com", "request_type": "access"}
```

### DSAR Erasure Request
```
POST /api/v1/dsar/erase
```
Runs inline and returns the persisted request. The subject's user record is
anonymised and their feedback pseudonymised. Audit log rows are append-only,
so they are kept unchanged and counted:
```json
{
  "status": "completed",
  "result": {
    "pseudonym": "erased:3f1c9a0b7d2e4c58",
    "users_anonymised": 1,
    "agent_feedback_pseudonymised": 0,
    "audit_log_retained": 12,
    "audit_log_retention_basis": "GDPR Art. 17(3)(b): retained for compliance with a legal obligation"
  }
}
```

### Evidence Package
```
GET /api/v1/compliance/evidence-package
```
Returns SOC2 Type II evidence package with 6 sections.

### Compliance Flow

```mermaid
flowchart TD
    subgraph DSAR["DSAR Request Types"]
        Access["POST /dsar/access<br/><i>data access</i>"]
        Erase["POST /dsar/erase<br/><i>right to erasure</i>"]
        Export["POST /dsar/export<br/><i>data portability</i>"]
    end

    Access --> Scan["Scan all 18 tables<br/><i>for subject data</i>"]
    Erase --> Scan
    Export --> Scan

    Scan --> Report["Generate Report"]
    Report --> Audit_Entry["Audit Log Entry<br/><i>HMAC signed</i>"]

    subgraph Evidence["Evidence Package"]
        EP["GET /compliance/evidence-package"]
        EP --> S1["Access Controls"]
        EP --> S2["Audit Trail Integrity"]
        EP --> S3["Encryption at Rest"]
        EP --> S4["PII Masking Coverage"]
        EP --> S5["Tenant Isolation Proof"]
        EP --> S6["Incident Response Log"]
    end

    style DSAR fill:#f3e5f5,stroke:#6a1b9a
    style Evidence fill:#e0f2f1,stroke:#00695c
```

---

## Error Responses

All errors use the standard envelope:
```json
{
  "error": {
    "code": "E1007",
    "name": "TOOL_SCOPE_DENIED",
    "message": "Agent ap-processor-001 lacks scope tool:okta:write:provision_user",
    "severity": "critical",
    "retryable": false,
    "escalate": true,
    "context": {"agent_id": "ap-processor-001", "workflow_run_id": "wfr_abc123"}
  }
}
```

### Error Code Ranges

```mermaid
graph LR
    subgraph "E1xxx: Auth & Access"
        E1001["E1001 AUTH_FAILED"]
        E1007["E1007 TOOL_SCOPE_DENIED"]
    end

    subgraph "E2xxx: Validation"
        E2001["E2001 INVALID_INPUT"]
        E2010["E2010 SCHEMA_MISMATCH"]
    end

    subgraph "E3xxx: Agent Errors"
        E3001["E3001 AGENT_TIMEOUT"]
        E3010["E3010 HALLUCINATION_DETECTED"]
    end

    subgraph "E4xxx: Connector Errors"
        E4001["E4001 CONNECTOR_TIMEOUT"]
        E4005["E4005 CIRCUIT_OPEN"]
    end

    subgraph "E5xxx: System Errors"
        E5001["E5001 INTERNAL_ERROR"]
        E5005["E5005 DB_UNREACHABLE"]
    end

    style E1001 fill:#fce4ec,stroke:#c62828
    style E1007 fill:#fce4ec,stroke:#c62828
    style E2001 fill:#fff3e0,stroke:#e65100
    style E2010 fill:#fff3e0,stroke:#e65100
    style E3001 fill:#e8eaf6,stroke:#283593
    style E3010 fill:#e8eaf6,stroke:#283593
    style E4001 fill:#f3e5f5,stroke:#6a1b9a
    style E4005 fill:#f3e5f5,stroke:#6a1b9a
    style E5001 fill:#e0f2f1,stroke:#00695c
    style E5005 fill:#e0f2f1,stroke:#00695c
```

---

## WebSocket

### Live Activity Feed
```
WS /api/v1/ws/feed/{tenant_id}
GET /api/v1/feed/events?after={sequence}&limit={limit}
```
Internal tenant-scoped delivery and catch-up contract. A browser session cookie
or authorized bearer credential is required; a query-string token is rejected.
The server checks tenant binding at the handshake and periodically revalidates
an established credential. Revoked access closes with a policy code; a
temporary auth-store outage closes with a retryable code. The catch-up endpoint
returns persisted records after a sequence number for the authenticated tenant.

**Current integration limit:** no production operational writer calls the feed
publisher. The Dashboard Recent Activity and Observatory read `/audit`; they
are not subscribers to this WebSocket. Do not describe the feed as an active
agent/workflow/HITL stream until a post-commit publisher and durable recovery
path are implemented and tested. A heartbeat proves the socket is connected,
not that any business event has been published.

```mermaid
sequenceDiagram
    participant UI as Browser UI
    participant WS as WebSocket Server
    participant Auth as Auth state
    participant Store as Tenant feed store

    UI->>WS: Connect /ws/feed/{tenant_id}<br/>(cookie or bearer)
    WS->>Auth: Validate credential and tenant
    WS-->>UI: Heartbeat
    loop While connected
        WS->>Auth: Periodic credential recheck
    end
    UI->>Store: GET /feed/events?after=last_sequence
    Store-->>UI: Persisted items for the same tenant
```

---

## Email Webhooks (Tier 1)

### SendGrid Webhook
```
POST /api/v1/webhooks/email/sendgrid
```
Receives SendGrid event webhooks (open, click, bounce, unsubscribe). Events are stored and linked to drip sequences for behavior-triggered progression.

**Request Body:** (SendGrid event batch format)
```json
[
  {
    "email": "lead@company.com",
    "event": "open",
    "timestamp": 1712000000,
    "sg_message_id": "abc123"
  }
]
```

**Response:** `200 OK`

### Mailchimp Webhook
```
POST /api/v1/webhooks/email/mailchimp
```
Receives Mailchimp webhook events (subscribe, unsubscribe, campaign open, click).

### MoEngage Webhook
```
POST /api/v1/webhooks/email/moengage
```
Receives MoEngage engagement events (email open, click, push delivered).

### Per-tenant email webhook URLs
```
POST /api/v1/webhooks/email/{provider}/{tenant_id}/{path_token}
GET  /api/v1/email-webhook-inbox
```
The three URLs above are shared by every tenant and take the tenant from the payload (a SendGrid
`tenant:<id>` category or `tenant_id` custom arg, a Mailchimp or MoEngage `tenant_id` field). Each
tenant also has its own URL per provider (`sendgrid`, `mailchimp`, `moengage`), whose path token
binds the tenant; the provider signature is verified as on the shared URL. On a tenant's URL an event
whose payload names a different tenant is refused - not stored, resumes no workflow wait - and
counted in the response:

```json
{"status": "ok", "processed": 3, "refused": 1}
```

(Mailchimp and MoEngage answer their usual body plus `"refused": 0` or `1`.) A wrong path answers
`404`, a signature that does not verify `403`.

`GET /api/v1/email-webhook-inbox` returns the calling tenant's three paths
(`{"inboxes": [{"provider": "sendgrid", "path": "..."}, ...]}`) to an active human tenant
administrator; an API key or agent token is refused with `403`.

With `AGENTICORG_WEBHOOKS_TENANT_BOUND_PATHS=1` the shared URLs answer `409` to any delivery with an
event that names a tenant, and store nothing from it; events that name no tenant are processed as
before. Off (the default) they behave as before. Moving providers to the per-tenant URLs:
[Email webhooks: per-tenant URLs](RUNBOOKS.md#email-webhooks-per-tenant-urls).

---

## Push Notifications (Tier 1)

### Subscribe to Push
```
POST /api/v1/push/subscribe
```
Registers a browser push subscription for the current user. Uses VAPID protocol.

**Request Body:**
```json
{
  "subscription": {
    "endpoint": "https://fcm.googleapis.com/fcm/send/...",
    "keys": {
      "p256dh": "...",
      "auth": "..."
    }
  }
}
```

**Response:** `201 Created`

### Unsubscribe from Push
```
POST /api/v1/push/unsubscribe
```
Removes the push subscription for the current user.

**Response:** `200 OK`

### Get VAPID Key
```
GET /api/v1/push/vapid-key
```
Returns the server's VAPID public key for push subscription.

**Response:** `200 OK`
```json
{
  "vapid_public_key": "BN..."
}
```

### Test Push
```
POST /api/v1/push/test
```
Sends a test push notification to the current user's registered subscription. Requires an active subscription.

**Response:** `200 OK`

---

## ABM — Account-Based Marketing (Tier 1)

### List Target Accounts
```
GET /api/v1/abm/accounts
```
Returns all target accounts with intent scores.

**Query Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `tier` | string | No | Filter by tier: `tier_1`, `tier_2`, `tier_3` |
| `min_intent` | number | No | Minimum blended intent score (0-100) |
| `limit` | integer | No | Default: 50 |
| `offset` | integer | No | Default: 0 |

**Response:** `200 OK`
```json
{
  "accounts": [
    {
      "id": "uuid",
      "company": "Acme Corp",
      "domain": "acme.com",
      "tier": "tier_1",
      "intent_score": 78,
      "intent_sources": {
        "bombora": 82,
        "g2": 75,
        "trustradius": 72
      },
      "last_updated": "2026-04-02T10:00:00Z"
    }
  ],
  "count": 42
}
```

### Add Target Account
```
POST /api/v1/abm/accounts
```
Adds a single target account.

**Request Body:**
```json
{
  "company": "Beta Industries",
  "domain": "beta.com",
  "tier": "tier_2"
}
```

**Response:** `201 Created`

### Bulk Upload Accounts
```
POST /api/v1/abm/accounts/upload
```
Upload a CSV of target accounts. Columns: `company`, `domain`, `tier`.

**Request:** `multipart/form-data` with `file` field containing the CSV.

**Response:** `200 OK`
```json
{
  "imported": 150,
  "duplicates_skipped": 3,
  "errors": 0
}
```

### Get Account Intent
```
GET /api/v1/abm/accounts/{id}/intent
```
Returns detailed intent data for a specific account with per-source breakdown.

**Response:** `200 OK`
```json
{
  "account_id": "uuid",
  "company": "Acme Corp",
  "blended_score": 78,
  "weights": {"bombora": 0.4, "g2": 0.3, "trustradius": 0.3},
  "sources": {
    "bombora": {"score": 82, "topics": ["AI automation", "enterprise software"], "surge": true},
    "g2": {"score": 75, "categories": ["AI agents", "workflow automation"], "comparison_active": true},
    "trustradius": {"score": 72, "reviews_viewed": 5, "last_activity": "2026-04-01"}
  },
  "trend": "rising",
  "last_updated": "2026-04-02T10:00:00Z"
}
```

### Launch Campaign for Account
```
POST /api/v1/abm/accounts/{id}/campaign
```
Launches a personalized outreach campaign for the specified account.

**Request Body:**
```json
{
  "template": "abm_campaign",
  "channels": ["email", "linkedin"],
  "message_variant": "high_intent"
}
```

**Response:** `202 Accepted`
```json
{
  "campaign_id": "uuid",
  "account_id": "uuid",
  "status": "launching",
  "channels": ["email", "linkedin"]
}
```

### ABM Dashboard Summary
```
GET /api/v1/abm/dashboard
```
Returns summary data for the ABM dashboard — total accounts, tier breakdown, average intent, top accounts.

**Response:** `200 OK`
```json
{
  "total_accounts": 150,
  "by_tier": {"tier_1": 25, "tier_2": 60, "tier_3": 65},
  "avg_intent_score": 52,
  "top_accounts": [
    {"company": "Acme Corp", "intent_score": 92, "tier": "tier_1"},
    {"company": "Beta Industries", "intent_score": 87, "tier": "tier_1"}
  ],
  "intent_distribution": {"high": 30, "medium": 55, "low": 65},
  "updated_at": "2026-04-02T10:00:00Z"
}
```

---

## CA Firms API

Endpoints for the CA Firms paid add-on. All endpoints require JWT authentication and are scoped to the current tenant.

### Filing Approvals

#### List Filing Approvals
```
GET /api/v1/companies/{id}/approvals
```
Returns all filing approvals for a company. Filterable by status.

**Query Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `status` | string | No | Filter: `pending`, `approved`, `rejected`, `all`. Default: `all` |
| `filing_type` | string | No | Filter: `gstr1`, `gstr3b`, `tds_26q`, `tds_24q` |
| `limit` | integer | No | Default: 50 |
| `offset` | integer | No | Default: 0 |

**Response:** `200 OK`
```json
{
  "approvals": [
    {
      "id": "uuid",
      "company_id": "uuid",
      "filing_type": "gstr3b",
      "period": "2026-03",
      "status": "pending",
      "auto_approved": false,
      "created_by_agent": "gst-filing-agent",
      "created_at": "2026-04-05T10:00:00Z",
      "decided_at": null,
      "decided_by": null,
      "reject_reason": null
    }
  ],
  "count": 12
}
```

#### Create Filing Approval
```
POST /api/v1/companies/{id}/approvals
```
Creates a filing approval request. If the company has `gst_auto_file=True`, the approval is auto-approved immediately.

**Request Body:**
```json
{
  "filing_type": "gstr3b",
  "period": "2026-03",
  "payload": {
    "total_liability": 142000,
    "itc_claimed": 98000,
    "net_payable": 44000
  }
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `filing_type` | string | Yes | One of: `gstr1`, `gstr3b`, `tds_26q`, `tds_24q` |
| `period` | string | Yes | Filing period (YYYY-MM or YYYY-QN) |
| `payload` | object | No | Filing summary data for review |

**Response:** `201 Created`
```json
{
  "id": "uuid",
  "status": "pending",
  "auto_approved": false
}
```

#### Partner Self-Approve
```
POST /api/v1/companies/{id}/approvals/{aid}/approve
```
Partner approves a pending filing. Only the tenant owner (CA partner) can approve.

**Request Body:** (optional)
```json
{
  "notes": "Verified ITC reconciliation. Approved."
}
```

**Response:** `200 OK`
```json
{
  "id": "uuid",
  "status": "approved",
  "decided_by": "partner@cafirm.com",
  "decided_at": "2026-04-06T14:30:00Z"
}
```

**Error Responses:**
| Status | Detail |
|--------|--------|
| 404 | Approval not found |
| 409 | Approval already decided |

#### Reject Filing
```
POST /api/v1/companies/{id}/approvals/{aid}/reject
```
Rejects a pending filing with a reason.

**Request Body:**
```json
{
  "reason": "ITC mismatch with GSTR-2A. Needs reconciliation."
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `reason` | string | Yes | Reason for rejection |

**Response:** `200 OK`
```json
{
  "id": "uuid",
  "status": "rejected",
  "reject_reason": "ITC mismatch with GSTR-2A. Needs reconciliation.",
  "decided_by": "partner@cafirm.com",
  "decided_at": "2026-04-06T14:30:00Z"
}
```

#### Bulk Approve Filings
```
POST /api/v1/companies/bulk-approve
```
Approve multiple filings across companies in one call.

**Request Body:**
```json
{
  "approval_ids": ["uuid-1", "uuid-2", "uuid-3"],
  "notes": "Batch approved after quarterly review."
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `approval_ids` | array | Yes | List of approval UUIDs to approve |
| `notes` | string | No | Notes applied to all approvals |

**Response:** `200 OK`
```json
{
  "approved": 3,
  "failed": 0,
  "results": [
    {"id": "uuid-1", "status": "approved"},
    {"id": "uuid-2", "status": "approved"},
    {"id": "uuid-3", "status": "approved"}
  ]
}
```

---

### GSTN Credentials

#### List Credentials
```
GET /api/v1/companies/{id}/credentials
```
Returns stored GSTN credentials for a company. Passwords are never returned in responses.

**Response:** `200 OK`
```json
{
  "credentials": [
    {
      "id": "uuid",
      "gstin": "29XXXXX1234X1Z5",
      "username": "taxpayer_user",
      "portal": "gstn",
      "is_active": true,
      "encryption_key_ref": "v1",
      "last_verified_at": "2026-04-01T06:00:00Z",
      "created_at": "2026-03-15T10:00:00Z"
    }
  ],
  "count": 1
}
```

#### Store Encrypted Credential
```
POST /api/v1/companies/{id}/credentials
```
Stores a GSTN credential. The password is encrypted with AES-256 (Fernet) before storage.

**Request Body:**
```json
{
  "gstin": "29XXXXX1234X1Z5",
  "username": "taxpayer_user",
  "password": "secret123",
  "portal": "gstn"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `gstin` | string | Yes | GSTIN (15-character format) |
| `username` | string | Yes | Portal login username |
| `password` | string | Yes | Portal login password (encrypted at rest) |
| `portal` | string | No | Portal identifier. Default: `gstn` |

**Response:** `201 Created`
```json
{
  "id": "uuid",
  "gstin": "29XXXXX1234X1Z5",
  "username": "taxpayer_user",
  "is_active": true,
  "encryption_key_ref": "v1"
}
```

#### Deactivate Credential
```
DELETE /api/v1/companies/{id}/credentials/{cid}
```
Deactivates a stored credential. Does not delete the record (retained for audit).

**Response:** `200 OK`
```json
{
  "id": "uuid",
  "is_active": false,
  "deactivated_at": "2026-04-06T14:30:00Z"
}
```

#### Verify Credential (Test Decrypt)
```
POST /api/v1/companies/{id}/credentials/{cid}/verify
```
Tests that the stored credential can be decrypted and optionally validates against the GSTN portal.

**Response:** `200 OK`
```json
{
  "id": "uuid",
  "decrypt_ok": true,
  "portal_login_ok": true,
  "verified_at": "2026-04-06T14:35:00Z"
}
```

**Error Responses:**
| Status | Detail |
|--------|--------|
| 404 | Credential not found |
| 400 | Decryption failed (key rotation needed) |

---

### GSTN Uploads

#### List Generated Files
```
GET /api/v1/companies/{id}/gstn-uploads
```
Returns generated GSTN JSON files for manual portal upload.

**Query Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `filing_type` | string | No | Filter: `gstr1`, `gstr3b` |
| `status` | string | No | Filter: `generated`, `uploaded`, `accepted`, `rejected` |
| `limit` | integer | No | Default: 50 |
| `offset` | integer | No | Default: 0 |

**Response:** `200 OK`
```json
{
  "uploads": [
    {
      "id": "uuid",
      "company_id": "uuid",
      "filing_type": "gstr1",
      "period": "2026-03",
      "status": "generated",
      "file_url": "/api/v1/companies/{id}/gstn-uploads/{uid}/download",
      "arn": null,
      "generated_at": "2026-04-05T10:00:00Z",
      "uploaded_at": null
    }
  ],
  "count": 5
}
```

#### Generate GSTN JSON
```
POST /api/v1/companies/{id}/gstn-uploads
```
Generates a GSTN-compliant JSON file for manual upload to the GSTN portal.

**Request Body:**
```json
{
  "filing_type": "gstr1",
  "period": "2026-03"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `filing_type` | string | Yes | `gstr1` or `gstr3b` |
| `period` | string | Yes | Filing period (YYYY-MM) |

**Response:** `201 Created`
```json
{
  "id": "uuid",
  "filing_type": "gstr1",
  "period": "2026-03",
  "status": "generated",
  "file_url": "/api/v1/companies/{id}/gstn-uploads/{uid}/download",
  "invoice_count": 142,
  "total_taxable_value": 8500000,
  "generated_at": "2026-04-05T10:00:00Z"
}
```

#### Update Upload Status
```
PATCH /api/v1/companies/{id}/gstn-uploads/{uid}
```
Updates the upload status and ARN after manual portal upload.

**Request Body:**
```json
{
  "status": "uploaded",
  "arn": "AA290326000001X"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `status` | string | Yes | `uploaded`, `accepted`, or `rejected` |
| `arn` | string | No | Acknowledgement Reference Number from GSTN portal |

**Response:** `200 OK`
```json
{
  "id": "uuid",
  "status": "uploaded",
  "arn": "AA290326000001X",
  "uploaded_at": "2026-04-06T14:30:00Z"
}
```

---

### Compliance Deadlines

#### List Upcoming Deadlines
```
GET /api/v1/companies/{id}/deadlines
```
Returns upcoming compliance deadlines for a company.

**Query Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `status` | string | No | Filter: `upcoming`, `overdue`, `filed`, `all`. Default: `upcoming` |
| `months_ahead` | integer | No | Number of months to look ahead. Default: 3 |

**Response:** `200 OK`
```json
{
  "deadlines": [
    {
      "id": "uuid",
      "company_id": "uuid",
      "filing_type": "gstr3b",
      "period": "2026-03",
      "due_date": "2026-04-20",
      "status": "upcoming",
      "alert_7day_sent": true,
      "alert_1day_sent": false,
      "filed_at": null
    }
  ],
  "count": 8
}
```

#### Generate Deadlines
```
POST /api/v1/companies/{id}/deadlines/generate
```
Generates compliance deadlines for upcoming months based on the company's filing obligations.

**Request Body:**
```json
{
  "months_ahead": 6
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `months_ahead` | integer | No | Number of months to generate. Default: 3 |

**Response:** `201 Created`
```json
{
  "generated": 18,
  "company_id": "uuid",
  "filings": ["gstr1", "gstr3b", "tds_26q"]
}
```

#### Mark Deadline as Filed
```
PATCH /api/v1/companies/{id}/deadlines/{did}/filed
```
Marks a compliance deadline as filed.

**Request Body:** (optional)
```json
{
  "arn": "AA290326000001X",
  "filed_via": "portal"
}
```

**Response:** `200 OK`
```json
{
  "id": "uuid",
  "status": "filed",
  "filed_at": "2026-04-06T14:30:00Z",
  "arn": "AA290326000001X"
}
```

---

### CA Subscription

#### Get Tenant Subscription
```
GET /api/v1/ca-subscription
```
Returns the current CA pack subscription for the tenant.

**Response:** `200 OK`
```json
{
  "tenant_id": "uuid",
  "plan": "ca_pack",
  "status": "active",
  "price_inr": 4999,
  "billing_cycle": "monthly",
  "trial_ends_at": null,
  "current_period_start": "2026-04-01T00:00:00Z",
  "current_period_end": "2026-04-30T23:59:59Z",
  "client_count": 7,
  "client_limit": null
}
```

#### Activate Subscription
```
POST /api/v1/ca-subscription/activate
```
Starts a 14-day free trial or activates a paid subscription.

**Request Body:**
```json
{
  "plan": "ca_pack",
  "trial": true
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `plan` | string | Yes | Subscription plan: `ca_pack` |
| `trial` | boolean | No | Start with 14-day trial. Default: `true` |

**Response:** `201 Created`
```json
{
  "tenant_id": "uuid",
  "plan": "ca_pack",
  "status": "trial",
  "trial_ends_at": "2026-04-20T00:00:00Z",
  "activated_at": "2026-04-06T10:00:00Z"
}
```

**Error Responses:**
| Status | Detail |
|--------|--------|
| 409 | Subscription already active |
| 400 | Invalid plan |

---

### Partner Dashboard

#### Aggregate KPIs
```
GET /api/v1/partner-dashboard
```
Returns aggregate KPIs across all client companies for the CA partner.

**Response:** `200 OK`
```json
{
  "tenant_id": "uuid",
  "total_clients": 7,
  "filings_pending": 12,
  "filings_overdue": 2,
  "filings_completed_this_month": 18,
  "deadlines_next_7_days": 5,
  "client_health": [
    {
      "company_id": "uuid",
      "company_name": "Acme Corp Pvt Ltd",
      "health_score": 92,
      "pending_filings": 1,
      "overdue_filings": 0,
      "last_activity": "2026-04-06T09:00:00Z"
    }
  ],
  "revenue_this_month": 34993,
  "updated_at": "2026-04-06T10:00:00Z"
}
```

---

### Tally Auto-Detect

#### Detect Company from Tally Bridge
```
POST /api/v1/companies/tally-detect
```
Reads the Tally bridge and auto-creates or matches a company entity using GSTIN, PAN, and financial year.

**Request Body:**
```json
{
  "bridge_url": "http://localhost:9000",
  "company_name": "Acme Corp"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `bridge_url` | string | Yes | Tally bridge endpoint URL |
| `company_name` | string | No | Tally company name to select (if multiple open) |

**Response:** `200 OK`
```json
{
  "company_id": "uuid",
  "company_name": "Acme Corp Pvt Ltd",
  "gstin": "29XXXXX1234X1Z5",
  "pan": "XXXXX1234X",
  "financial_year": "2025-04-01 to 2026-03-31",
  "created": false,
  "matched_existing": true
}
```

**Error Responses:**
| Status | Detail |
|--------|--------|
| 400 | Tally bridge unreachable |
| 400 | No company open in Tally |
| 409 | GSTIN conflict with existing company in different tenant |

---

### Compliance Alert Cron

#### Trigger Daily Compliance Alerts
```
POST /api/v1/cron/compliance-alerts
```
Triggers the daily compliance alert job. Normally run by Celery Beat at 6 AM IST. Sends email alerts for deadlines due in 7 days and 1 day. Idempotent -- safe to call multiple times per day.

**Request Body:** None

**Response:** `200 OK`
```json
{
  "alerts_sent": 5,
  "seven_day_alerts": 3,
  "one_day_alerts": 2,
  "companies_notified": 4,
  "run_at": "2026-04-06T00:30:00Z"
}
```

---

## Enterprise Readiness endpoints (PR-A → PR-F)

These endpoints landed during the Enterprise Readiness program
(2026-04-18 → 2026-04-19). Each is linked to the PR that introduced it.

### Product facts — single source of truth for counts

```
GET /api/v1/product-facts
```

Returns every public numeric claim in one document. The UI, README,
Landing, Pricing, and llms.txt all derive their numbers from this
endpoint — no hardcoded counts anywhere.

**Auth:** None (exempt — consumed by the landing page).

**Response:** `200 OK`

```json
{
  "version": "4.8.0",
  "connector_count": 53,
  "agent_count": 26,
  "tool_count": 315
}
```

Source: PR #196 (PR-A / Phase 1.1).

### Governance config — per-tenant compliance controls

```
GET  /api/v1/governance/config
PUT  /api/v1/governance/config
```

Persists `pii_masking`, `data_region` (IN | EU | US), and
`audit_retention_years` (1-10). Every `PUT` writes an audit row.
DB-level `CHECK` constraints reject invalid regions / retention.

**Auth:** `agenticorg:admin` scope (admin-gated).

**Response shape:**

```json
{
  "pii_masking": true,
  "data_region": "IN",
  "audit_retention_years": 7,
  "updated_by": "<user-uuid>",
  "updated_at": "2026-04-18T16:00:00Z"
}
```

Source: PR #200 (PR-B1 / Phase 4).

### Integrations status — deploy-time config flags

```
GET /api/v1/integrations/status
```

Boolean report of which third-party integrations are configured at the
deployment level. Never returns secret values — only env presence.
Drives the Grantex status badge on the Settings page.

**Response:**

```json
{
  "grantex_configured": true,
  "composio_configured": false,
  "ragflow_configured": false
}
```

Source: PR #210 (PR-D4).

### Agent explanation — real run-trace bullets

```
GET /api/v1/agents/{id}/explanation/latest
```

Returns explanation bullets derived from the most recent
`AgentTaskResult` trace — tool names that fired, confidence, and HITL
gate outcomes. Empty state (`Run the agent to see the explanation`)
when no run has happened yet; no mock copy.

Source: PR #203 (PR-C1 / Phase 7.1).

### Workflow templates — backend catalog

```
GET /api/v1/workflows/templates
```

The Workflow Create page consumes this endpoint instead of embedding a
hardcoded list. Add a template by editing `core/workflows/template_catalog.py`
— no UI change required.

Source: PR #207 (PR-C3 / Phase 7.2).

### Generate workflow

```
POST /api/v1/workflows/generate
```

Generates a workflow definition from a plain-English process description.
Generated workflow agent references are validated against the launchable
agent-type catalog shared by A2A/MCP discovery and agent generation.

**Request:**

```json
{
  "description": "When a contract renewal is 30 days away, search knowledge, check Jira, ask contract_intelligence to summarize risk, then notify vendor_manager.",
  "deploy": false
}
```

**Response:**

```json
{
  "workflow": {
    "name": "Renewal Risk Review",
    "domain": "ops",
    "trigger_type": "manual",
    "steps": [
      {"id": "search_policy", "type": "agent_task", "agent_type": "contract_intelligence"},
      {"id": "notify_vendor", "type": "agent_task", "agent_type": "vendor_manager"}
    ]
  },
  "deployed": false,
  "workflow_id": null
}
```

### Run workflow

```
POST /api/v1/workflows/{id}/run
GET  /api/v1/workflows/runs/{run_id}
```

Starts a workflow run and then polls the run record, including step status,
inputs, outputs, confidence, and errors.

### SDK, CLI, and MCP launch contract

The Python SDK, TypeScript SDK, direct `agenticorg` CLI, and MCP server cover
the following legacy AgenticOrg integration path. These legacy task/card
routes are not A2A v1 protocol endpoints:

1. Discover launchable agents through `GET /api/v1/a2a/agent-card`,
   `GET /api/v1/a2a/agents`, and `GET /api/v1/mcp/tools`.
2. Launch an internal agent through `POST /api/v1/a2a/tasks` or MCP within
   the tenant's grants. Merchant-approved external buyer agents instead use
   the A2A v1 `message:send` seller path.
3. List connectors, search knowledge, generate an agent, generate a workflow,
   create the workflow, run it, and poll the run status.

Discovery is public. When the deployment sets
`AGENTICORG_ROUTE_SCOPE_A2A_MCP=true`, the launch in step 2 needs `a2a:write`
through A2A, or `mcp:write` through MCP (`client.mcp.call`; the `mcp:call` in
default API key scopes is accepted as its alias), on the API key or grant.

The direct CLI is installed by `pip install agenticorg`:

```bash
agenticorg agents run commerce_sales_agent \
  --action buyer_discovery_preview \
  --input '{"merchant_id":"merchant_demo"}'
```

Use it from shell-capable assistants and environments such as Claude Code,
Codex, Gemini CLI, VS Code terminals/tasks, CI jobs, and runbooks. Use
`npx agenticorg-mcp-server` when the client should discover AgenticOrg through
MCP tools.

### Knowledge search — native pgvector fallback

```
POST /api/v1/knowledge/search
```

**Request:**

```json
{ "query": "GSTR-3B due date", "top_k": 3 }
```

**Retrieval order:**

1. RAGFlow (when `RAGFLOW_API_URL` is configured)
2. Native pgvector ANN using BGE embeddings
3. Keyword ILIKE fallback

Never returns an empty list against seeded content. Default embedding
model is `BAAI/bge-small-en-v1.5` (384-dim, English+). Operators can
swap to bge-m3 (multilingual, 1024-dim) via `AGENTICORG_EMBEDDING_MODEL`
— see `docs/embeddings-upgrade.md` for the column-dim rotation
procedure.

**Response:**

```json
{
  "results": [
    {
      "chunk_text": "GSTR-3B -- Summary Return: due 20th of the following month...",
      "score": 0.87,
      "document_name": "GST Return Filing -- GSTR-1, GSTR-3B, GSTR-9 Guidelines"
    }
  ]
}
```

Source: PR #209 (PR-B4).

---

## Multimedia, Voice, Agent OS, Streaming, and Trace Vault Routes

The following routes are mounted in the current FastAPI runtime (verify exact
request/response schemas in live OpenAPI and [route_inventory.json](route_inventory.json);
routes marked **opt-in** return `404` or remain disabled until their feature
flag is turned on):

### MediaVault and Multimedia Chat Threads

| Route | Purpose |
| --- | --- |
| `POST /api/v1/media/uploads` | Upload an image, PDF, document, or audio asset into tenant-RLS `MediaVault` (per-asset AES-256-GCM DEK wrapped under tenant KEK, magic-byte MIME check, EXIF stripping, 16 kHz mono WAV normalization) |
| `GET /api/v1/media/{asset_id}` | Fetch media metadata for the authenticated tenant |
| `GET /api/v1/media/{asset_id}/content` | Stream decrypted media bytes for authorized tenant viewers |
| `DELETE /api/v1/media/{asset_id}` | Delete a tenant-owned media asset |
| `POST /api/v1/agents/{agent_id}/run:stream` | Server-Sent Events live stream of agent run tokens, tool calls, and terminal result |
| `GET /api/v1/chat/threads`, `POST /api/v1/chat/threads` | List or create durable, owner-isolated encrypted chat threads |
| `GET /api/v1/chat/threads/{thread_id}`, `PATCH /api/v1/chat/threads/{thread_id}`, `DELETE /api/v1/chat/threads/{thread_id}` | Inspect, rename/archive, or delete an owner's chat thread |
| `POST /api/v1/chat/threads/{thread_id}/messages:stream` | Stream an assistant turn over SSE with verified `MediaVault` attachment bindings, citations, artifacts, and inline HITL cards |

### Streaming STT/TTS and Full-Duplex Voice Sessions

| Route | Purpose |
| --- | --- |
| `GET /api/v1/voice/engines` | List configured STT, TTS, and realtime engines and 24 supported locales |
| `POST /api/v1/voice/transcribe` | Transcribe an audio upload via configured STT provider |
| `POST /api/v1/voice/synthesize:stream` | Stream sentence-chunked TTS audio |
| `WS /api/v1/ws/voice/stt` | Streaming audio-chunk speech-to-text WebSocket |
| `POST /api/v1/voice/sessions` | Create a full-duplex `VoiceSession` (`cascaded_governed` or `s2s_realtime`) |
| `GET /api/v1/voice/sessions`, `GET /api/v1/voice/sessions/{session_id}` | List and inspect tenant-scoped voice sessions |
| `POST /api/v1/voice/sessions/{session_id}/step-up` | Submit isolated DTMF keypad verification for mid-call Grantex step-up |
| `POST /api/v1/voice/sessions/{session_id}/close` | Close an active full-duplex voice session |
| `WS /api/v1/ws/voice/session/{session_id}` | Full-duplex browser/SDK audio and control WebSocket |
| `WS /api/v1/ws/voice/twilio-stream/{tenant_id}/{agent_id}` | Opt-in Twilio Media Streams WebSocket (`AGENTICORG_VOICE_STREAMING_TELEPHONY_ENABLED`) |

### Custom HTTP Tools, Protocol Streaming, and Trace Payload Vault

| Route | Purpose |
| --- | --- |
| `PUT /api/v1/tools/registry-http/{name}`, `GET /api/v1/tools/registry-http/{name}`, `POST /api/v1/tools/registry-http/{name}/invoke` | Opt-in tenant-admin custom HTTPS/HMAC webhook tool definitions (`AGENTICORG_TOOL_REGISTRY_ENABLED` + `AGENTICORG_CUSTOM_HTTP_TOOLS_ENABLED`) |
| `POST /api/v1/tools/registry-openapi/import` | Opt-in OpenAPI 3.1 tool importer into the custom HTTP tool registry |
| `POST /api/v1/a2a/message:stream` | Opt-in A2A v1.0 SSE streaming with `FilePart`, `DataPart`, and `taskId` continuation (`AGENTICORG_A2A_STREAMING_ENABLED`) |
| `POST /api/v1/mcp/stream` | Opt-in native MCP Streamable HTTP (`2025-03-26`) JSON-RPC endpoint (`AGENTICORG_MCP_STREAMABLE_HTTP_ENABLED`) |
| `POST /api/v1/traces/vault`, `GET /api/v1/traces/vault/{run_id}`, `DELETE /api/v1/traces/vault/{run_id}` | Opt-in tenant-admin encrypted Trace Payload Vault (`AGENTICORG_TRACE_PAYLOAD_VAULT_ENABLED`) |
