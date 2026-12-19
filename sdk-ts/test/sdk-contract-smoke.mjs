import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { AgenticOrg, toAgentRunResult } = require("../dist/index.js");

const calls = [];

globalThis.fetch = async (url, init = {}) => {
  const parsed = new URL(url);
  let body;
  if (init.body instanceof FormData) {
    body = Object.fromEntries(init.body.entries());
  } else if (init.body) {
    body = JSON.parse(String(init.body));
  }
  calls.push({
    method: init.method || "GET",
    path: parsed.pathname,
    params: Object.fromEntries(parsed.searchParams.entries()),
    body,
    authorization: init.headers?.Authorization || init.headers?.authorization,
  });

  const json = (payload, status = 200) =>
    new Response(JSON.stringify(payload), {
      status,
      headers: { "content-type": "application/json" },
    });

  if (parsed.pathname === "/api/v1/connectors") {
    return json({ items: [{ id: "registry-confluence", category: "ops" }] });
  }
  if (parsed.pathname === "/api/v1/connectors/connector_ts_1/health") return json({ status: "healthy" });
  if (parsed.pathname === "/api/v1/connectors/connector_ts_1/test") return json({ ok: true });
  if (parsed.pathname === "/api/v1/agents/generate") {
    return json({
      suggestions: [
        {
          agent_type: "contract_intelligence",
          domain: "ops",
          suggested_tools: ["search_content_fulltext", "create_page"],
        },
      ],
      deployed: { agent_id: "agent_shadow_ts", status: "shadow" },
    });
  }
  if (parsed.pathname === "/api/v1/a2a/tasks") {
    assert.equal(body.company_id, "11111111-1111-4111-8111-111111111111", "a2a/tasks must carry company_id");
    return json({
      run_id: "a2a_ts_1",
      status: "completed",
      agent_type: body.agent_type,
      output: { commerce_response: { status: "preview_only" } },
      confidence: 0.92,
      runtime: "a2a",
      tool_calls: [{ tool: "grantex_commerce:buyer_discovery_preview" }],
    });
  }
  if (parsed.pathname === "/api/v1/a2a/agent-card") {
    return json({ name: "AgenticOrg Agent Platform", skills: [{ id: "commerce_sales_agent" }] });
  }
  if (parsed.pathname === "/api/v1/a2a/agents") {
    return json({ agents: [{ id: "commerce_sales_agent" }] });
  }
  if (parsed.pathname === "/.well-known/agent-card.json") {
    return json({ supportedInterfaces: [{ protocolBinding: "HTTP+JSON", protocolVersion: "1.0" }] });
  }
  if (parsed.pathname === "/api/v1/a2a/extendedAgentCard") {
    return json({ skills: [{ id: "seller_commerce_query" }] });
  }
  if (parsed.pathname === "/api/v1/a2a/message:send") {
    assert.equal(body.message.role, "ROLE_USER");
    assert.equal(body.message.parts[0].text, "Canvas Tote");
    assert.ok(body.message.messageId);
    assert.equal(init.headers["Content-Type"], "application/a2a+json");
    assert.equal(init.headers["A2A-Version"], "1.0");
    return json({ message: { role: "ROLE_AGENT", parts: [{ text: "Canvas Tote snapshot" }] } });
  }
  if (parsed.pathname === "/api/v1/a2a/commerce/buyer-access" && init.method === "POST") {
    assert.equal(body.buyer_agent_id, "outside-agent-1");
    return json({ id: "access-ts-1", token: "issued-once" });
  }
  if (parsed.pathname === "/api/v1/a2a/commerce/buyer-access/access-ts-1" && init.method === "DELETE") {
    return json({ id: "access-ts-1", status: "revoked" });
  }
  if (parsed.pathname === "/api/v1/mcp/tools") {
    return json({ tools: [{ name: "agenticorg_commerce_sales_agent", inputSchema: { type: "object" } }] });
  }
  if (parsed.pathname === "/api/v1/mcp/call") {
    return json({ content: [{ type: "text", text: "Status: completed" }], isError: false });
  }
  const caseRef = "case_" + "a".repeat(24);
  if (parsed.pathname === "/api/v1/governed-cases" && init.method === "POST") {
    assert.deepEqual(body, {
      application: { legal_name: "Example Ltd", jurisdiction: "GB" },
      purpose: "aml.cdd.onboarding",
      policy_id: "uk_onboarding",
    });
    return json({ case_ref: caseRef, state: "submitted" }, 201);
  }
  if (parsed.pathname === "/api/v1/governed-cases" && !init.method) {
    if (parsed.searchParams.get("state") === "denied") {
      return json({ error: { reason: "governed_cases_disabled" } }, 403);
    }
    assert.deepEqual(Object.fromEntries(parsed.searchParams), { limit: "10", state: "submitted" });
    return json({ cases: [{ case_ref: caseRef }] });
  }
  if (parsed.pathname === `/api/v1/governed-cases/${caseRef}`) {
    return json({ case: { case_id: caseRef } });
  }
  if (parsed.pathname === `/api/v1/governed-cases/${caseRef}/investigate`) {
    return json({ status: "investigation_scheduled" }, 202);
  }
  if (parsed.pathname === "/api/v1/knowledge/search") {
    return json({
      results: [{ chunk_text: "KB result", score: 0.91, document_name: "contract-kb.md" }],
    });
  }
  if (parsed.pathname === "/api/v1/knowledge/supported-types") {
    return json({ extensions: ["pdf", "png", "docx"], ocr: true });
  }
  if (parsed.pathname === "/api/v1/knowledge/upload") {
    return json({ document_id: "doc_ts_1", filename: body.file.name, status: "processing" }, 201);
  }
  if (parsed.pathname === "/api/v1/knowledge/documents/doc_ts_1" && init.method === "DELETE") {
    return json({ document_id: "doc_ts_1", status: "deleted" });
  }
  if (parsed.pathname === "/api/v1/knowledge/documents") {
    return json({ items: [{ document_id: "doc_ts_1" }], total: 1 });
  }
  if (parsed.pathname === "/api/v1/knowledge/health") return json({ effective_mode: "pgvector" });
  if (parsed.pathname === "/api/v1/knowledge/stats") return json({ total_documents: 1 });
  if (parsed.pathname === "/api/v1/voice/status") return json({ configured: true, runtime_status: "ready" });
  if (parsed.pathname === "/api/v1/voice/config") return json({ runtime_status: "ready", credentials: {} });
  if (parsed.pathname === "/api/v1/voice/test-connection") return json({ ok: true });
  if (parsed.pathname === "/api/v1/voice/runtime/health") return json({ status: "ready" });
  if (parsed.pathname === "/api/v1/voice/calls/outbound") return json({ id: "call_ts_1", status: "queued" });
  if (parsed.pathname === "/api/v1/voice/calls") return json([{ id: "call_ts_1" }]);
  if (parsed.pathname === "/api/v1/rpa/scripts/builtin-gst-portal/run") return json({ id: "rpa_ts_1", status: "completed" });
  if (parsed.pathname === "/api/v1/rpa/scripts") return json([{ id: "builtin-gst-portal" }]);
  if (parsed.pathname === "/api/v1/rpa/history") return json([{ id: "rpa_ts_1" }]);
  if (parsed.pathname === "/api/v1/bridge/register") return json({ bridge_id: "bridge_ts_1", bridge_token: "masked-test" });
  if (parsed.pathname === "/api/v1/bridge/bridge_ts_1/status") return json({ bridge_id: "bridge_ts_1", connected: false });
  if (parsed.pathname === "/api/v1/bridge/bridge_ts_1" && init.method === "DELETE") return json({ bridge_id: "bridge_ts_1", status: "deregistered" });
  if (parsed.pathname === "/api/v1/bridge/route/tally") return json({ status: "completed" });
  if (parsed.pathname === "/api/v1/bridge/list") return json([{ bridge_id: "bridge_ts_1" }]);
  if (parsed.pathname === "/api/v1/commerce/runtime/seller-agents/onboarding-packets") return json({ packet_id: "packet_ts_1" });
  if (parsed.pathname === "/api/v1/commerce/runtime/seller-agents/onboarding-packets/packet_ts_1") return json({ packet_id: "packet_ts_1" });
  if (parsed.pathname === "/api/v1/commerce/runtime/seller-agents/connectors/shopify/credentials") return json({ status: "configured" });
  if (parsed.pathname === "/api/v1/commerce/runtime/seller-agents/connectors/shopify/status") return json({ status: "configured" });
  if (parsed.pathname === "/api/v1/commerce/runtime/seller-agents/shopify/sync") return json({ status: "read_only_sync_queued" });
  if (parsed.pathname === "/api/v1/commerce/runtime/authority/grantex/request") return json({ status: "prepared" });
  if (parsed.pathname === "/api/v1/commerce/runtime/artifacts/cache") return json({ cached: 1 });
  if (parsed.pathname === "/api/v1/commerce/runtime/buyer-sessions/ask") return json({ status: "answered_from_cache" });
  if (parsed.pathname === "/api/v1/commerce/runtime/products") return json({ products: [{ id: "product_ts_1" }] });
  if (parsed.pathname === "/api/v1/commerce/runtime/protocol-adapters") return json({ adapters: ["schema_org"] });
  if (parsed.pathname === "/api/v1/commerce/runtime/protocol-adapters/schema_org") return json({ surface: "schema_org" });
  if (parsed.pathname === "/api/v1/commerce/runtime/bridges/surfaces") return json({ surfaces: ["mcp", "a2a"] });
  if (parsed.pathname === "/api/v1/commerce/runtime/providers/plural-pine/mandate-capability/verify") return json({ capability_verified: true, allowed_to_execute: false });
  if (parsed.pathname === "/api/v1/commerce/runtime/purchase/prepare") return json({ status: "prepared", allowed_to_execute: false });
  if (parsed.pathname === "/api/v1/commerce/runtime/pos/offline/readiness") return json({ status: "ready", allowed_to_execute: false });
  if (parsed.pathname === "/api/v1/commerce/runtime/pos/offline/handoffs") return json({ handoff_id: "handoff_ts_1" });
  if (parsed.pathname === "/api/v1/commerce/runtime/pos/offline/confirmations") return json({ status: "recorded" });
  if (parsed.pathname === "/api/v1/commerce/runtime/pos/offline/simulator/confirm") return json({ status: "simulated" });
  if (parsed.pathname === "/api/v1/workflows/templates") {
    return json({ items: [{ id: "tpl-contract-renewal", domain: "ops" }] });
  }
  if (parsed.pathname === "/api/v1/workflows/generate") {
    return json({
      workflow: {
        name: "Contract Workflow",
        steps: [{ id: "search_kb", type: "agent", agent_type: "contract_intelligence" }],
      },
      deployed: false,
      workflow_id: null,
    });
  }
  if (parsed.pathname === "/api/v1/workflows") {
    return json({ workflow_id: "wf_ts_1", name: body.name, version: body.version });
  }
  if (parsed.pathname === "/api/v1/workflows/wf_ts_1/run") {
    return json({ run_id: "run_ts_1", status: "running" });
  }
  if (parsed.pathname === "/api/v1/workflows/runs/run_ts_1") {
    return json({ run_id: "run_ts_1", status: "completed", steps: [{ step_id: "search_kb" }] });
  }
  if (parsed.pathname === "/api/v1/workflows/runs/run_ts_1/cancel") {
    return json({ run_id: "run_ts_1", status: "cancel_requested" });
  }
  if (parsed.pathname === "/api/v1/agents/agent_ts_1/run:stream") {
    const encoder = new TextEncoder();
    const stream = new ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode("id: 1\nevent: text.delta\ndata: {\"delta\":\"Hel"));
        controller.enqueue(encoder.encode("lo \"}\n\nid: 2\nevent: run.completed\ndata: {\"status\":\"completed\"}\n\n"));
        controller.close();
      },
    });
    return new Response(stream, {
      status: 200,
      headers: { "content-type": "text/event-stream" },
    });
  }
  if (parsed.pathname === "/api/v1/agents/agent_ts_1/delegate") {
    return json({ delegated: true, agent_id: "agent_ts_1" });
  }
  if (parsed.pathname === "/api/v1/sop/upload") {
    return json({ status: "parsed", config: { name: "Uploaded SOP" } });
  }
  if (parsed.pathname === "/api/v1/a2a/message:stream") {
    return new Response('event: text.delta\ndata: {"delta":"tote"}\n\n', {
      status: 200,
      headers: { "content-type": "text/event-stream" },
    });
  }
  if (parsed.pathname === "/api/v1/a2a/tasks/task_ts_1") {
    return json({ id: "task_ts_1", status: "completed" });
  }
  if (parsed.pathname === "/api/v1/a2a/commerce/buyer-access" && (init.method || "GET") === "GET") {
    return json({ items: [{ access_id: "access-ts-1", merchant_id: parsed.searchParams.get("merchant_id") }] });
  }
  if (parsed.pathname === "/api/v1/mcp/stream") {
    return json({ jsonrpc: "2.0", id: body.id, result: { tools: [] } });
  }
  if (parsed.pathname === "/api/v1/voice/engines") {
    return json({ stt: ["deepgram"], tts: ["sarvam"] });
  }
  if (parsed.pathname === "/api/v1/voice/transcribe") {
    return json({ text: "hello world", language: "en-IN" });
  }
  if (parsed.pathname === "/api/v1/voice/synthesize:stream") {
    if (body.response_mode === "sse") {
      return new Response('event: audio.chunk\ndata: {"seq":1}\n\n', {
        status: 200,
        headers: { "content-type": "text/event-stream" },
      });
    }
    return new Response(new Uint8Array([1, 2, 3, 4]), {
      status: 200,
      headers: { "content-type": "audio/mpeg" },
    });
  }
  if (parsed.pathname === "/api/v1/voice/sessions" && init.method === "POST") {
    assert.equal(body.transport, "websocket");
    assert.equal(body.engine_mode, "cascaded_governed");
    assert.equal(body.language, "en-IN");
    return json({ id: "vs_ts_1", session_id: "vs_ts_1", transport: body.transport }, 201);
  }
  if (parsed.pathname === "/api/v1/voice/sessions" && (init.method || "GET") === "GET") {
    return json({ sessions: [{ id: "vs_ts_1" }] });
  }
  if (parsed.pathname === "/api/v1/voice/sessions/vs_ts_1") {
    return json({ id: "vs_ts_1", status: "active" });
  }
  if (parsed.pathname === "/api/v1/voice/sessions/vs_ts_1/step-up") {
    return json({ id: "vs_ts_1", grant_status: "verified" });
  }
  if (parsed.pathname === "/api/v1/voice/sessions/vs_ts_1/close") {
    return json({ id: "vs_ts_1", status: "closed" });
  }
  if (parsed.pathname === "/api/v1/media/uploads") {
    return json({ asset_id: "asset_ts_1", filename: body.file.name }, 201);
  }
  if (parsed.pathname === "/api/v1/media/asset_ts_1" && (init.method || "GET") === "GET") {
    return json({ asset_id: "asset_ts_1", mime_type: "application/pdf" });
  }
  if (parsed.pathname === "/api/v1/media/asset_ts_1/content") {
    return new Response(new Uint8Array([9, 8, 7]), {
      status: 200,
      headers: { "content-type": "application/pdf" },
    });
  }
  if (parsed.pathname === "/api/v1/media/asset_ts_1" && init.method === "DELETE") {
    return new Response(null, { status: 204 });
  }
  if (parsed.pathname === "/api/v1/chat/query") {
    return json({ answer: "Runway is 14 months", agent: "cfo", confidence: 0.9, domain: "finance" });
  }
  if (parsed.pathname === "/api/v1/chat/history") {
    return json({ messages: [] });
  }
  if (parsed.pathname === "/api/v1/chat/status") {
    return json({ enabled: true });
  }
  if (parsed.pathname === "/api/v1/chat/threads" && (init.method || "GET") === "GET") {
    return json({ threads: [{ id: "th_ts_1" }] });
  }
  if (parsed.pathname === "/api/v1/chat/threads" && init.method === "POST") {
    return json({ id: "th_ts_1", title: body.title }, 201);
  }
  if (parsed.pathname === "/api/v1/chat/threads/th_ts_1" && (init.method || "GET") === "GET") {
    return json({ id: "th_ts_1", messages: [] });
  }
  if (parsed.pathname === "/api/v1/chat/threads/th_ts_1" && init.method === "PATCH") {
    return json({ id: "th_ts_1", pinned: body.pinned });
  }
  if (parsed.pathname === "/api/v1/chat/threads/th_ts_1" && init.method === "DELETE") {
    return json({ deleted: true });
  }
  if (parsed.pathname === "/api/v1/chat/threads/th_ts_1/messages:stream") {
    return new Response('event: text.delta\ndata: {"delta":"ok"}\n\n', {
      status: 200,
      headers: { "content-type": "text/event-stream" },
    });
  }
  if (parsed.pathname === "/api/v1/memory/policy") {
    return json({ enabled: true, default_retention_days: 90 });
  }
  if (parsed.pathname === "/api/v1/memory" && (init.method || "GET") === "GET") {
    return json({ subject: parsed.searchParams.get("subject"), entries: [{ content: "Net 30 terms" }], total: 1 });
  }
  if (parsed.pathname === "/api/v1/memory" && init.method === "POST") {
    return json({ id: "mem_ts_1", subject: body.subject, content: body.content }, 201);
  }
  if (parsed.pathname === "/api/v1/memory" && init.method === "DELETE") {
    return json({ erased: 1 });
  }
  if (parsed.pathname === "/api/v1/memory/prune") {
    return json({ pruned: 0 });
  }
  if (parsed.pathname === "/api/v1/evals") {
    return json({ agents: [] });
  }
  if (parsed.pathname === "/api/v1/eval-datasets" && (init.method || "GET") === "GET") {
    return json({ enabled: true, datasets: [{ id: "ds_ts_1" }], limits: {} });
  }
  if (parsed.pathname === "/api/v1/eval-datasets" && init.method === "POST") {
    return json({ id: "ds_ts_1", name: body.name }, 201);
  }
  if (parsed.pathname === "/api/v1/eval-datasets/ds_ts_1" && (init.method || "GET") === "GET") {
    return json({ id: "ds_ts_1", name: "smoke" });
  }
  if (parsed.pathname === "/api/v1/eval-datasets/ds_ts_1/versions") {
    return json({ version: 2 }, 201);
  }
  if (parsed.pathname === "/api/v1/eval-datasets/ds_ts_1" && init.method === "DELETE") {
    return json({ archived: true });
  }
  if (parsed.pathname === "/api/v1/eval-datasets/ds_ts_1/run") {
    return json({ run_id: "eval_run_1", status: "completed" });
  }
  if (parsed.pathname === "/api/v1/eval-datasets/ds_ts_1/runs") {
    return json({ runs: [{ id: "eval_run_1" }] });
  }
  if (parsed.pathname === "/api/v1/eval-datasets/ds_ts_1/compare") {
    return json({ models: [] });
  }
  if (parsed.pathname === "/api/v1/eval-runs/eval_run_1") {
    return json({ id: "eval_run_1", status: "completed" });
  }
  if (parsed.pathname === "/api/v1/guardrails/status") {
    return json({ enabled: true });
  }
  if (parsed.pathname === "/api/v1/guardrails/rules") {
    return json({ rules: [] });
  }
  if (parsed.pathname === "/api/v1/guardrails/evaluate") {
    assert.ok(body.stage, "guardrails/evaluate must send stage");
    return json({ action: "allow", findings: [] });
  }
  if (parsed.pathname === "/api/v1/content-safety/check") {
    return json({ safe: true, issues: [], scores: {} });
  }
  if (parsed.pathname === "/api/v1/approvals") {
    return json({ items: [{ id: "hitl_ts_1" }], total: 1 });
  }
  if (parsed.pathname === "/api/v1/approvals/hitl_ts_1/decide") {
    return json({ id: "hitl_ts_1", status: "approved" });
  }
  if (parsed.pathname === "/api/v1/tools/registry" && (init.method || "GET") === "GET") {
    return json({ registrations: [{ name: "python_sandbox_run" }], total: 1 });
  }
  if (parsed.pathname === "/api/v1/tools/registry" && init.method === "POST") {
    return json({ name: body.name }, 201);
  }
  if (parsed.pathname === "/api/v1/tools/registry/check") {
    return json({ valid: true, name: parsed.searchParams.get("name") });
  }
  if (parsed.pathname === "/api/v1/tools/registry-http/hook_ts_1" && init.method === "PUT") {
    return json({ name: "hook_ts_1" });
  }
  if (parsed.pathname === "/api/v1/tools/registry-http/hook_ts_1" && (init.method || "GET") === "GET") {
    return json({ name: "hook_ts_1", url: "https://api.example/hook" });
  }
  if (parsed.pathname === "/api/v1/tools/registry-http/hook_ts_1/invoke") {
    return json({ ok: true });
  }
  if (parsed.pathname === "/api/v1/tools/registry-openapi/import") {
    return json({ imported: 1, name_prefix: body.name_prefix }, 201);
  }
  if (parsed.pathname === "/api/v1/spend/status") {
    return json({ status: "within_budget" });
  }
  if (parsed.pathname === "/api/v1/spend/coverage") {
    assert.ok(parsed.searchParams.get("start"), "spend/coverage requires start");
    assert.ok(parsed.searchParams.get("end"), "spend/coverage requires end");
    return json({ priced_ratio: 1.0 });
  }
  if (parsed.pathname === "/api/v1/spend/rollups") {
    assert.ok(parsed.searchParams.get("start"));
    assert.ok(parsed.searchParams.get("end"));
    return json({ rows: [] });
  }
  if (parsed.pathname === "/api/v1/spend/gate") {
    return json({ period: parsed.searchParams.get("period"), pass: true });
  }
  if (parsed.pathname === "/api/v1/agent-teams" && (init.method || "GET") === "GET") {
    return json({ items: [{ team_id: "team_ts_1" }], total: 1 });
  }
  if (parsed.pathname === "/api/v1/agent-teams" && init.method === "POST") {
    return json({ team_id: "team_ts_1", name: body.name }, 201);
  }
  if (parsed.pathname === "/api/v1/agent-teams/team_ts_1") {
    return json({ team_id: "team_ts_1", name: "Finance Ops" });
  }
  if (parsed.pathname === "/api/v1/traces/vault" && init.method === "POST") {
    return json({ run_id: body.run_id, stored: true }, 201);
  }
  if (parsed.pathname === "/api/v1/traces/vault/run_trace_1" && (init.method || "GET") === "GET") {
    return json({ run_id: "run_trace_1", payload: { ok: true } });
  }
  if (parsed.pathname === "/api/v1/traces/vault/run_trace_1" && init.method === "DELETE") {
    return json({ deleted: 1 });
  }
  return json({ error: `unhandled ${parsed.pathname}` }, 404);
};

