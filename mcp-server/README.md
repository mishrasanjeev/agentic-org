# agenticorg-mcp-server

> AgenticOrg is owned by **Orchestrum Technologies LLP**. Inventor / Owner:
> **Sanjeev Kumar**. Contact [sanjeev@orchestrum.in](mailto:sanjeev@orchestrum.in)
> or [mishra.sanjeev@gmail.com](mailto:mishra.sanjeev@gmail.com). See
> [Ownership and contact](../docs/OWNERSHIP.md).

Repository MCP adapter for AgenticOrg API surfaces. The server exposes records
and actions returned by a configured AgenticOrg endpoint; tool presence is not
evidence that an agent, connector, provider, or external action is available in
a particular deployment.

Compatibility is conditional on an MCP client that supports the configured
stdio transport and the package's protocol-library version. Authentication,
tenant access, company access, grants, backend routes, and provider setup must
also be valid at runtime.

## Install and verify

Pin the reviewed release after confirming it exists in your npm registry:

Node.js 22.12.0 or newer is required. Version `5.3.0` adds Wave 4 durable run
tools (`get_run_status`, `cancel_run`), optional `prefer_async`/`idempotency_key`
on `run_agent`, and safe transient retries. Confirm its npm artifact and MCP
registry record before pinning. The package includes its registry manifest and changelog.

```bash
npm install -g agenticorg-mcp-server@5.3.0
AGENTICORG_API_KEY=your-key agenticorg-mcp
```

### Upgrade from 4.x

Version 5 requires `company_id` for `run_agent` and `deploy_agent`. Update
saved tool arguments with a company that the authenticated tenant can access;
never substitute a tenant ID. SOP submission produces a shadow candidate and
does not bypass review or promotion. The new seller tools read cached facts
only and do not authorize purchases or payments.

An npm release does not update the MCP registry or an installed client.
Confirm both stores and restart the client after upgrading:

```bash
npm view agenticorg-mcp-server@5.3.0 version
```

For repository verification:

```bash
cd mcp-server
npm ci
npm test
```

The smoke test validates this repository build against a local stub API. It is
not production, provider, or client-compatibility evidence.

## Client configuration

The exact configuration path and schema belong to the MCP client. A typical
stdio entry is:

```json
{
  "mcpServers": {
    "agenticorg": {
      "command": "npx",
      "args": ["--yes", "agenticorg-mcp-server@5.3.0"],
      "env": {
        "AGENTICORG_API_KEY": "your-api-key",
        "AGENTICORG_BASE_URL": "https://your-reviewed-endpoint.example"
      }
    }
  }
}
```

Confirm current client documentation before relying on this example.

## Authentication and company context

Set one authentication value:

- `AGENTICORG_API_KEY` for an API key accepted by the configured endpoint; or
- `AGENTICORG_GRANTEX_TOKEN` for a delegated grant accepted by that endpoint.

A delegated grant is checked against each API route's scope exactly as an API
key is. `list_agents` and `get_agent_details` need `agents:read` in the grant,
and `list_connectors` needs `connectors.read`; a grant with only tool scopes
gets `403` from them. `run_agent` goes through A2A (`POST /api/v1/a2a/tasks`),
which is not scope-checked unless the deployment sets
`AGENTICORG_ROUTE_SCOPE_A2A_MCP=true`; then it needs `a2a:write`.

`AGENTICORG_BASE_URL` selects the API endpoint. Endpoint trust and readiness
require separate verification.

Execution and SOP submission tools require `company_id`. The server sends that
identifier as top-level request data and, for A2A execution, in the task
context. The backend remains responsible for verifying that the authenticated
tenant may access the company. A caller must not substitute a tenant identifier
or infer a company from untrusted content.

## Tool boundaries

| Tool | Repository behavior |
|---|---|
| `list_agents` | Lists agent records returned by the configured endpoint. |
| `run_agent` | Submits a company-scoped request to the A2A task endpoint (`prefer_async`, `idempotency_key` optional). |
| `get_run_status` | Reads the status and result of a durable Wave 4 run handle (`GET /api/v1/runs/{run_id}`). |
| `cancel_run` | Requests cancellation of an in-flight durable Wave 4 run (`POST /api/v1/runs/{run_id}/cancel`). |
| `get_agent_details` | Reads one agent record. |
| `create_agent_from_sop` | Parses text into a draft configuration for review. |
| `deploy_agent` | Submits a reviewed configuration as a company-scoped shadow candidate. |
| `list_connectors` | Lists connector records for discovery only. |
| `list_mcp_tools` | Lists environment-specific agent-tool records. |
| `discover_agents_a2a` | Reads A2A skill records. |
| `get_agent_card` | Reads the configured endpoint's public discovery document. |

