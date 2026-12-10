#!/usr/bin/env node
// SPDX-License-Identifier: Apache-2.0
/**
 * Hosted MCP endpoint for one public UCP shop, over Streamable HTTP.
 *
 * Built for the synthetic demo shop Nilgiri Tea House so that hosted assistants
 * (Gemini custom apps, ChatGPT connectors) can search it and open a checkout.
 * Callers present a separate bearer credential (MCP_ACCESS_TOKEN), or, only when the
 * operator sets MCP_ALLOW_ANONYMOUS=true, no credential at all: hosted assistants
 * cannot send a static bearer header, and this endpoint can only search a synthetic
 * shop and open checkouts that cannot be paid.
 * It exposes only the shop tools in HOSTED_TOOLS: no completion, cancel, cart,
 * order, agent or seller tool, so nothing it does can take a payment.
 *
 * - Stateless: every POST /mcp gets a fresh server and transport.
 * - The shop profile, the buyer platform profile and the platform key are fixed
 *   by the operator; a caller cannot point the server at another shop or
 *   change the UCP-Agent profile.
 * - Host allowlist (DNS-rebinding protection), a 64 KiB body limit, and fixed
 *   per-minute limits per client and per instance.
 *
 *   PORT=8080 AGENTICORG_UCP_PROFILE_URL=https://nilgiritea.agenticorg.ai/.well-known/ucp \
 *   AGENTICORG_UCP_AGENT_PROFILE=https://agenticorg.ai/ucp/platforms/agenticorg-demo-buyer/profile.json \
 *   AGENTICORG_API_KEY=<platform key> MCP_ACCESS_TOKEN=<separate caller token> \
 *   MCP_ALLOWED_HOSTS=mcp.agenticorg.ai node dist/http.js
 *
 * Network mode (MCP_NETWORK_DIRECTORY_URL set): instead of one shop, every shop the AgenticOrg
 * network directory lists (src/network.ts). Catalog calls go to each shop's public routes;
 * checkouts go through the network checkout gateway with AGENTICORG_NETWORK_SERVICE_TOKEN, and
 * AGENTICORG_UCP_PROFILE_URL / AGENTICORG_API_KEY are not used. The network server introduces
 * itself with a title, website, icons and instructions (NETWORK_SERVER_INFO), and every tool
 * declares the no-auth security scheme the ChatGPT app directory reads (NOAUTH_META).
 *
 * MCP_OPENAI_APPS_CHALLENGE (optional): the domain-verification token the ChatGPT app directory
 * gives the owner, served as plain text at GET /.well-known/openai-apps-challenge; 404 while unset.
 */

import http from "node:http";
import { createHash, timingSafeEqual } from "node:crypto";
import { readFileSync } from "node:fs";
import { isIP } from "node:net";
import { dirname, resolve } from "node:path";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/streamableHttp.js";
import { createNetwork, NETWORK_TOOLS, registerNetworkTools, type Network } from "./network.js";
import { discoverUcpBinding, registerUcpTools, type UcpBinding } from "./ucp.js";

export const HOSTED_TOOLS: ReadonlySet<string> = new Set([
  "search_catalog",
  "lookup_catalog",
  "create_checkout",
  "get_checkout",
  "update_checkout",
]);

// The shopping network as MCP clients and app directories show it (MCP 2025-11-25 Implementation).
export const NETWORK_SERVER_INFO = {
  name: "agenticorg-network",
  title: "AgenticOrg shopping network",
  websiteUrl: "https://agenticorg.ai",
  icons: [
    { src: "https://agenticorg.ai/favicon-512x512.png", mimeType: "image/png", sizes: ["512x512"] },
    { src: "https://agenticorg.ai/favicon.svg", mimeType: "image/svg+xml", sizes: ["any"] },
  ],
  description:
    "Shops on the AgenticOrg network: list them, search their catalogs and open a checkout at one. " +
    "It stops before payment; no tool here can pay.",
} as const;

export const NETWORK_INSTRUCTIONS = [
  "Find products at independent shops on the AgenticOrg network and open a checkout at one shop.",
  "Search with search_catalog (all shops, or one shop by its slug from list_shops); every result names its shop.",
  "Shops are asked in a random order on every search; do not present the first shop as the best one.",
  "Copy titles, prices and stock exactly as returned. Prices are integer minor units of the currency.",
  "To buy, call create_checkout with the item id from search, update_checkout for the delivery address, then",
  "complete_checkout, which returns the shop's own payment link. The buyer pays the shop on that page;",
  "these tools never take payment. The shop is the seller; privacy: https://agenticorg.ai/privacy,",
  "terms: https://agenticorg.ai/network-terms.",
].join(" ");

// Every network tool is public: no account, no OAuth (OpenAI Apps SDK, per-tool securitySchemes).
export const NOAUTH_META = { securitySchemes: [{ type: "noauth" }] } as const;

