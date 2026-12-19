## Opt-in Agent OS tools

Beyond native business connectors and Remote MCP servers, AgenticOrg ships four built-in tool families for analytical computation, interactive browser work, large-catalog tool selection and tenant-owned HTTP endpoints. Every family ships off by default behind an explicit operator flag so deployments opt in only after reviewing security, egress and budget boundaries.

| Tool family | Operator flag (all default off) | Tools and UI surface |
| --- | --- | --- |
| Isolated Python and SQL sandbox | `AGENTICORG_CODE_SANDBOX_ENABLED` | `python_sandbox_run`, `sql_readonly_query` |
| Interactive Agentic Browser | `AGENTICORG_AGENTIC_BROWSER_ENABLED` | `browser_navigate`, `browser_snapshot_dom`, `browser_act`, `browser_extract`, `browser_download` |
| Semantic tool discovery | `AGENTICORG_DYNAMIC_TOOL_SEARCH_ENABLED` | `discover_authorized_tools` (configured via `AGENTICORG_DYNAMIC_TOOL_SEARCH_TOP_K`) |
| Custom HTTP and OpenAPI schema tools | `AGENTICORG_TOOL_REGISTRY_ENABLED` + `AGENTICORG_CUSTOM_HTTP_TOOLS_ENABLED` | [Tool Registry](https://app.agenticorg.ai/dashboard/tool-registry), `/api/v1/tools/registry-http*`, `/api/v1/tools/registry-openapi/import` |

```flow
Operator enables flag | Each capability remains inactive until the platform operator turns on its switch.
Admin binds tool or policy | Custom HTTP tools and browser egress rules are configured by a tenant administrator.
Agent requests tool call | ToolGateway checks agent bindings, scopes, Grantex grants and egress guards.
Isolated execution | Code, SQL, browser or signed HTTPS calls run within explicit memory, time and size caps.
Governed outcome | Outputs, downloadable artifacts or co-browse halts return to the caller and audit trail.
```

## Isolated Python and read-only SQL sandbox

When `AGENTICORG_CODE_SANDBOX_ENABLED=true`, authorized agents can call `python_sandbox_run` for tabular analysis, chart generation and verification math, or `sql_readonly_query` for read-only analytical queries scoped under tenant row-level security. Execution runs out of process (or against an operator-configured remote worker via `AGENTICORG_SANDBOX_URL`) within explicit resource bounds (`AGENTICORG_SANDBOX_TIMEOUT_SECONDS`, default 30, and `AGENTICORG_SANDBOX_MAX_MEMORY_MB`, default 512). Generated files return through MediaVault rather than arbitrary filesystem paths.

Do not pass raw secrets or unapproved customer identifiers into ad-hoc sandbox scripts. Treat sandbox output as computed evidence that still needs domain verification for financial or regulatory reporting.

## Interactive Agentic Browser and co-browse handoff

Static scripts live under [Browser RPA and schedules](/docs/rpa). When `AGENTICORG_AGENTIC_BROWSER_ENABLED=true`, authorized agents can instead inspect live DOM snapshots and step through approved web interfaces using `browser_navigate`, `browser_snapshot_dom`, `browser_act`, `browser_extract` and `browser_download`.

Every request enforces the SSRF egress guard (blocking private, loopback, link-local and metadata destinations). Browser storage state is encrypted under the tenant key rather than written in plaintext. Whenever a target site presents a login challenge, MFA prompt or CAPTCHA, the tool halts with `status="human_cobrowse_required"` so an authorized human completes the step directly rather than attempting to bypass site controls.

## Semantic tool discovery and custom HTTP tools

When an agent has access to a wide catalog of connectors, turning on `AGENTICORG_DYNAMIC_TOOL_SEARCH_ENABLED=true` exposes `discover_authorized_tools`. It retrieves the most relevant tools from the agent's already-authorized set (bounded by `AGENTICORG_DYNAMIC_TOOL_SEARCH_TOP_K`) without granting any tool outside the agent's configured permissions.

To bind internal REST endpoints or webhooks without waiting for a new connector release, enable both `AGENTICORG_TOOL_REGISTRY_ENABLED=true` and `AGENTICORG_CUSTOM_HTTP_TOOLS_ENABLED=true`. Tenant administrators open [Tool Registry](https://app.agenticorg.ai/dashboard/tool-registry) (or call `PUT /api/v1/tools/registry-http/{name}` and `POST /api/v1/tools/registry-openapi/import`) to register HTTPS tools or import OpenAPI 3.1 specifications. Endpoint secrets and HMAC signing keys are stored encrypted under tenant key custody (`endpoint_config_ciphertext`), every outbound call checks SSRF egress rules, and administrators can run bounded test invocations via `POST /api/v1/tools/registry-http/{name}/invoke` before attaching the tool to an agent.

Next: [Connectors](/docs/connectors), [Cognitive memory and swarms](/docs/cognitive-memory-and-swarms), [Self-hosting](/docs/self-hosting).