The `seller.*` tools are read-oriented views over cached commerce artifacts.
Their output can be stale or incomplete and does not authorize checkout,
payment, order, hold, refund, return, shipping, reservation, or mandate action.
Set `AGENTICORG_MCP_COMMERCE_ONLY=true` to expose only those seller tools (and
the UCP tools below when configured); this setting limits the visible tool
surface but does not create transaction authority.

### UCP catalog and checkout tools

When `AGENTICORG_UCP_PROFILE_URL` names a merchant's UCP business profile
(`https://<merchant serving host>/.well-known/ucp`), the server reads that
profile at startup and registers the UCP 2026-04-08 MCP binding tools for the
capabilities it advertises. The profile lists checkout, cart and order only
while the API runs with `AGENTICORG_UCP_CHECKOUT_ENABLED=true`; otherwise, or
when the profile cannot be read, none of these tools is registered. With both
UCP releases enabled the server follows the profile's 2026-04-08
`supported_versions` leaf. Calls go to the profile's `dev.ucp.shopping` REST
endpoint, which must be on the same origin as the profile (https only), with
the configured credential (a tenant API key holding `ucp:read`/`ucp:write`).

| Tool | Capability | Annotations | Behavior |
|---|---|---|---|
| `search_catalog` | catalog.search | read-only, idempotent | Free-text catalog search on the public route; no credential sent, platform profile optional. |
| `lookup_catalog` | catalog.lookup | read-only, idempotent | Looks up products by product id, variant id or SKU; public, as above. |
| `create_checkout` | checkout | not read-only, not destructive, not idempotent | Creates a session; nothing is charged. |
| `get_checkout` | checkout | read-only, idempotent | Reads a session. |
| `update_checkout` | checkout | destructive, idempotent | Full replacement of the session contents. |
| `complete_checkout` | checkout | destructive, not idempotent | Two steps, see below. |
| `cancel_checkout` | checkout | destructive, idempotent | Terminal cancel. |
| `create_cart` / `get_cart` / `update_cart` / `cancel_cart` | cart | as for checkout | Cart operations. |
| `get_order` | order | read-only, idempotent | Reads an order created by a completed checkout. |

All UCP tools carry `openWorldHint: true`. Arguments follow the binding:
`meta` (`ucp-agent.profile` and `idempotency-key`), `id`, and the `checkout` or
`cart` object. `meta.ucp-agent.profile` defaults to
`AGENTICORG_UCP_AGENT_PROFILE`; a call with neither is refused before any
request. `complete_checkout`, `cancel_checkout` and `cancel_cart` require
`meta.idempotency-key` (a UUID), as the binding does; other writes generate one
when it is absent.

`complete_checkout` never sends a Complete that could execute without a sealed
allow decision:

1. Call it with `decide_only: true`. The merchant's commerce arbiter decides
   `session_complete` for the exact session and payment; nothing executes. The
   result carries `ai.agenticorg.commerce.decision` with `decision_id`,
   `outcome` and `expires_at`.
2. Call it again with that `decision_id` (and the same payment). The API
   consumes the decision once, bound to the session payload hash; a changed
   session or credential is refused.

Both steps need a payment executor registered in the API for the merchant: the
Plural executor, which the API registers only with
`PLURAL_PINE_LIVE_EXECUTION_ENABLED=true` (off by default). Without it Complete
answers `executor_unavailable` (a business outcome, below) and the session
stays `ready_for_complete`.

A call with neither, or with both, is refused by this server without contacting
the API. `decide_only` and `decision_id` may also be sent inside the checkout's
`ai.agenticorg.commerce` member (with `buyer_authority`); conflicting values are
refused. Business outcomes (an out-of-stock item, an arbiter refusal,
`executor_unavailable`) are tool results with UCP `messages[]`, returned in
`structuredContent` and as text. HTTP errors become MCP tool errors carrying only
`{status, code, content}` from the UCP error body; nothing else from the response is
returned. The decision in a result keeps only `decision_id`, `action`, `outcome`,
`failing_rule`, `payload_hash` and `expires_at`.

These tools are a local stdio adapter: no MCP transport is advertised in the
merchant's UCP profile. `search_catalog` and `lookup_catalog` call the
merchant's public catalog routes and never send the configured credential.
They are registered whenever the profile advertises catalog search or lookup,
even with checkout off. `get_product` is not exposed.

### Hosted endpoint for the demo shop (Streamable HTTP)

`dist/http.js` (`npm run start:hosted`, image `mcp-server/Dockerfile.hosted`) serves one public UCP
shop at `POST /mcp` over Streamable HTTP, either to clients that hold a configured bearer
credential or, for the public demo, to anyone (`MCP_ALLOW_ANONYMOUS=true`), so that hosted assistants
(Gemini custom apps, ChatGPT connectors), which cannot send a static bearer header, can connect. It runs stateless, with a fresh server per request, and exposes only
`search_catalog`, `lookup_catalog`, `create_checkout`, `get_checkout` and `update_checkout`. There
is no completion, cancel, cart, order, agent or seller tool, so nothing it does can take a payment.