const CHALLENGE_PATH = "/.well-known/openai-apps-challenge";
const CHALLENGE_TOKEN = /^[A-Za-z0-9._~+/=-]{8,512}$/;

const MAX_BODY_BYTES = 64 * 1024;
const BINDING_TTL_MS = 5 * 60 * 1000;
const WINDOW_MS = 60 * 1000;
const MAX_TRACKED_CLIENTS = 10_000;

export interface HostedConfig {
  /** Demo mode: the one shop's profile. Unused in network mode. */
  profileUrl: string;
  agentProfile: string;
  /** Demo mode: the platform key the shop issued. Unused in network mode. */
  apiKey: string;
  /** Network mode: every shop in the AgenticOrg network directory (MCP_NETWORK_DIRECTORY_URL). */
  network?: { directoryUrl: string; serviceToken: string };
  /** Caller bearer credential; empty only with allowAnonymous. */
  accessToken?: string;
  /** Serve callers without a credential (explicit operator opt-in for the public demo). */
  allowAnonymous?: boolean;
  allowedHosts: ReadonlySet<string>;
  perClientPerMinute: number;
  globalPerMinute: number;
  trustedProxyHops?: number;
  version: string;
  /** The ChatGPT app directory's domain-verification token (MCP_OPENAI_APPS_CHALLENGE), if any. */
  openaiAppsChallenge?: string;
  log?: (entry: Record<string, unknown>) => void;
  now?: () => number;
}

/** Fixed one-minute windows per client and per instance; returns seconds to wait, or 0. */
export function createRateLimiter(
  perClient: number,
  global: number,
  now: () => number = Date.now,
  maxClients: number = MAX_TRACKED_CLIENTS,
) {
  positiveInteger(perClient, "per-client rate");
  positiveInteger(global, "global rate");
  positiveInteger(maxClients, "max tracked clients");
  let windowStart = now();
  let total = 0;
  const counts = new Map<string, number>();
  return (client: string): number => {
    const t = now();
    if (t - windowStart >= WINDOW_MS) {
      windowStart = t;
      total = 0;
      counts.clear();
    }
    const existing = counts.get(client);
    const used = existing ?? 0;
    if (
      used >= perClient ||
      total >= global ||
      (existing === undefined && counts.size >= maxClients)
    ) {
      return Math.max(1, Math.ceil((windowStart + WINDOW_MS - t) / 1000));
    }
    counts.set(client, used + 1);
    total += 1;
    return 0;
  };
}

function hostName(header: string | undefined): string {
  const host = (header ?? "").trim().toLowerCase();
  if (host.startsWith("[")) return host.slice(0, host.indexOf("]") + 1);
  return host.split(":")[0];
}

/** Give every tool registered on ``server`` the no-auth security scheme in its ``_meta``. */
export function withNoAuthTools(server: McpServer): McpServer {
  const register = server.registerTool.bind(server) as (name: string, config: Record<string, unknown>, cb: unknown) => unknown;
  (server as unknown as { registerTool: unknown }).registerTool = (name: string, config: Record<string, unknown>, cb: unknown) =>
    register(name, { ...config, _meta: { ...NOAUTH_META, ...((config._meta as Record<string, unknown>) ?? {}) } }, cb);
  return server;
}

function positiveInteger(value: number, name: string): number {
  if (!Number.isSafeInteger(value) || value <= 0) throw new Error(`${name} must be a positive integer`);
  return value;
}

function proxyHops(value: number): number {
  if (!Number.isSafeInteger(value) || value < 0 || value > 16) {
    throw new Error("MCP_TRUSTED_PROXY_HOPS must be a non-negative integer up to 16");
  }
  return value;
}

function clientOf(req: http.IncomingMessage, trustedProxyHops: number): string {
  const socket = req.socket.remoteAddress || "unknown";
  if (!trustedProxyHops) return socket;
  // Only the operator-reviewed proxy suffix is trusted; preceding values are caller-controlled.
  // https://cloud.google.com/load-balancing/docs/https#x-forwarded-for_header
  const forwarded = String(req.headers["x-forwarded-for"] ?? "").split(",").map(value => value.trim());
  const suffix = forwarded.slice(-trustedProxyHops);
  if (suffix.length !== trustedProxyHops || suffix.some(value => !isIP(value))) return socket;
  return suffix[0];
}

function send(res: http.ServerResponse, status: number, body: unknown, headers: Record<string, string> = {}) {
  res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store", ...headers });
  res.end(JSON.stringify(body));
}

function rpcError(res: http.ServerResponse, status: number, code: number, message: string, headers: Record<string, string> = {}) {
  send(res, status, { jsonrpc: "2.0", error: { code, message }, id: null }, headers);
}