const legacy = toAgentRunResult({
  id: "legacy_a2a",
  status: "completed",
  result: { output: { ok: true }, confidence: 0.8 },
});
assert.equal(legacy.run_id, "legacy_a2a");
assert.deepEqual(legacy.output, { ok: true });
assert.equal(legacy.confidence, 0.8);

const client = new AgenticOrg({ apiKey: "sdk-ts-test-key", baseUrl: "https://agenticorg.test" });

assert.equal((await client.connectors.list("ops"))[0].id, "registry-confluence");
assert.equal((await client.connectors.health("connector_ts_1")).status, "healthy");
assert.equal((await client.connectors.test("connector_ts_1")).ok, true);
assert.equal((await client.a2a.agentCard()).skills[0].id, "commerce_sales_agent");
assert.equal((await client.a2a.agents())[0].id, "commerce_sales_agent");
assert.equal((await client.a2a.standardAgentCard()).supportedInterfaces[0].protocolVersion, "1.0");
assert.equal((await client.a2a.extendedAgentCard()).skills[0].id, "seller_commerce_query");
assert.equal((await client.a2a.sendMessage("Canvas Tote")).message.parts[0].text, "Canvas Tote snapshot");
assert.equal((await client.a2a.createBuyerAccess({
  merchantId: "merchant-ts-1", sellerAgentId: "seller-ts-1", buyerAgentId: "outside-agent-1",
})).token, "issued-once");
assert.equal((await client.a2a.revokeBuyerAccess("access-ts-1")).status, "revoked");
assert.equal((await client.mcp.tools())[0].name, "agenticorg_commerce_sales_agent");

