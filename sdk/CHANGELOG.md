# AgenticOrg Python SDK changelog

## 0.6.0 - 2026-12-27

Wave 4 durable hybrid runs, resilience hardening, typed errors, W3C SSE parser, and 29-resource parity.

### Added
- **Durable hybrid execution (`client.runs`):** `get`, `stream` (with `Last-Event-ID` / `after` replay), `wait`, and `cancel` for `GET/POST /api/v1/runs/{run_id}*`.
- **Transparent HTTP `202 Accepted` auto-follow** on hybrid endpoints (`agents.run`, `chat.query`, `mcp.call`, `rpa.run`, `evals.run_dataset`, `idp.analyse`) with `prefer_async`, `wait`, `wait_timeout`, `poll_interval`, and `idempotency_key`. `AgentRunResult` now exposes `status_url`, `stream_url`, `cancel_url`, and `is_pending`.
- **7 new sync & async resources (29 total):** `runs`, `companies`, `idp`, `audit`, `operator_overrides`, `webhooks`, and `prompt_templates`.
- **Lifecycle & streaming additions:** `agents` (`update`, `delete`, `pause`, `resume`, `retire`, `promote`), `workflows` (`delete`, `list_runs`, `validate`, `graph`), and `mcp.stream_sse`.
- **Typed error hierarchy** (backward-compatible subclasses of `httpx.HTTPStatusError` / `httpx.TimeoutException`): `AgenticOrgError`, `APIError`, `AuthenticationError` (401), `PermissionDeniedError` (403), `NotFoundError` (404), `ValidationError` (400/422), `RateLimitError` (429 with `retry_after`), `ServerError` (5xx), and `AgenticOrgTimeoutError`.
- **Safe automatic retries** (`max_retries=2`, `retry_base_delay=0.5`) with jittered exponential backoff and `Retry-After` parsing on transient `429`/`502`/`503`/`504` and transport errors for idempotent reads and mutations carrying `Idempotency-Key`.
- **W3C `SSEParser` & `StreamEvent`** preserving `event:`, `id:`, and multi-line `data:` while remaining dict-compatible (`event["delta"]`, `event.event`, `event.id`, `event.data`).
- **PEP 561 `py.typed` marker** and expanded CLI (`--grantex-token`, `runs`, `companies`, `chat query`, `approvals`, `audit`, `operator-overrides`, plus `--async`/`--no-wait`/`--idempotency-key` on `agents run`).

### Fixed
- Strict UUID validation in `agents.run` (fixes routing bug for 36-character non-UUID agent type names).
- Offloaded file reads in async `sop.upload`, `knowledge.upload`, and `idp.analyse` via `asyncio.to_thread` to prevent event-loop blocking.
- Read streaming error response bodies before raising typed `APIError` on failed SSE streams.

## 0.5.0 - 2026-12-19

Full Wave 1–6 parity, sync/async unification, and OpenAPI contract hardening.

### Added
- Full 22-resource parity across both sync `AgenticOrg` and async `AsyncAgenticOrg`:
  `media` (upload/get/download/delete), `chat` (threads, query, history, status, SSE streaming),
  `voice` (engines, transcribe, synthesize, synthesize_stream, full-duplex sessions, step-up, close),
  `memory` (policy, recall, remember, erase, prune), `evals` (datasets CRUD, versions, runs, model compare),
  `guardrails` (status, rules, evaluate, content safety), `approvals` (list, list_pending, decide),
  `tool_registry` (list, register, check, HTTP tool upsert/get/invoke, OpenAPI import),
  `spend` (status, coverage, rollups, gate), `agent_teams`, and `traces` (encrypted Trace Vault).
- SSE replay support (`replay_run_id`, `after_seq`, `last_event_id`) and `agents.delegate`,
  plus `a2a.stream_message`, `a2a.get_task`, `a2a.list_buyer_access`, and `mcp.stream`.
- Custom `transport` injection on sync `AgenticOrg` for deterministic testing.

### Fixed
- Corrected Wave 6 endpoint paths and request schemas verified against FastAPI OpenAPI:
  `POST /api/v1/media/uploads`, `GET /api/v1/eval-datasets`, `POST /api/v1/guardrails/evaluate`
  (`stage`), `GET /api/v1/approvals`, `GET /api/v1/spend/coverage` (ISO `start`/`end` dates),
  and `POST /api/v1/voice/sessions` (`transport="websocket"`, `engine_mode`, `language`).
- Handled `204 No Content` responses safely on delete endpoints and removed unused `grantex` dependency.
- Hardened path-segment encoding across all interpolated resource IDs.

## 0.4.0 - 2026-10-09

Runtime surface release.

### Added
- `client.cases` for machine-safe submit, list, read and investigation
  scheduling. Human-only decisions and reviews remain unavailable to
  API-key and agent-token clients.
- A2A v1 seller access, standard/extended cards, message sending, and
  administrator-controlled buyer access creation and revocation.
- Knowledge/OCR supported-type discovery, multipart upload, document listing,
  deletion, health, and statistics.
- Voice configuration/status, runtime health, call history, and explicitly
  named outbound-call support.
- RPA catalog, history, and explicit script execution.
- Local bridge registration, status, routing, and deregistration.
- Seller onboarding, Shopify sync, Grantex artifact handoff, cached buyer
  questions, protocol adapters, mandate-capability verification, purchase
  preparation, and offline POS handoffs through `client.commerce`.
- Connector health/test and workflow-run cancellation helpers.

### Fixed
- SDK coverage now follows the production runtime rather than stopping at the
  June 2026 agent/workflow subset.
- Generated OpenAPI clients no longer encounter a duplicate Plural callback
  operation ID.

## 0.3.0 - 2026-06-14

Commerce, A2A/MCP, workflow, knowledge, and CLI release.

### Added
- `client.agents.run("commerce_sales_agent", action="buyer_discovery_preview", ...)`
  coverage through the A2A task endpoint.
- Agent generation, workflow generation/create/run, workflow template listing,
  knowledge search, A2A discovery, and MCP tool calls in the public SDK surface.
- CLI commands for agents, connectors, SOP parsing, workflows, knowledge, A2A,
  and MCP discovery.

### Fixed
- Release metadata now matches the package contents so PyPI can publish the
  previously-unpublished SDK/CLI capabilities without reusing version `0.2.0`.

## 0.2.0 — 2026-04-19

Canonical `AgentRunResult` contract.

### Added
- `AgentRunResult` dataclass with every run-contract field:
  `run_id`, `status`, `output`, `confidence`, `reasoning_trace`,
  `tool_calls`, `runtime`, `performance`, `explanation`,
  `hitl_trigger`, `error`. Returned from `client.agents.run()`.
- `_to_agent_run_result()` normalizer that accepts legacy response
  shapes (`task_id`, `result.output`, `result.confidence`) and
  converts them — kept for compatibility with the backend's
  pre-PR-A response shape.

### Changed
- `AgenticOrg.agents.run()` now returns `AgentRunResult` (dataclass)
  instead of a raw dict. The dataclass is pickle-safe and iterates
  the same way a dict does for most ergonomic callers.

### Compatibility
- Legacy aliases (`task_id`, `result.output`, `result.confidence`)
  are accepted as inputs and deprecated through v5.0 of the server.
- Consumers of the previous 0.1.0 dict-shaped response should access
  fields via attribute (`result.output`) or `dataclasses.asdict(result)`.

## 0.1.0 — initial release

First published to PyPI.
