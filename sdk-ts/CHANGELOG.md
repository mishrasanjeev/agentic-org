# agenticorg-sdk changelog

## 0.6.0 - 2026-12-27

Wave 4 durable hybrid runs, resilience hardening, typed errors, dual ESM+CJS exports, and 29-resource parity.

### Added
- **Durable hybrid execution (`client.runs`):** `get`, `stream` (`GET /api/v1/runs/{run_id}/stream` with `Last-Event-ID`/`after`), `wait`, and `cancel`.
- **Transparent HTTP `202 Accepted` auto-follow** on hybrid endpoints (`agents.run`, `chat.query`, `mcp.call`, `rpa.run`, `evals.runDataset`, `idp.analyse`) with `preferAsync`, `wait`, `waitTimeoutMs`, `pollIntervalMs`, `idempotencyKey`, and caller `AbortSignal`. `AgentRunResult` now includes `status_url`, `stream_url`, `cancel_url`, and `is_pending`.
- **7 new resources (29 total):** `runs`, `companies`, `idp`, `audit`, `operatorOverrides`, `webhooks`, and `promptTemplates`.
- **Lifecycle & streaming additions:** `agents` (`update`, `delete`, `pause`, `resume`, `retire`, `promote`), `workflows` (`delete`, `listRuns`, `validate`, `graph`), and `mcp.streamSse`.
- **Typed error hierarchy:** `AgenticOrgError`, `AuthenticationError`, `PermissionDeniedError`, `NotFoundError`, `ValidationError`, `RateLimitError` (with `retryAfter`), `ServerError`, and `TimeoutError`.
- **Safe automatic retries** (`maxRetries=2`, `retryBaseDelayMs=500`) on transient `429`/`502`/`503`/`504` and network errors for idempotent reads and requests carrying `Idempotency-Key`, honoring `Retry-After`.
- **Dual ESM + CJS package `"exports"`** (`dist/esm/index.js` and `dist/index.js`) with `CHANGELOG.md` and `LICENSE` included in npm distribution.

### Fixed
- Replaced total-request stream timeout with per-chunk idle timeout and full W3C multi-line `data:` `SSEParser` in `HttpClient.streamSse`.
- Strict UUID validation in `agents.run`, edge-safe `typeof process !== "undefined"` env lookup, and removed `Content-Type: application/json` from `GET`/`DELETE`/multipart requests.

## 0.5.0 - 2026-12-19

Full Wave 1–6 parity, true incremental SSE streaming, and OpenAPI contract hardening.

### Added
- Full 22-resource surface matching the Python SDK: `chat`, `agentTeams`, `traces`, `sop.upload`,
  `agents.delegate`, `a2a.streamMessage`/`getTask`/`listBuyerAccess`, `mcp.stream`,
  `media.download`/`delete`, `voice.engines`/`transcribe`/`synthesize`/`synthesizeStream`/session lifecycle,
  `memory.policy`/`prune`, `evals` CRUD/runs/compare, `guardrails.evaluate`/rules/content safety,
  `approvals.list`/`decide`, `toolRegistry` register/check/HTTP tools, and `spend.rollups`/`gate`.
- Declared `"engines": { "node": ">=20.0.0" }` and `Last-Event-ID` / `replayRunId` / `afterSeq` streaming options.

### Fixed
- Replaced full-body `resp.text()` buffering in `HttpClient.streamSse` with incremental `ReadableStream` decoding.
- Corrected Wave 6 endpoint paths and payloads: `POST /api/v1/media/uploads`, `GET /api/v1/eval-datasets`,
  `POST /api/v1/guardrails/evaluate` (`stage`), `GET /api/v1/approvals`, `GET /api/v1/spend/coverage` (`start`/`end`),
  and `POST /api/v1/voice/sessions` (`transport: "websocket"`, `engine_mode`, `language`).
- Applied `encodeSegment` path-traversal validation to `a2a.revokeBuyerAccess` and all Wave 1–6 endpoints.

## 0.4.0 - 2026-10-09

Runtime surface release.

### Added
- `client.cases` for machine-safe submit, list, read and investigation
  scheduling. Human-only decisions and reviews remain unavailable to
  API-key and agent-token clients.
- A2A v1 seller access, standard/extended cards, message sending, and
  administrator-controlled buyer access creation and revocation.
- Knowledge/OCR upload and lifecycle, voice, RPA, local bridges, and the
  seller/buyer commerce runtime as first-class client resources.
- Connector health/test and workflow-run cancellation helpers.
- Multipart upload support that preserves authorization without forcing an
  invalid JSON content type.

### Fixed
- SDK coverage now follows the production runtime rather than stopping at the
  June 2026 agent/workflow subset.
- Generated OpenAPI clients no longer encounter a duplicate Plural callback
  operation ID.

## 0.3.0 - 2026-06-14

Commerce, A2A/MCP, workflow, and knowledge release.

### Added
- `client.agents.run("commerce_sales_agent", { action: "buyer_discovery_preview", ... })`
  coverage through the A2A task endpoint.
- Agent generation, workflow generation/create/run, workflow template listing,
  knowledge search, A2A discovery, and MCP tool calls in the public SDK surface.

### Fixed
- Source examples now import the published npm package name `agenticorg-sdk`
  instead of the unpublished scoped name `@agenticorg/sdk`.
- Release metadata now matches the package contents so npm can publish the
  previously-unpublished SDK capabilities without reusing version `0.2.0`.

## 0.2.0 — 2026-04-19

Canonical `AgentRunResult` contract.

### Added
- `AgentRunResult` interface with every run-contract field:
  `run_id`, `status`, `output`, `confidence`, `reasoning_trace`,
  `tool_calls`, `runtime`, `performance`, `explanation`,
  `hitl_trigger`, `error`. Returned from `client.agents.run()`.
- `toAgentRunResult()` helper that accepts legacy response shapes
  (`task_id`, `result.output`, `result.confidence`) and normalizes
  them to the canonical field set.

### Changed
- `client.agents.run()` now returns `AgentRunResult` (typed interface)
  instead of the looser shape `0.1.0` exposed.

### Compatibility
- Legacy aliases (`task_id`, `result.output`, `result.confidence`)
  are accepted as inputs and deprecated through v5.0 of the server.
- Field names are snake_case to match the over-the-wire JSON — matches
  Python SDK spelling and reduces translation churn for consumers
  using both SDKs.

## 0.1.0 — initial release

First published to npm.