const generatedAgent = await client.agents.generate("Create a contract intelligence agent.", { deploy: true });
assert.equal(generatedAgent.deployed.status, "shadow");

await assert.rejects(
  client.agents.run("commerce_sales_agent", { action: "discover" }),
  /companyId is required/,
);
const commerceRun = await client.agents.run("commerce_sales_agent", {
  action: "discover",
  inputs: { merchant_id: "mch_C6W3" },
  companyId: "11111111-1111-4111-8111-111111111111",
});
assert.equal(commerceRun.status, "completed");
assert.equal(commerceRun.agent_type, "commerce_sales_agent");
assert.equal(commerceRun.output.commerce_response.status, "preview_only");
assert.equal(commerceRun.tool_calls[0].tool, "grantex_commerce:buyer_discovery_preview");

assert.equal((await client.mcp.call("agenticorg_commerce_sales_agent", { inputs: {} })).isError, false);
const caseRef = "case_" + "a".repeat(24);
assert.equal((await client.cases.submit(
  { legal_name: "Example Ltd", jurisdiction: "GB" },
  "aml.cdd.onboarding",
  "uk_onboarding",
)).case_ref, caseRef);
assert.equal((await client.cases.list({ state: "submitted", limit: 10 }))[0].case_ref, caseRef);
assert.equal((await client.cases.get(caseRef)).case.case_id, caseRef);
assert.equal((await client.cases.investigate(caseRef)).status, "investigation_scheduled");
await assert.rejects(client.cases.get("../decision"), /caseRef must be/);
await assert.rejects(client.cases.list({ limit: 201 }), /limit must be/);
await assert.rejects(client.cases.list({ state: "denied" }), /HTTP 403/);
assert.equal("decide" in client.cases, false);
assert.equal((await client.knowledge.search("renewal policy", { topK: 1 }))[0].document_name, "contract-kb.md");
assert.equal((await client.knowledge.supportedTypes()).ocr, true);
const uploaded = await client.knowledge.upload(new Blob(["scanned invoice"]), "invoice.png");
assert.equal(uploaded.document_id, "doc_ts_1");
const uploadCall = calls.find((call) => call.path === "/api/v1/knowledge/upload");
assert.deepEqual(uploadCall.params, { replace: "false", allow_duplicate: "false" });
assert.equal((await client.knowledge.documents()).total, 1);
assert.equal((await client.knowledge.health()).effective_mode, "pgvector");
assert.equal((await client.knowledge.stats()).total_documents, 1);
assert.equal((await client.knowledge.delete("doc_ts_1")).status, "deleted");
assert.equal((await client.voice.status()).runtime_status, "ready");
assert.equal((await client.voice.saveConfig({ provider: "mock" })).runtime_status, "ready");
assert.equal((await client.voice.testConnection("mock", { token: "synthetic" })).ok, true);
assert.equal((await client.voice.runtimeHealth("agent_ts_1")).status, "ready");
assert.equal((await client.voice.calls("agent_ts_1"))[0].id, "call_ts_1");
assert.equal((await client.voice.placeOutboundCall("agent_ts_1", "+919999999999")).status, "queued");
assert.equal((await client.rpa.scripts())[0].id, "builtin-gst-portal");
assert.equal((await client.rpa.history())[0].id, "rpa_ts_1");
assert.equal((await client.rpa.run("builtin-gst-portal")).status, "completed");
const bridge = await client.bridges.register({ tenant_id: "tenant_ts_1", connector_type: "tally" });
assert.equal((await client.bridges.status(bridge.bridge_id)).connected, false);
assert.equal((await client.bridges.list())[0].bridge_id, "bridge_ts_1");
assert.equal((await client.bridges.route("tally", { bridge_id: bridge.bridge_id })).status, "completed");
assert.equal((await client.bridges.deregister(bridge.bridge_id)).status, "deregistered");
const packet = await client.commerce.createOnboardingPacket({ merchant_id: "merchant_ts_1" });
assert.equal((await client.commerce.onboardingPacket(packet.packet_id)).packet_id, "packet_ts_1");
assert.equal((await client.commerce.configureShopify({ merchant_id: "merchant_ts_1" })).status, "configured");
assert.equal((await client.commerce.shopifyStatus("merchant_ts_1")).status, "configured");
assert.equal((await client.commerce.syncShopify({ packet_id: "packet_ts_1" })).status, "read_only_sync_queued");
assert.equal((await client.commerce.requestGrantexAuthority({ packet_id: "packet_ts_1" })).status, "prepared");
assert.equal((await client.commerce.cacheArtifacts([{ artifact_id: "artifact_ts_1" }])).cached, 1);
assert.equal((await client.commerce.products("merchant_ts_1")).products[0].id, "product_ts_1");
assert.equal((await client.commerce.ask({ merchant_id: "merchant_ts_1", question: "What is fresh?" })).status, "answered_from_cache");
assert.equal(
  (await client.commerce.protocolAdapters("merchant_ts_1", "seller_ts_1")).adapters[0],
  "schema_org",
);
assert.equal(
  (await client.commerce.protocolAdapter("schema_org", "merchant_ts_1", "seller_ts_1")).surface,
  "schema_org",
);
assert.equal((await client.commerce.bridgeSurfaces()).surfaces[0], "mcp");
assert.equal((await client.commerce.verifyMandateCapability({ merchant_id: "merchant_ts_1" })).allowed_to_execute, false);
assert.equal((await client.commerce.preparePurchase({ merchant_id: "merchant_ts_1" })).allowed_to_execute, false);
assert.equal((await client.commerce.offlinePosReadiness()).allowed_to_execute, false);
assert.equal((await client.commerce.createOfflinePosHandoff({ merchant_id: "merchant_ts_1" })).handoff_id, "handoff_ts_1");
assert.equal((await client.commerce.confirmOfflinePosHandoff({ handoff_id: "handoff_ts_1" })).status, "recorded");
assert.equal((await client.commerce.simulateOfflinePosConfirmation({ handoff_id: "handoff_ts_1" })).status, "simulated");
assert.equal((await client.workflows.templates("ops"))[0].id, "tpl-contract-renewal");
assert.equal(
  (await client.workflows.generate("Search the KB and open a Jira issue.")).workflow.steps[0].agent_type,
  "contract_intelligence",
);

