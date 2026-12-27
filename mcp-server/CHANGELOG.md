# agenticorg-mcp-server changelog

## 5.3.0 - 2026-12-27

### Added
- Wave 4 durable hybrid run tools: `get_run_status` (`GET /api/v1/runs/{run_id}`) and `cancel_run` (`POST /api/v1/runs/{run_id}/cancel`).
- Optional `prefer_async` (`Prefer: respond-async`) and `idempotency_key` (`Idempotency-Key`) parameters on `run_agent`.
- Safe transient retry/backoff with `Retry-After` handling on `429`/`502`/`503`/`504` and network errors for `GET` requests and idempotent `POST` requests carrying `Idempotency-Key`.

### Fixed
- Stopped sending `Content-Type: application/json` on `GET` requests.

## 5.2.0 - 2026-12-19

### Release metadata
- Bump release target to `5.2.0` (since `5.1.0` is already published on npm) with hosted Streamable HTTP mode, shopping network registry metadata, runtime image security updates, and `search_catalog`/`lookup_catalog` registered in `server.json`.
- Retain reviewed MCP SDK 1.32.2 compatibility fixes, a Node.js 22.12.0 minimum, and packaged registry metadata.
- Describe both supported authentication choices as secret registry inputs;
  neither is mandatory for public discovery alone. Runtime authorization is unchanged.
- Check the actual stdio handshake version as well as package, lockfile and
  registry metadata alignment.
- Refresh both hosted image stages to the reviewed, digest-pinned Node.js
  26.14.0 runtime while preserving the OS package floors and authorization guards.

### Added
- A `GET /health` probe suitable for Cloud Run that performs no external I/O;
  retain `/healthz` as a compatible alias with the same minimal status response.
- Network mode server metadata: title `AgenticOrg shopping network`, website, https icons and
  instructions, and the no-auth security scheme in every tool's `_meta`.
- `MCP_OPENAI_APPS_CHALLENGE`: the ChatGPT app directory's domain-verification token at
  `GET /.well-known/openai-apps-challenge` (404 while unset).
- `shopping/server.json`: an MCP registry entry `io.github.mishrasanjeev/agenticorg-shopping` for the
  hosted Streamable HTTP endpoint `https://mcp.agenticorg.ai/mcp`, and `shopping/openai-plugin/`, the
  ChatGPT app directory package (manifest, MCP config, review test cases).

### Changed
- Network `search_catalog` across shops no longer follows the directory's order: it asks up to 50
  shops, five at a time, picked and ordered at random on every search (the directory is now read up
  to 500 shops), asks each for 3 products unless `request.pagination.limit` asks for more (up to 10),
  and reports `shops_searched`, `shops_in_network` and `shops_in_random_order`. `list_shops` is
  shuffled. `same_products` also lists one product (the same GTIN, check digit verified) sold by
  several shops, one offer per shop, lowest price first in the group's main currency.

### Security
- Require a separate caller bearer credential before hosted merchant access; validate rate
  settings and trust forwarded addresses only through an explicitly configured proxy suffix.
- Update the hosted Node runtime and affected Zod, body-parser, URI and IP parsing
  dependencies; omit unused package managers from the hosted runtime image.

### Added
- Hosted endpoint network mode (`MCP_NETWORK_DIRECTORY_URL`): every shop the AgenticOrg network
  directory lists, with `list_shops`, a search across shops (or in one), lookup, and checkouts
  through the network checkout gateway with `AGENTICORG_NETWORK_SERVICE_TOKEN`. Every result names
  its `shop`; there is still no tool that completes, cancels or pays.
- Hosted endpoint: `MCP_ALLOW_ANONYMOUS=true` serves callers without a credential, for the public
  demo shop that hosted assistants (which cannot send a static bearer header) connect to. It is an
  explicit opt-in: with neither it nor `MCP_ACCESS_TOKEN` the server refuses to start, and both
  together are refused. Every other guard still applies.
- `dist/http.js`: a hosted, stateless Streamable HTTP endpoint for one public UCP shop, exposing
  only the shop tools (search, lookup, create, get and update checkout; nothing that pays). It
  fixes the shop, the platform profile and the key, and adds a host allowlist, a 64 KiB body
  limit, and per-client and per-instance rate limits. `Dockerfile.hosted` builds it.