| Setting | Meaning |
|---|---|
| `AGENTICORG_UCP_PROFILE_URL` | The shop's `/.well-known/ucp`. Fixed: callers cannot choose another shop. |
| `AGENTICORG_UCP_AGENT_PROFILE` | The buyer platform profile sent as `UCP-Agent`. Locked: a call's `meta` cannot change it. |
| `AGENTICORG_API_KEY` | The platform key the shop issued (scopes `ucp:read`, `ucp:write`), from a secret. Sent only on checkout calls. |
| `MCP_ACCESS_TOKEN` | Separate caller credential, at least 32 characters, from a secret. Clients send it as `Authorization: Bearer ...`; never reuse the shop's platform key. Required unless anonymous mode is on. |
| `MCP_ALLOW_ANONYMOUS` | `true` serves callers without a credential (the public demo). It is an explicit opt-in: with neither this nor `MCP_ACCESS_TOKEN` the server refuses to start, and setting both is refused too. Every other guard (shop tools only, fixed shop, profile and key, host allowlist, body and rate limits) still applies. |
| `MCP_ALLOWED_HOSTS` | Host names the server answers on (DNS-rebinding protection); any other `Host` gets 403. |
| `MCP_RATE_PER_CLIENT_PER_MINUTE` / `MCP_RATE_GLOBAL_PER_MINUTE` | Fixed one-minute limits per client (default 30) and per instance (default 300); over them, 429 with `Retry-After`. |
| `MCP_TRUSTED_PROXY_HOPS` | Default 0: ignore forwarded addresses and limit by socket. Set only for a reviewed ingress topology with no bypass path; the rightmost configured proxy suffix is used. On Cloud Run without a load balancer, `1` uses the client address Google's front end appends. |

Requests are limited to 64 KiB, `GET /health` answers `{"status":"ok"}`, and each request logs
its JSON-RPC method, status and duration, never bodies or keys. With `MCP_ACCESS_TOKEN` set, every MCP request
requires that credential before merchant discovery or tool execution; in anonymous mode it requires
none. OAuth discovery is not implemented. Invalid rate settings fail at startup.

Use `/health` for Cloud Run probes: [some paths ending in `z` are reserved](https://docs.cloud.google.com/run/docs/known-issues#reserved_url_paths)
by the platform. `/healthz` remains a compatible local alias. Both health paths are local,
return only the status object, and make no registry, merchant or gateway calls.

#### Network mode: every shop on the AgenticOrg network

Set `MCP_NETWORK_DIRECTORY_URL` (for example `https://app.agenticorg.ai/api/v1/network/merchants`)
and the same endpoint serves every shop the AgenticOrg shopping network lists instead of one shop.
Its tools are `list_shops`, `search_catalog` (every shop at once, or one with `shop`),
`lookup_catalog`, `create_checkout`, `get_checkout`, `update_checkout` and `complete_checkout`; the
checkout tools take the shop's network slug, and every result names its `shop`. `complete_checkout`
is the payment hand-off: for a ready checkout it returns `continue_url` (also as `payment_link`),
the shop's own payment page, where the buyer pays. It takes only the shop and the checkout id.

A search across the network does not rank shops. It asks up to 50 of the directory's shops (it reads
up to 500), five at a time, picked and ordered at random on every search, and each shop answers with 3
products unless `request.pagination.limit` asks for more (up to 10; a cursor is not passed on). It
returns `shops_searched`, `shops_in_network` and, when more than one shop was asked,
`shops_in_random_order`. `list_shops` is shuffled too. Within each shop, products come best match
first (a whole word of the title counts most, then a whole word of the brand, category or tags, then
part of a word, then the rest). `same_products` also lists one product (the same GTIN, check digit
verified) sold by two or more shops, one offer per shop: in the currency most of the offers use, lowest
price first, then the other offers in the order the shops answered.

The buyer chooses the shop. `search_catalog` takes `exclude_shops` (shop slugs the buyer does not want)
and `only_shops` (the only shops to ask), up to 50 slugs each. Both apply before the random pick and
order, so the shops that remain are still asked in a fresh random order. The result echoes them as
`shops_excluded` and `only_shops`, and lists any slug not in the directory as `unknown_shops`. A
one-shop search (`shop`) for a shop in `exclude_shops` is refused with `shop_excluded`, and one for a shop
outside a given `only_shops` with `shop_not_in_only_shops`, before any call.
The tool description tells the AI app never to open a checkout at a shop the buyer excluded.