const workflow = await client.workflows.create({
  name: "Contract Workflow",
  domain: "ops",
  triggerType: "manual",
  definition: {
    steps: [
      {
        id: "search_kb",
        type: "agent",
        agent_type: "contract_intelligence",
        authorized_tools: ["search_content_fulltext"],
        knowledge_sources: ["kb_contracts"],
      },
    ],
  },
});
const run = await client.workflows.run(workflow.workflow_id, { payload: { contract_id: "CTR-1" } });
assert.equal((await client.workflows.getRun(run.run_id)).status, "completed");
assert.equal((await client.workflows.cancelRun(run.run_id)).status, "cancel_requested");

const streamedEvents = [];
for await (const ev of client.agents.stream("agent_ts_1", {
  action: "query",
  inputs: { query: "hi" },
  replayRunId: "run_prev",
  afterSeq: 1,
  lastEventId: "1",
})) {
  streamedEvents.push(ev);
}
assert.equal(streamedEvents.length, 2);
assert.equal(streamedEvents[0].event, "text.delta");
assert.equal(streamedEvents[0].id, "1");
assert.equal(streamedEvents[0].data.delta, "Hello ");
assert.equal(streamedEvents[1].data.status, "completed");

assert.equal((await client.agents.delegate("agent_ts_1", { scopes: ["finance:read"] })).delegated, true);
assert.equal((await client.sop.upload(new Blob(["sop-text"]), "sop.md", "finance")).status, "parsed");
const a2aEvents = [];
for await (const ev of client.a2a.streamMessage("Canvas Tote")) a2aEvents.push(ev);
assert.equal(a2aEvents[0].data.delta, "tote");
assert.equal((await client.a2a.getTask("task_ts_1")).status, "completed");
assert.equal((await client.a2a.listBuyerAccess("merchant-ts-1")).items[0].access_id, "access-ts-1");
assert.equal((await client.mcp.stream("tools/list")).jsonrpc, "2.0");

