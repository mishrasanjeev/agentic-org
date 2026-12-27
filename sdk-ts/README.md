# agenticorg-sdk

> AgenticOrg is owned by **Orchestrum Technologies LLP**. Inventor / Owner:
> **Sanjeev Kumar**. Contact [sanjeev@orchestrum.in](mailto:sanjeev@orchestrum.in)
> or [mishra.sanjeev@gmail.com](mailto:mishra.sanjeev@gmail.com). See
> [Ownership and contact](../docs/OWNERSHIP.md).

TypeScript SDK for AgenticOrg - run AI agents, generate agents from plain
English or SOPs, discover A2A/MCP tools, search knowledge, and create/run
workflows.

Version `0.6.0` adds Wave 4 durable hybrid runs (`client.runs`, transparent HTTP `202`
auto-follow, `Prefer: respond-async`, `Idempotency-Key`), typed errors, safe transient retries,
dual ESM+CJS `"exports"`, W3C SSE streaming with per-chunk idle timeout, and 29 resources.
Confirm that the reviewed release exists in your npm registry before installing it;
publication is separate from a repository merge. A matching backend deployment is required.

## Install

```bash
npm install agenticorg-sdk@0.6.0
```

## Quickstart

```typescript
import { AgenticOrg } from "agenticorg-sdk";

const client = new AgenticOrg({ apiKey: "your-key" });

// Run an agent by type (companyId is required for agent-type runs)
const result = await client.agents.run("ap_processor", {
  inputs: { invoice_id: "INV-001", vendor_id: "V-100" },
  companyId: "<company-uuid>",
});
console.log(result.status);     // "completed"
console.log(result.confidence); // 0.95
console.log(result.output);     // {...structured result...}

// Buyer/seller commerce discovery via the seller commerce agent
const commerce = await client.agents.run("commerce_sales_agent", {
  action: "buyer_discovery_preview",
  inputs: {
    merchant_id: "merchant_demo",
    query: "Show available laptop stands under Rs 3000",
  },
  companyId: "<company-uuid>",
});

// Generate any launchable AI-template agent from skills/tools/connectors context
const draftAgent = await client.agents.generate(
  "Create a contract intelligence agent that uses Confluence knowledge, " +
    "Jira issues, and vendor policy documents to review renewal risk.",
);

// Create agent from SOP
const sopDraft = await client.sop.parseText(`
  Step 1: Receive invoice from vendor
  Step 2: Validate GSTIN on GST portal
  Step 3: 3-way match with PO and GRN
  Step 4: If amount > 5L, escalate to CFO
`, "finance");

const reviewedConfig = {
  ...(sopDraft.config as Record<string, unknown>),
  company_id: "00000000-0000-0000-0000-000000000001",
};
// Submit only after review; the result is a shadow candidate, not a live agent.
const agent = await client.sop.deploy(reviewedConfig);

// MCP tools (for ChatGPT/Claude integration)
const tools = await client.mcp.tools();

// A2A discovery
const card = await client.a2a.agentCard();
const a2aAgents = await client.a2a.agents();

// Knowledge + workflow generation
const kb = await client.knowledge.search("vendor renewal policy", { topK: 3 });
const workflowDraft = await client.workflows.generate(
  "When a contract renewal is 30 days away, search knowledge, check Jira, " +
    "ask contract_intelligence to summarize risk, then notify vendor_manager.",
);
const workflow = await client.workflows.create({
  name: "Renewal Risk Review",
  definition: workflowDraft.workflow as Record<string, unknown>,
  domain: "ops",
});
const run = await client.workflows.run(workflow.id as string, {
  payload: { vendor_id: "V-100" },
});
```

## Authentication

```typescript
// API Key (dashboard users)
new AgenticOrg({ apiKey: "your-key" });

// Grantex Grant Token (external agents). A route needs its scope in the
// grant (e.g. agents:read), exactly as for an API key; tool scopes alone get 403.
new AgenticOrg({ grantexToken: "eyJ..." });

// Environment variable
// AGENTICORG_API_KEY=... or AGENTICORG_GRANTEX_TOKEN=...
new AgenticOrg();
```

A2A and MCP calls are scope-checked only when the deployment sets
`AGENTICORG_ROUTE_SCOPE_A2A_MCP=true` for the legacy routes. The new A2A v1
`sendMessage` route always requires `a2a:write` (or admin) for generic agent
runs; merchant-issued buyer credentials permit only non-binding seller Q&A.
Then an API key or grant needs:

| Call | Route | Scope (or `agenticorg:admin`) |
|---|---|---|
| `client.agents.run(agentType, { companyId })` | `POST /api/v1/a2a/tasks` | `a2a:write` |
| `client.mcp.call(name, args)` | `POST /api/v1/mcp/call` | `mcp:write`; `mcp:call` is accepted as its alias |

API keys created with the default scopes carry `mcp:call`, so `client.mcp.call`
keeps working, but not `a2a:write`, so a run by agent type gets `403` until the
key is replaced. `client.a2a` and `client.mcp.tools()` read public discovery
routes and need no scope. The new `extendedAgentCard()` is private.

### A2A v1 seller access (0.4.0)

```typescript
import { AgenticOrg } from "agenticorg-sdk";

const admin = new AgenticOrg({ apiKey: "tenant-admin-key" });
const approval = await admin.a2a.createBuyerAccess({
  merchantId: "merchant-123", sellerAgentId: "seller-123",
  buyerAgentId: "external-buyer-123", expiresDays: 7,
});
// Deliver approval.token securely; it is returned only once.
const buyer = new AgenticOrg({ apiKey: approval.token as string });
const card = await buyer.a2a.extendedAgentCard();
const reply = await buyer.a2a.sendMessage("Is the canvas tote available?");
await admin.a2a.revokeBuyerAccess(approval.id as string);
```

`standardAgentCard()` is public. `sendMessage(text, { agentType,
companyId })` runs a non-commerce agent only with an explicit `a2a:write`
tenant credential. These methods need the matching server migration and
ingress release and are not included in the `0.3.0` package. See
the [A2A guide](../docs/a2a-interoperability.md).

## Resources

All 29 resources are included in `0.6.0`:

| Resource | Methods |
|----------|---------|
| `client.runs` | `get(runId)`, `stream(runId, opts?)`, `wait(runId, opts?)`, `cancel(runId)` |
| `client.agents` | `list()`, `get(id)`, `run(type, opts)`, `stream(agentId, opts)`, `create(data)`, `update(id, fields)`, `delete(id)`, `pause(id)`, `resume(id)`, `retire(id)`, `promote(id)`, `generate(description, opts?)`, `delegate(agentId, body?)` |
| `client.connectors` | `list(category?)`, `get(id)`, `health(id)`, `test(id)` |
| `client.sop` | `parseText(text, domain?, llmModel?)`, `upload(file, filename, domain?)`, `deploy(config)` |
| `client.a2a` | `agentCard()`, `agents()`, `standardAgentCard()`, `extendedAgentCard()`, `sendMessage()`, `streamMessage()`, `getTask()`, `createBuyerAccess()`, `listBuyerAccess()`, `revokeBuyerAccess()` |
| `client.mcp` | `tools()`, `call(name, args?, opts?)`, `stream(method, params?, id?, sessionId?)`, `streamSse(method, params?, id?, sessionId?)` |
| `client.cases` | `submit(application, purpose, policyId?)`, `list({state?, limit?})`, `get(caseRef)`, `investigate(caseRef)` |
| `client.workflows` | `templates()`, `list()`, `generate(description)`, `create(opts)`, `get(id)`, `delete(id)`, `run(id, opts?)`, `getRun(id)`, `cancelRun(id)`, `listRuns(id)`, `validate(def)`, `graph(id)` |
| `client.knowledge` | `search()`, `supportedTypes()`, `upload()`, `documents()`, `delete()`, `health()`, `stats()` |
| `client.voice` | `status()`, `saveConfig()`, `testConnection()`, `runtimeHealth()`, `calls()`, `placeOutboundCall()`, `engines()`, `transcribe()`, `synthesize()`, `synthesizeStream()`, `createSession()`, `listSessions()`, `getSession()`, `stepUp()`, `closeSession()` |
| `client.rpa` | `scripts()`, `history()`, `run(scriptId, params?, opts?)` |
| `client.bridges` | `register()`, `list()`, `status()`, `route()`, `deregister()` |
| `client.commerce` | seller onboarding, Shopify sync, artifact cache, buyer ask, protocol adapters, mandate evidence, purchase/POS preparation |
| `client.media` | `upload(file, filename?, opts?)`, `get(assetId, opts?)`, `download(assetId, opts?)`, `delete(assetId, opts?)` |
| `client.chat` | `query(q, opts?)`, `history()`, `status()`, `listThreads()`, `createThread()`, `getThread()`, `updateThread()`, `deleteThread()`, `streamMessage()` |
| `client.memory` | `policy()`, `recall(subject, query?, limit?, opts?)`, `remember(data)`, `erase(subject, opts?)`, `prune()` |
| `client.evals` | `summary()`, `listDatasets()`, `createDataset()`, `getDataset()`, `addDatasetVersion()`, `archiveDataset()`, `runDataset()`, `listRuns()`, `compareModels()`, `getRun()` |
| `client.guardrails` | `status()`, `listRules()`, `evaluate(text, opts?)`, `check(text, stage?)`, `contentSafetyCheck(text, config?)` |
| `client.approvals` | `list(opts?)`, `listPending(opts?)`, `decide(hitlId, decision, notes?)` |
| `client.toolRegistry` | `list()`, `register()`, `check()`, `upsertHttpTool()`, `getHttpTool()`, `invokeHttpTool()`, `importOpenApi()` |
| `client.spend` | `status()`, `coverage(opts?)`, `rollups(opts?)`, `gate(period)` |
| `client.agentTeams` | `list(domain?)`, `get(teamId)`, `create(input)` |
| `client.traces` | `store(input)`, `get(runId)`, `delete(runId)` |
| `client.companies` | `list(opts?)`, `get(id)`, `create(input)`, `update(id, patch)`, `delete(id)` |
| `client.idp` | `analyse(file, filename, opts?)`, `documentTypes()`, `documents(opts?)`, `getDocument(id)`, `classifyText(text)` |
| `client.audit` | `list(opts?)`, `chain()`, `verifyChain(opts?)`, `enforce(opts?)` |
| `client.operatorOverrides` | `list(opts?)`, `status()`, `create(input)`, `release(id)` |
| `client.webhooks` | `list()` |
| `client.promptTemplates` | `list(opts?)`, `get(id)`, `create(input)`, `update(id, patch)`, `delete(id)`, `history(id)`, `render(id, values?)`, `rollback(id, historyId)` |