- `registerUcpTools` options: `binding` (reuse a discovered binding), `allowTools` (register a
  subset) and `lockAgentProfile` (ignore a call's `meta["ucp-agent"].profile`).

## 5.1.0 - 2026-10-20

### Added
- UCP 2026-04-08 MCP binding tools: `create_checkout`, `get_checkout`,
  `update_checkout`, `complete_checkout`, `cancel_checkout`, `create_cart`,
  `get_cart`, `update_cart`, `cancel_cart` and `get_order`. They are registered
  only when `AGENTICORG_UCP_PROFILE_URL` names a merchant profile that
  advertises the capability (the API lists it only with
  `AGENTICORG_UCP_CHECKOUT_ENABLED` on), and call the profile's same-origin
  REST endpoint.
- `complete_checkout` is two-step: `decide_only: true` returns a sealed
  decision without executing, and only a call carrying that `decision_id`
  can place the order. A call with neither is refused locally.
- `AGENTICORG_UCP_AGENT_PROFILE` sets the default platform profile sent as
  `UCP-Agent`.
- HTTP errors map to MCP tool errors with only the UCP `code` and `content`.
- `search_catalog` and `lookup_catalog`: the merchant's public UCP catalog
  search and lookup. They send no credential and no Idempotency-Key, and need no
  platform profile (it is sent as `UCP-Agent` when configured).

## 5.0.0 - 2026-10-09

### Breaking
- `run_agent` and `deploy_agent` require an explicit `company_id` belonging
  to the authenticated tenant. Agent execution forwards it in both request
  data and A2A context; SOP submission creates a shadow candidate, not a
  live agent. Update saved tool arguments before upgrading from 4.x.

### Added
- Read-only seller commerce tools over cached product, offer, inventory and
  mandate-capability artifacts, with source/freshness labels and no
  transaction authority.
- `AGENTICORG_MCP_COMMERCE_ONLY` restricts the advertised tool surface to
  seller commerce reads without broad agent execution tools.

### Security
- Updated the MCP protocol dependency and transitive security floors.
- Aligned package, lockfile, protocol identity and registry metadata. npm
  publication and MCP registry publication must still be verified separately.

## 4.0.5 - 2026-06-14

MCP registry metadata alignment.

### Fixed
- `server.json` now advertises the same tools the MCP server actually exposes:
  `list_agents`, `run_agent`, `get_agent_details`, `create_agent_from_sop`,
  `deploy_agent`, `list_connectors`, `list_mcp_tools`,
  `discover_agents_a2a`, and `get_agent_card`.
- Removed stale registry/README claims for direct connector invocation and
  nonexistent workflow/knowledge tools. Connector workflows are reached through
  agents, not `call_connector_tool`.
- `package.json`, `package-lock.json`, `server.json.version`, and
  `server.json.packages[0].version` moved together to `4.0.5`.

## 4.0.4 — 2026-05-12

Security republish — same runtime as 4.0.3, with patched transitive
dependencies.

### Security
- Bumped overrides for transitive deps inside `@modelcontextprotocol/sdk`
  to close 8 GitHub Dependabot advisories (PR #504):
  - `hono` `>=4.12.18` (was `>=4.12.14`) — closes 4 medium + 1 low
    (CSS Declaration Injection, cache `Vary` leakage, JSX HTML injection,
    `bodyLimit` bypass, JWT NumericDate validation).
  - `fast-uri` `>=3.1.2` (new) — closes 2 high (host confusion via
    percent-encoded authority delimiters; path traversal via percent-encoded
    dot segments).
  - `ip-address` `>=10.1.1` (new) — closes 1 medium (XSS in `Address6`
    HTML-emitting methods).

`npm audit --omit=dev` returns 0 vulnerabilities after this release.

## 4.0.3 — 2026-04-19

Republish to pick up the runtime fixes that landed on main after 4.0.2
was pushed to npm + MCP registry.

### Fixed
- `server.version` advertised by the MCP server was hardcoded `"0.1.0"`
  in the 4.0.2 npm bundle while the published package was 4.0.2.
  `src/index.ts` now reads `version` from `package.json` at runtime,
  so the advertised version can never drift from the package identifier.
- Server `description` in the 4.0.2 npm bundle still carried stale marketing
  counts ("50+ agents, 1000+ integrations, 54 native connectors,
  340+ tools"). Replaced with a neutral description that points callers
  at `GET /api/v1/product-facts` for live counts.
- Header comment no longer claims callers can "Call any of the 340+
  connector tools directly" — connector tools flow through agents per
  `docs/mcp-product-model.md`.

### Notes
- No wire-protocol or tool-surface changes. Pure republish of the
  server identity string + header comments that landed in PR #238.
- `package.json`, `package-lock.json`, and `server.json` (top-level
  `version` + `packages[0].version`) bumped together per the lockstep
  policy documented in 4.0.2.

## 4.0.2 — 2026-04-19

Version alignment + truth-pass.

### Changed
- `package.json` 4.0.0 → 4.0.2 to match the MCP registry manifest
  `server.json`. Pre-G3, the two were out of sync — the MCP registry
  advertised 4.0.1 while npm served 4.0.0.
- `server.json.packages[0].version` pinned to the same 4.0.2 — the
  registry must reference the exact npm version it's shipping.

### Fixed
- Stale public claims scrubbed from tool descriptions (50+ AI agents,
  54 native connectors, 340+ connector tools). Shipped via PR-G1
  (#218) into main; this version bump reflects the user-visible
  change.

### Version policy

- `package.json.version` and `server.json.version` always move in
  lockstep. Bumping one without the other silently creates npm/MCP
  drift.
- `server.json.packages[0].version` must equal `package.json.version` —
  the registry tells the MCP client which npm release to pull.
- MCP server versions are independent of the main AgenticOrg app —
  this 4.x line tracks wire-protocol compatibility with the server,
  not the app's own `pyproject.toml` version.

## 4.0.1 — prior

MCP registry manifest update (server.json only; package.json unchanged
at 4.0.0). Left the repo in a mismatched state closed by 4.0.2.

## 4.0.0 — initial release

First npm + MCP registry publish.