assert.equal((await client.voice.engines()).stt[0], "deepgram");
assert.equal((await client.voice.transcribe(new Blob(["wav"]), "clip.wav")).text, "hello world");
assert.equal((await client.voice.synthesize("Namaste")).byteLength, 4);
const ttsEvents = [];
for await (const ev of client.voice.synthesizeStream("Namaste")) ttsEvents.push(ev);
assert.equal(ttsEvents[0].data.seq, 1);
assert.equal((await client.voice.createSession({ agentId: "agent_ts_1" })).session_id, "vs_ts_1");
assert.equal((await client.voice.listSessions({ agentId: "agent_ts_1" })).sessions[0].id, "vs_ts_1");
assert.equal((await client.voice.getSession("vs_ts_1")).status, "active");
assert.equal((await client.voice.stepUp("vs_ts_1", { action: "verify_grant", grantToken: "tok" })).grant_status, "verified");
assert.equal((await client.voice.closeSession("vs_ts_1", { saveRecordingToVault: true })).status, "closed");

const mediaUploaded = await client.media.upload(new Blob(["pdf-bytes"]), "brief.pdf");
assert.equal(mediaUploaded.asset_id, "asset_ts_1");
assert.equal((await client.media.get("asset_ts_1")).mime_type, "application/pdf");
assert.equal((await client.media.download("asset_ts_1")).byteLength, 3);
assert.deepEqual(await client.media.delete("asset_ts_1"), {});