```typescript
const types = await client.knowledge.supportedTypes();
const document = await client.knowledge.upload(
  new Blob([scannedDocumentBytes]),
  "scanned-invoice.pdf",
);
const products = await client.commerce.products("merchant-123");
const answer = await client.commerce.ask({
  merchant_id: "merchant-123",
  question: "Which variants are fresh and in stock?",
});
const voiceRuntime = await client.voice.runtimeHealth("agent-uuid");

// Incremental SSE streaming agent run
for await (const event of client.agents.stream("agent-uuid", {
  inputs: { prompt: "Summarize open exceptions" },
})) {
  console.log(event);
}
```

`placeOutboundCall`, `rpa.run`, `bridges.route`, Shopify sync, and provider
verification are intentionally explicit because they may contact external
systems or incur charges. Purchase/POS helpers prepare handoffs; provider and
POS systems remain transaction authorities. Verify the installed npm version
and target deployment feature flags before calling opt-in endpoints.

## Governed cases

The source SDK exposes only machine-safe case calls:

```typescript
const record = await client.cases.submit(
  { legal_name: "Example Ltd", jurisdiction: "GB" },
  "aml.cdd.onboarding",
);
const scheduled = await client.cases.investigate(record.case_ref as string);
const current = await client.cases.get(record.case_ref as string);
```

`investigate()` schedules work; it does not certify a completed investigation.
The backend checks tenant enablement, role registration, the local case-purpose
allowlist and delegated tool grants before provider calls. AgenticOrg's server-side call to the
pinned Python Grantex SDK (`grantex==0.10.1`) passes no case id or purpose on that path, so
token-level case purpose and per-case caps are not checked there. Human-only decisions, withdrawal, screening review and
information-request approval are not exposed through this API-key/agent-token
client or the MCP agent catalog. See the [case lifecycle](../docs/governance/case-lifecycle.md)
and [SDK contract test](test/sdk-contract-smoke.mjs).

## License

Apache License 2.0 (SPDX `Apache-2.0`); see [LICENSE](LICENSE). Copyright 2026 Orchestrum
Technologies LLP.

**This TypeScript SDK is open source and free for any use, including commercial use**, under the Apache
License 2.0. It stays Apache-2.0 after the AgenticOrg platform moved to the Orchestrum Personal Use
License 1.0 on 21 October 2026. The platform itself (the API, workers, UI and the rest of the
repository) is licensed separately: only an individual's personal use of the platform is free, and
any organisation needs a signed agreement with Orchestrum Technologies LLP; see
[COMMERCIAL-LICENSE.md](https://github.com/mishrasanjeev/agentic-org/blob/main/COMMERCIAL-LICENSE.md).
"AgenticOrg" and "Grantex" are trademarks of Orchestrum Technologies LLP; the Apache License 2.0
grants no trademark rights
([TRADEMARKS.md](https://github.com/mishrasanjeev/agentic-org/blob/main/TRADEMARKS.md)).