| Setting | Meaning |
|---|---|
| `MCP_NETWORK_DIRECTORY_URL` | The network directory (https, path ending in `/network/merchants`). The list is cached for a minute and each shop's profile for five; a failed refresh keeps the last good copy. |
| `AGENTICORG_NETWORK_SERVICE_TOKEN` | The credential the network checkout gateway accepts (at least 32 characters, from a secret). Sent only to the gateway, never to a shop. |
| `AGENTICORG_UCP_AGENT_PROFILE` | The network platform profile sent as `UCP-Agent` on catalog calls. |
| `MCP_OPENAI_APPS_CHALLENGE` | Optional. The domain-verification token the ChatGPT app directory shows the owner; served as plain text at `GET /.well-known/openai-apps-challenge`. Unset, that path is 404. |

In network mode the server introduces itself as `AgenticOrg shopping network` with the website
`https://agenticorg.ai`, two https icons and short instructions for the model (how search, checkout
and the payment hand-off work, and the privacy and terms pages), and every tool carries
`_meta.securitySchemes: [{"type": "noauth"}]`. The MCP registry entry for this hosted endpoint is
`shopping/server.json` (`io.github.mishrasanjeev/agenticorg-shopping`, a `streamable-http` remote at
`https://mcp.agenticorg.ai/mcp`), separate from this package's `server.json`; the ChatGPT app
directory package is in `shopping/openai-plugin/`.

`AGENTICORG_UCP_PROFILE_URL` and `AGENTICORG_API_KEY` are not used in network mode. Catalog calls go
to each shop's public `/ucp/catalog/*` routes with no credential, five shops at a time with a
five-second limit each; a shop that does not answer is reported under `unavailable` rather than
failing the search. Checkouts go through the gateway, which opens them in the shop's tenant for the
network platform. No tool cancels or pays: `complete_checkout` sends an empty body, and the gateway
refuses any payment instrument, decision or mandate.

Direct connector invocation is not exposed by this server. Connector records
and agent-tool records are discovery data, not proof that provider credentials,
permissions, or live accounts are configured.

Governed business cases use separate `/api/v1/governed-cases` routes. The
`business_underwriter` and `screening_disposition` case roles are not MCP
agent tools, and `list_mcp_tools` must not be interpreted as a case-execution
or human-approval catalog. Creating a case or scheduling an investigation via
the repository SDKs requires tenant enablement and server-side grant checks.
Review, withdrawal, information-request approval and case decisions require a
signed-in human; this MCP adapter accepts machine credentials and provides no
shortcut for those operations. See the [case lifecycle](../docs/governance/case-lifecycle.md).

## Company-scoped execution example

```json
{
  "agent_type": "commerce_sales_agent",
  "company_id": "00000000-0000-0000-0000-000000000001",
  "action": "buyer_discovery_preview",
  "inputs": {
    "merchant_id": "merchant_demo",
    "request_text": "show a read-only discovery preview"
  }
}
```

Identifiers and responses in this example are illustrative. Review the returned
status and evidence; do not treat a response as approval for an external action.

## SOP workflow

`create_agent_from_sop` returns a draft. A reviewer must check the proposed
instructions, tools, grants, policy thresholds, evidence, and company. If the
reviewer chooses to submit it, `deploy_agent` requires the reviewed `config` and
the target `company_id`. The repository backend creates a shadow candidate;
further promotion requires the backend's separate authorization path.

## Troubleshooting

- Confirm the client supports stdio MCP servers and inspect its own MCP logs.
- Confirm the selected endpoint, credentials, tenant, and company are correct.
- Treat an HTTP authorization or scope error as a denial; do not retry with a
  broader identity without explicit authorization.
- Use `list_mcp_tools` and connector listing only as environment-specific
  discovery, not as an availability promise.

## License

Apache License 2.0 (SPDX `Apache-2.0`); see [LICENSE](LICENSE). Copyright 2026 Orchestrum
Technologies LLP.

**This MCP server is open source and free for any use, including commercial use**, under the Apache
License 2.0. It stays Apache-2.0 after the AgenticOrg platform moved to the Orchestrum Personal Use
License 1.0 on 21 October 2026. The platform itself (the API, workers, UI and the rest of the
repository) is licensed separately: only an individual's personal use of the platform is free, and
any organisation needs a signed agreement with Orchestrum Technologies LLP; see
[COMMERCIAL-LICENSE.md](https://github.com/mishrasanjeev/agentic-org/blob/main/COMMERCIAL-LICENSE.md).
"AgenticOrg" and "Grantex" are trademarks of Orchestrum Technologies LLP; the Apache License 2.0
grants no trademark rights
([TRADEMARKS.md](https://github.com/mishrasanjeev/agentic-org/blob/main/TRADEMARKS.md)).