assert.equal((await client.chat.query("What is our runway?")).domain, "finance");
assert.deepEqual((await client.chat.history()).messages, []);
assert.equal((await client.chat.status()).enabled, true);
assert.equal((await client.chat.createThread({ title: "Q4 Review" })).id, "th_ts_1");
assert.equal((await client.chat.listThreads()).threads[0].id, "th_ts_1");
assert.equal((await client.chat.getThread("th_ts_1")).id, "th_ts_1");
assert.equal((await client.chat.updateThread("th_ts_1", { pinned: true })).pinned, true);
const chatEvents = [];
for await (const ev of client.chat.streamMessage("th_ts_1", { query: "hi" })) chatEvents.push(ev);
assert.equal(chatEvents[0].data.delta, "ok");
assert.equal((await client.chat.deleteThread("th_ts_1")).deleted, true);

assert.equal((await client.memory.policy()).enabled, true);
assert.equal((await client.memory.remember({ subject: "user:u1", content: "Net 30 terms" })).id, "mem_ts_1");
assert.equal((await client.memory.recall("user:u1", "terms")).entries[0].content, "Net 30 terms");
assert.equal((await client.memory.erase("user:u1")).erased, 1);
assert.equal((await client.memory.prune()).pruned, 0);

assert.deepEqual((await client.evals.summary()).agents, []);
assert.equal((await client.evals.listDatasets()).datasets[0].id, "ds_ts_1");
assert.equal((await client.evals.createDataset({ name: "smoke", cases: [{ input: "hi" }] })).id, "ds_ts_1");
assert.equal((await client.evals.getDataset("ds_ts_1")).name, "smoke");
assert.equal((await client.evals.addDatasetVersion("ds_ts_1", { cases: [{ input: "v2" }] })).version, 2);
assert.equal((await client.evals.runDataset("ds_ts_1", { model: "gpt-4o-mini" })).run_id, "eval_run_1");
assert.equal((await client.evals.listRuns("ds_ts_1")).runs[0].id, "eval_run_1");
assert.deepEqual((await client.evals.compareModels("ds_ts_1")).models, []);
assert.equal((await client.evals.getRun("eval_run_1")).status, "completed");
assert.equal((await client.evals.archiveDataset("ds_ts_1")).archived, true);