async function readBody(req: http.IncomingMessage): Promise<string | null> {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of req) {
    size += (chunk as Buffer).length;
    if (size > MAX_BODY_BYTES) return null;
    chunks.push(chunk as Buffer);
  }
  return Buffer.concat(chunks).toString("utf-8");
}

export function createHostedHandler(config: HostedConfig) {
  const anonymous = config.allowAnonymous === true && !config.accessToken;
  if (config.allowAnonymous && config.accessToken) {
    throw new Error("Set either MCP_ACCESS_TOKEN or MCP_ALLOW_ANONYMOUS=true, not both");
  }
  if (
    !anonymous &&
    (!config.accessToken ||
      config.accessToken.length < 32 ||
      !/^[A-Za-z0-9\-._~+/]+=*$/.test(config.accessToken) ||
      config.accessToken === config.apiKey ||
      config.accessToken === config.network?.serviceToken)
  ) {
    throw new Error(
      "MCP_ACCESS_TOKEN must be a separate caller credential of at least 32 characters (or set MCP_ALLOW_ANONYMOUS=true)",
    );
  }
  const challenge = (config.openaiAppsChallenge ?? "").trim();
  if (challenge && !CHALLENGE_TOKEN.test(challenge)) {
    throw new Error("MCP_OPENAI_APPS_CHALLENGE must be the plain token the ChatGPT app directory shows");
  }
  const tokenHash = anonymous ? null : createHash("sha256").update(config.accessToken as string).digest();
  const trustedProxyHops = proxyHops(config.trustedProxyHops ?? 0);
  const log = config.log ?? ((entry) => console.log(JSON.stringify(entry)));
  const now = config.now ?? Date.now;
  const limit = createRateLimiter(config.perClientPerMinute, config.globalPerMinute, now);
  let cached: { binding: UcpBinding; at: number } | null = null;
  const network: Network | null = config.network
    ? createNetwork({
        directoryUrl: config.network.directoryUrl,
        serviceToken: config.network.serviceToken,
        agentProfile: config.agentProfile,
        now,
        log,
      })
    : null;

  async function binding(): Promise<UcpBinding> {
    if (cached && now() - cached.at < BINDING_TTL_MS) return cached.binding;
    try {
      cached = { binding: await discoverUcpBinding(config.profileUrl), at: now() };
    } catch (exc) {
      if (!cached) throw exc;
      log({ event: "mcp_profile_refresh_failed", error: (exc as Error).message });
    }
    return cached.binding;
  }

  return async (req: http.IncomingMessage, res: http.ServerResponse): Promise<void> => {
    const started = now();
    const path = (req.url ?? "/").split("?")[0];
    // Cloud Run reserves some z-ending paths; keep the legacy local probe too.
    if ((path === "/health" || path === "/healthz") && req.method === "GET") return send(res, 200, { status: "ok" });
    if (!config.allowedHosts.has(hostName(req.headers.host))) {
      return rpcError(res, 403, -32000, "Host not allowed.");
    }
    if (path === CHALLENGE_PATH && req.method === "GET") {
      if (!challenge) return send(res, 404, { error: "not_found" });
      res.writeHead(200, { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" });
      return void res.end(challenge);
    }
    if (path !== "/mcp") return send(res, 404, { error: "not_found" });
    if (req.method !== "POST") {
      return rpcError(res, 405, -32000, "Method not allowed: this stateless server takes POST /mcp only.", { Allow: "POST" });
    }
    if (tokenHash) {
      const bearer = req.headers.authorization?.match(/^Bearer ([A-Za-z0-9\-._~+/]+=*)$/i)?.[1];
      if (!bearer || !timingSafeEqual(tokenHash, createHash("sha256").update(bearer).digest())) {
        return rpcError(res, 401, -32000, "Caller authentication required.", { "WWW-Authenticate": 'Bearer realm="agenticorg-mcp"' });
      }
    }
    const wait = limit(clientOf(req, trustedProxyHops));
    if (wait > 0) return rpcError(res, 429, -32000, "Too many requests; retry later.", { "Retry-After": String(wait) });
    const raw = await readBody(req);
    if (raw === null) return rpcError(res, 413, -32000, "Request too large.");
    let body: unknown;
    try {
      body = JSON.parse(raw);
    } catch {
      return rpcError(res, 400, -32700, "Parse error.");
    }
    let server: McpServer;
    if (network) {
      server = new McpServer(
        { ...NETWORK_SERVER_INFO, icons: NETWORK_SERVER_INFO.icons.map((icon) => ({ ...icon, sizes: [...icon.sizes] })), version: config.version },
        { instructions: NETWORK_INSTRUCTIONS },
      );
      registerNetworkTools(withNoAuthTools(server), network);
    } else {
      let current: UcpBinding;
      try {
        current = await binding();
      } catch {
        return rpcError(res, 503, -32000, "The shop is unavailable; retry later.");
      }
      server = new McpServer({
        name: "agenticorg-nilgiri-demo",
        version: config.version,
        description:
          "Nilgiri Tea House, a synthetic demo shop on AgenticOrg: search its catalog and open a checkout. " +
          "It stops before payment; no tool here can pay.",
      });
      await registerUcpTools(server, {
        profileUrl: config.profileUrl,
        agentProfile: config.agentProfile,
        lockAgentProfile: true,
        allowTools: HOSTED_TOOLS,
        binding: current,
        headers: () => ({ "Content-Type": "application/json", Authorization: `Bearer ${config.apiKey}` }),
        log: (message) => log({ event: "mcp_tools", message }),
      });
    }
    const transport = new StreamableHTTPServerTransport({ sessionIdGenerator: undefined, enableJsonResponse: true });
    res.on("close", () => {
      void transport.close();
      void server.close();
      const method = typeof body === "object" && body !== null ? (body as { method?: unknown }).method : undefined;
      log({ event: "mcp_request", method: typeof method === "string" ? method : "batch", status: res.statusCode, ms: now() - started });
    });
    try {
      await server.connect(transport);
      await transport.handleRequest(req, res, body);
    } catch {
      if (!res.headersSent) rpcError(res, 500, -32603, "Internal error.");
    }
  };
}

function required(name: string): string {
  const value = (process.env[name] ?? "").trim();
  if (!value) throw new Error(`${name} is required`);
  return value;
}

/** MCP_ACCESS_TOKEN, or MCP_ALLOW_ANONYMOUS=true for the public demo; never neither, never both. */
function callerAuthFromEnv(): { accessToken?: string; allowAnonymous?: boolean } {
  const token = (process.env.MCP_ACCESS_TOKEN ?? "").trim();
  const anonymous = (process.env.MCP_ALLOW_ANONYMOUS ?? "").trim().toLowerCase();
  if (anonymous && anonymous !== "true" && anonymous !== "false") {
    throw new Error("MCP_ALLOW_ANONYMOUS must be true or false");
  }
  if (anonymous === "true") {
    if (token) throw new Error("Set either MCP_ACCESS_TOKEN or MCP_ALLOW_ANONYMOUS=true, not both");
    return { allowAnonymous: true };
  }
  return { accessToken: required("MCP_ACCESS_TOKEN") };
}

export function configFromEnv(): HostedConfig {
  const pkg = JSON.parse(readFileSync(resolve(dirname(__filename), "..", "package.json"), "utf-8")) as { version: string };
  const hosts = required("MCP_ALLOWED_HOSTS")
    .split(",")
    .map((h) => h.trim().toLowerCase())
    .filter(Boolean);
  const directoryUrl = (process.env.MCP_NETWORK_DIRECTORY_URL ?? "").trim();
  const shopSettings = directoryUrl
    ? {
        profileUrl: "",
        apiKey: "",
        network: { directoryUrl, serviceToken: required("AGENTICORG_NETWORK_SERVICE_TOKEN") },
      }
    : { profileUrl: required("AGENTICORG_UCP_PROFILE_URL"), apiKey: required("AGENTICORG_API_KEY") };
  return {
    ...shopSettings,
    agentProfile: required("AGENTICORG_UCP_AGENT_PROFILE"),
    ...callerAuthFromEnv(),
    allowedHosts: new Set(hosts),
    perClientPerMinute: positiveInteger(Number(process.env.MCP_RATE_PER_CLIENT_PER_MINUTE ?? "30"), "MCP_RATE_PER_CLIENT_PER_MINUTE"),
    globalPerMinute: positiveInteger(Number(process.env.MCP_RATE_GLOBAL_PER_MINUTE ?? "300"), "MCP_RATE_GLOBAL_PER_MINUTE"),
    trustedProxyHops: proxyHops(Number(process.env.MCP_TRUSTED_PROXY_HOPS ?? "0")),
    version: pkg.version,
    openaiAppsChallenge: (process.env.MCP_OPENAI_APPS_CHALLENGE ?? "").trim() || undefined,
  };
}

if (require.main === module) {
  const config = configFromEnv();
  const port = Number(process.env.PORT ?? "8080");
  const handler = createHostedHandler(config);
  http
    .createServer((req, res) => {
      handler(req, res).catch(() => {
        if (!res.headersSent) rpcError(res, 500, -32603, "Internal error.");
      });
    })
    .listen(port, () =>
      console.log(
        JSON.stringify({ event: "mcp_listening", port, mode: config.network ? "network" : "shop", tools: [...(config.network ? NETWORK_TOOLS : HOSTED_TOOLS)] }),
      ),
    );
}