assert.equal((await client.guardrails.status()).enabled, true);
assert.deepEqual((await client.guardrails.listRules()).rules, []);
assert.equal((await client.guardrails.evaluate("hello", { stage: "input" })).action, "allow");
assert.equal((await client.guardrails.check("hello")).action, "allow");
assert.equal((await client.guardrails.contentSafetyCheck("hello")).safe, true);

assert.equal((await client.approvals.listPending()).items[0].id, "hitl_ts_1");
assert.equal((await client.approvals.decide("hitl_ts_1", "approve", "verified")).status, "approved");

assert.equal((await client.toolRegistry.list()).registrations[0].name, "python_sandbox_run");
assert.equal((await client.toolRegistry.register({ name: "custom_check" })).name, "custom_check");
assert.equal((await client.toolRegistry.check("custom_check", {})).valid, true);
assert.equal((await client.toolRegistry.upsertHttpTool("hook_ts_1", { url: "https://api.example/hook" })).name, "hook_ts_1");
assert.equal((await client.toolRegistry.getHttpTool("hook_ts_1")).name, "hook_ts_1");
assert.equal((await client.toolRegistry.invokeHttpTool("hook_ts_1", {})).ok, true);
assert.equal((await client.toolRegistry.importOpenApi({ openapi: "3.1.0", paths: {} })).imported, 1);

assert.equal((await client.spend.status()).status, "within_budget");
assert.equal((await client.spend.coverage()).priced_ratio, 1.0);
assert.deepEqual((await client.spend.rollups()).rows, []);
assert.equal((await client.spend.gate("2026-12")).pass, true);

assert.equal((await client.agentTeams.list()).items[0].team_id, "team_ts_1");
assert.equal((await client.agentTeams.create({ name: "Finance Ops" })).team_id, "team_ts_1");
assert.equal((await client.agentTeams.get("team_ts_1")).name, "Finance Ops");

assert.equal((await client.traces.store({ runId: "run_trace_1", payload: { ok: true } })).stored, true);
assert.equal((await client.traces.get("run_trace_1")).payload.ok, true);
assert.equal((await client.traces.delete("run_trace_1")).deleted, 1);

assert.equal(new Set(calls.map((call) => call.authorization)).size, 1);
assert.equal(calls[0].authorization, "Bearer sdk-ts-test-key");
for (const expected of [
  "/api/v1/connectors",
  "/api/v1/agents/generate",
  "/api/v1/a2a/tasks",
  "/api/v1/mcp/call",
  "/api/v1/governed-cases",
  "/api/v1/knowledge/search",
  "/api/v1/workflows/templates",
  "/api/v1/workflows/generate",
  "/api/v1/workflows",
  "/api/v1/media/uploads",
  "/api/v1/eval-datasets",
  "/api/v1/guardrails/evaluate",
  "/api/v1/approvals",
  "/api/v1/spend/coverage",
  "/api/v1/chat/threads",
  "/api/v1/agent-teams",
  "/api/v1/traces/vault",
]) {
  assert.ok(calls.some((call) => call.path === expected), `missing call to ${expected}`);
}

// Path-segment injection rejection
for (const bad of ["../admin", "foo/bar", "id?x=1", "id#frag", "..", ".", ""]) {
  await assert.rejects(client.agents.get(bad), /Invalid agentId/);
  await assert.rejects(client.agents.delegate(bad), /Invalid agentId/);
  await assert.rejects(client.connectors.health(bad), /Invalid connectorId/);
  await assert.rejects(client.a2a.revokeBuyerAccess(bad), /Invalid accessId/);
  await assert.rejects(client.a2a.getTask(bad), /Invalid taskId/);
  await assert.rejects(client.workflows.get(bad), /Invalid workflowId/);
  await assert.rejects(client.knowledge.delete(bad), /Invalid documentId/);
  await assert.rejects(client.voice.getSession(bad), /Invalid sessionId/);
  await assert.rejects(client.rpa.run(bad), /Invalid scriptId/);
  await assert.rejects(client.bridges.status(bad), /Invalid bridgeId/);
  await assert.rejects(client.commerce.onboardingPacket(bad), /Invalid packetId/);
  await assert.rejects(client.media.get(bad), /Invalid assetId/);
  await assert.rejects(client.chat.getThread(bad), /Invalid threadId/);
  await assert.rejects(client.evals.getDataset(bad), /Invalid datasetId/);
  await assert.rejects(client.approvals.decide(bad, "approve"), /Invalid hitlId/);
  await assert.rejects(client.toolRegistry.getHttpTool(bad), /Invalid name/);
  await assert.rejects(client.agentTeams.get(bad), /Invalid teamId/);
  await assert.rejects(client.traces.get(bad), /Invalid runId/);
}

// Prefixed baseUrl preservation + 204 No Content tolerance
const origFetch = globalThis.fetch;
try {
  const seen = [];
  globalThis.fetch = async (url, init = {}) => {
    seen.push({ url: String(url), method: init.method || "GET" });
    if (init.method === "DELETE") {
      return new Response(null, { status: 204 });
    }
    return new Response(JSON.stringify({ items: [{ id: "agent-1" }] }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  const prefixedClient = new AgenticOrg({
    apiKey: "sdk-ts-test-key",
    baseUrl: "https://proxy.example/agenticorg/",
  });
  const list = await prefixedClient.agents.list("finance");
  assert.equal(list[0].id, "agent-1");
  assert.equal(seen[0].url, "https://proxy.example/agenticorg/api/v1/agents?domain=finance");
  const deleted = await prefixedClient.knowledge.delete("doc 1+2");
  assert.deepEqual(deleted, {});
  assert.equal(seen[1].url, "https://proxy.example/agenticorg/api/v1/knowledge/documents/doc%201%2B2");
} finally {
  globalThis.fetch = origFetch;
}

console.log(`sdk contract smoke passed (${calls.length} calls)`);
