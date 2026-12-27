// SPDX-License-Identifier: Apache-2.0
/**
 * AgenticOrg TypeScript SDK
 *
 * @example
 * ```typescript
 * import { AgenticOrg } from "agenticorg-sdk";
 *
 * const client = new AgenticOrg({ apiKey: "your-key" });
 * const result = await client.agents.run("ap_processor", {
 *   inputs: { invoice_id: "INV-001" },
 *   companyId: "00000000-0000-0000-0000-000000000001",
 * });
 * ```
 */

import {
  AgenticOrgError,
  AuthenticationError,
  NotFoundError,
  PermissionDeniedError,
  RateLimitError,
  ServerError,
  SSEParser,
  StreamEvent,
  TimeoutError,
  ValidationError,
  buildApiError,
  parseRetryAfterMs,
} from "./errors.js";
import {
  AuditResource,
  CompaniesResource,
  HttpClientLike,
  HybridRunOptions,
  IDPResource,
  OperatorOverridesResource,
  PromptTemplatesResource,
  RawHttpResult,
  RequestOptions,
  RunsResource,
  WebhooksResource,
  buildHybridHeaders,
  encodePathSegment,
  shouldWaitFor202,
  unwrapCompletedRun,
} from "./resources-v06.js";

export {
  AgenticOrgError,
  AuthenticationError,
  NotFoundError,
  PermissionDeniedError,
  RateLimitError,
  ServerError,
  SSEParser,
  TimeoutError,
  ValidationError,
  RunsResource,
  CompaniesResource,
  IDPResource,
  AuditResource,
  OperatorOverridesResource,
  WebhooksResource,
  PromptTemplatesResource,
};
export type { AgenticOrgErrorOptions, StreamEvent } from "./errors.js";
export type { HybridRunOptions, RequestOptions } from "./resources-v06.js";

export interface AgenticOrgConfig {
  apiKey?: string;
  grantexToken?: string;
  baseUrl?: string;
  timeout?: number;
  maxRetries?: number;
  retryBaseDelayMs?: number;
}

export interface RunOptions extends HybridRunOptions {
  action?: string;
  inputs?: Record<string, unknown>;
  context?: Record<string, unknown>;
  /** Company UUID the run executes under. Required for agent-type runs (POST /a2a/tasks). */
  companyId?: string;
}

export interface GenerateAgentOptions {
  deploy?: boolean;
  companyId?: string;
}

/**
 * Canonical response shape for every agent-execution endpoint.
 * Mirrors `docs/api/agent-run-contract.md`. Both `/agents/{id}/run`
 * (canonical after PR-A), Wave 4 HTTP 202 async handles, and `/a2a/tasks`
 * normalize into this via {@link toAgentRunResult}.
 */
export interface AgentRunResult {
  run_id: string;
  status: string; // completed | failed | hitl_triggered | budget_exceeded | queued | running
  output: Record<string, unknown>;
  confidence: number;
  reasoning_trace: string[];
  tool_calls: Array<Record<string, unknown>>;
  runtime: string;
  agent_id: string | null;
  agent_type: string | null;
  correlation_id: string | null;
  performance: Record<string, unknown> | null;
  explanation: Record<string, unknown> | null;
  hitl_trigger: string | null;
  error: string | null;
  status_url: string | null;
  stream_url: string | null;
  cancel_url: string | null;
  is_pending: boolean;
  /** Raw response body, for power users / legacy-field access. */
  raw: Record<string, unknown>;
}

/** @deprecated — use {@link AgentRunResult}. Kept as an alias during the v4.8 → v5.0 window. */
export type AgentResult = AgentRunResult;

/**
 * Normalize any agent-run response body into the canonical
 * {@link AgentRunResult}. Accepts canonical, Wave 4 HTTP 202, and legacy shapes.
 */
export function toAgentRunResult(payload: Record<string, unknown>): AgentRunResult {
  const p = payload ?? {};
  const runId = (p.run_id ?? p.task_id ?? p.id ?? "") as string;
  const status = String(p.status ?? "");

  let output: Record<string, unknown>;
  if ("output" in p) {
    output = (p.output as Record<string, unknown>) ?? {};
  } else {
    const nested = (p.result as Record<string, unknown>) ?? {};
    output = (nested.output as Record<string, unknown>) ?? {};
  }

  let confidence: number;
  if ("confidence" in p) {
    confidence = Number(p.confidence ?? 0);
  } else {
    const nested = (p.result as Record<string, unknown>) ?? {};
    confidence = Number(nested.confidence ?? 0);
  }

  return {
    run_id: String(runId),
    status,
    output,
    confidence,
    reasoning_trace: Array.isArray(p.reasoning_trace) ? (p.reasoning_trace as string[]) : [],
    tool_calls: Array.isArray(p.tool_calls)
      ? (p.tool_calls as Array<Record<string, unknown>>)
      : [],
    runtime: String(p.runtime ?? ""),
    agent_id: (p.agent_id as string | null | undefined) ?? null,
    agent_type: (p.agent_type as string | null | undefined) ?? null,
    correlation_id: (p.correlation_id as string | null | undefined) ?? null,
    performance: (p.performance as Record<string, unknown> | null | undefined) ?? null,
    explanation: (p.explanation as Record<string, unknown> | null | undefined) ?? null,
    hitl_trigger: (p.hitl_trigger as string | null | undefined) ?? null,
    error: (p.error as string | null | undefined) ?? null,
    status_url: (p.status_url as string | null | undefined) ?? null,
    stream_url: (p.stream_url as string | null | undefined) ?? null,
    cancel_url: (p.cancel_url as string | null | undefined) ?? null,
    is_pending: status === "queued" || status === "running",
    raw: p,
  };
}

export interface AgentSkill {
  id: string;
  name: string;
  description: string;
  domain: string;
  tools: string[];
  inputSchema: Record<string, unknown>;
}

export interface MCPTool {
  name: string;
  description: string;
  inputSchema: Record<string, unknown>;
}

export interface MCPCallResult {
  content?: Array<{ type: string; text: string }>;
  isError?: boolean;
  [key: string]: unknown;
}

export interface SOPParseResult {
  status: string;
  config: Record<string, unknown>;
  document_length?: number;
}

export interface WorkflowCreateOptions {
  name: string;
  definition: Record<string, unknown>;
  version?: string;
  description?: string;
  domain?: string;
  triggerType?: string;
  triggerConfig?: Record<string, unknown>;
  replanOnFailure?: boolean;
  companyId?: string;
}

export interface WorkflowRunOptions {
  payload?: Record<string, unknown>;
}

export interface KnowledgeSearchResult {
  chunk_text: string;
  score: number;
  document_name: string;
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const RETRYABLE_STATUSES = new Set([429, 502, 503, 504]);
const IDEMPOTENT_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);
const MAX_RETRY_DELAY_MS = 10_000;

function isUuid(value: string): boolean {
  return UUID_RE.test(value);
}

function encodeSegment(value: string, label: string): string {
  return encodePathSegment(value, label);
}

function defaultDateWindow(start?: string, end?: string, days = 30): { start: string; end: string } {
  const now = new Date();
  const endDate = end ?? now.toISOString().slice(0, 10);
  const startDefault = new Date(now.getTime() - days * 24 * 60 * 60 * 1000).toISOString().slice(0, 10);
  return { start: start ?? startDefault, end: endDate };
}

function readEnv(name: string): string | undefined {
  if (typeof process !== "undefined" && process.env) {
    return process.env[name];
  }
  return undefined;
}

function hasIdempotencyKey(headers: Record<string, string>): boolean {
  for (const [k, v] of Object.entries(headers)) {
    if (k.toLowerCase() === "idempotency-key" && v.trim().length > 0) {
      return true;
    }
  }
  return false;
}

function computeRetryDelayMs(attempt: number, baseDelayMs: number, retryAfterMs?: number): number {
  if (retryAfterMs !== undefined) {
    return Math.min(Math.max(0, retryAfterMs), MAX_RETRY_DELAY_MS);
  }
  const backoff = Math.min(MAX_RETRY_DELAY_MS, baseDelayMs * 2 ** attempt);
  const jitter = Math.random() * Math.min(250, backoff * 0.25);
  return Math.min(MAX_RETRY_DELAY_MS, Math.round(backoff + jitter));
}

function combineSignals(timeoutMs: number, callerSignal?: AbortSignal): AbortSignal {
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  if (!callerSignal) return timeoutSignal;
  const anyFn = (AbortSignal as unknown as { any?: (signals: AbortSignal[]) => AbortSignal }).any;
  if (typeof anyFn === "function") {
    return anyFn([callerSignal, timeoutSignal]);
  }
  const controller = new AbortController();
  const abortWith = (reason: unknown) => {
    if (!controller.signal.aborted) controller.abort(reason);
  };
  if (callerSignal.aborted) {
    abortWith(callerSignal.reason);
  } else {
    callerSignal.addEventListener("abort", () => abortWith(callerSignal.reason), { once: true });
    timeoutSignal.addEventListener("abort", () => abortWith(timeoutSignal.reason), { once: true });
  }
  return controller.signal;
}

function isTimeoutError(err: unknown, callerSignal?: AbortSignal): boolean {
  if (callerSignal?.aborted) return false;
  if (err && typeof err === "object") {
    const name = (err as { name?: string }).name;
    if (name === "TimeoutError" || name === "AbortError") return true;
  }
  return false;
}

function sleepAbortable(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(signal.reason ?? new Error("Operation aborted"));
  }
  return new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal?.reason ?? new Error("Operation aborted"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

async function readChunkWithIdleTimeout(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  idleTimeoutMs: number,
  callerSignal?: AbortSignal,
): Promise<{ done: boolean; value?: Uint8Array }> {
  if (callerSignal?.aborted) {
    throw callerSignal.reason ?? new Error("Stream aborted");
  }
  let timer: ReturnType<typeof setTimeout> | undefined;
  let onAbort: (() => void) | undefined;
  try {
    return await Promise.race([
      reader.read(),
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => {
          reject(new TimeoutError(`SSE stream idle timeout after ${idleTimeoutMs}ms`));
        }, idleTimeoutMs);
        if (callerSignal) {
          onAbort = () => reject(callerSignal.reason ?? new Error("Stream aborted"));
          callerSignal.addEventListener("abort", onAbort, { once: true });
        }
      }),
    ]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
    if (callerSignal && onAbort) callerSignal.removeEventListener("abort", onAbort);
  }
}

export interface AgentStreamOptions extends RunOptions {
  replayRunId?: string;
  afterSeq?: number;
  lastEventId?: string;
  idleTimeoutMs?: number;
}

class HttpClient implements HttpClientLike {
  private baseUrl: string;
  private headers: Record<string, string>;
  private timeout: number;
  private maxRetries: number;
  private retryBaseDelayMs: number;

  constructor(
    baseUrl: string,
    headers: Record<string, string>,
    timeout: number,
    maxRetries = 2,
    retryBaseDelayMs = 500,
  ) {
    let trimmed = baseUrl;
    while (trimmed.endsWith("/")) {
      trimmed = trimmed.slice(0, -1);
    }
    this.baseUrl = trimmed;
    this.headers = headers;
    this.timeout = timeout;
    this.maxRetries = Math.max(0, maxRetries);
    this.retryBaseDelayMs = Math.max(10, retryBaseDelayMs);
  }

  private buildUrl(path: string, params?: Record<string, string>): URL {
    const normalizedPath = path.startsWith("/") ? path : `/${path}`;
    const url = new URL(`${this.baseUrl}${normalizedPath}`);
    if (params) {
      Object.entries(params).forEach(([k, v]) => url.searchParams.set(k, v));
    }
    return url;
  }

  private async parseJsonResponse(resp: Response): Promise<unknown> {
    if (resp.status === 204) return {};
    const text = await resp.text();
    if (!text.trim()) return {};
    return JSON.parse(text);
  }

  private async fetchWithRetry(
    url: string,
    init: {
      method?: string;
      headers: Record<string, string>;
      body?: RequestInit["body"];
    },
    callerSignal?: AbortSignal,
  ): Promise<Response> {
    const method = (init.method ?? "GET").toUpperCase();
    const canRetry = IDEMPOTENT_METHODS.has(method) || hasIdempotencyKey(init.headers);
    const retries = canRetry ? this.maxRetries : 0;

    let attempt = 0;
    while (true) {
      let resp: Response;
      try {
        const fetchInit: RequestInit = {
          headers: init.headers,
          signal: combineSignals(this.timeout, callerSignal),
        };
        if (init.method) fetchInit.method = init.method;
        if (init.body !== undefined) fetchInit.body = init.body;
        resp = await fetch(url, fetchInit);
      } catch (err) {
        if (callerSignal?.aborted) {
          throw err;
        }
        const timedOut = isTimeoutError(err, callerSignal);
        if (attempt < retries) {
          const delay = computeRetryDelayMs(attempt, this.retryBaseDelayMs);
          attempt += 1;
          await sleepAbortable(delay, callerSignal);
          continue;
        }
        if (timedOut) {
          throw new TimeoutError(`Request timed out after ${this.timeout}ms`, { cause: err });
        }
        throw err;
      }

      if (RETRYABLE_STATUSES.has(resp.status) && attempt < retries) {
        const retryAfterMs = parseRetryAfterMs(resp.headers.get("retry-after"));
        await resp.body?.cancel().catch(() => {});
        const delay = computeRetryDelayMs(attempt, this.retryBaseDelayMs, retryAfterMs);
        attempt += 1;
        await sleepAbortable(delay, callerSignal);
        continue;
      }

      if (!resp.ok) {
        throw await buildApiError(resp);
      }
      return resp;
    }
  }

  async get(
    path: string,
    params?: Record<string, string>,
    extraHeaders: Record<string, string> = {},
    signal?: AbortSignal,
  ): Promise<unknown> {
    const url = this.buildUrl(path, params);
    const resp = await this.fetchWithRetry(
      url.toString(),
      { headers: { ...this.headers, ...extraHeaders } },
      signal,
    );
    return this.parseJsonResponse(resp);
  }

  async getBytes(path: string, params?: Record<string, string>, signal?: AbortSignal): Promise<ArrayBuffer> {
    const url = this.buildUrl(path, params);
    const resp = await this.fetchWithRetry(url.toString(), { headers: { ...this.headers } }, signal);
    return resp.arrayBuffer();
  }

  async postRaw(
    path: string,
    body?: unknown,
    contentType = "application/json",
    extraHeaders: Record<string, string> = {},
    params?: Record<string, string>,
    signal?: AbortSignal,
  ): Promise<RawHttpResult> {
    const headers: Record<string, string> = { ...this.headers, ...extraHeaders };
    if (body !== undefined || contentType !== "application/json") {
      headers["Content-Type"] = contentType;
    }
    const resp = await this.fetchWithRetry(
      this.buildUrl(path, params).toString(),
      {
        method: "POST",
        headers,
        body: body !== undefined ? JSON.stringify(body) : undefined,
      },
      signal,
    );
    const data = await this.parseJsonResponse(resp);
    return { status: resp.status, headers: resp.headers, data };
  }

  async post(
    path: string,
    body?: unknown,
    contentType = "application/json",
    extraHeaders: Record<string, string> = {},
    params?: Record<string, string>,
    signal?: AbortSignal,
  ): Promise<unknown> {
    const res = await this.postRaw(path, body, contentType, extraHeaders, params, signal);
    return res.data;
  }

  async postBytes(path: string, body?: unknown, signal?: AbortSignal): Promise<ArrayBuffer> {
    const resp = await this.fetchWithRetry(
      this.buildUrl(path).toString(),
      {
        method: "POST",
        headers: { ...this.headers, "Content-Type": "application/json" },
        body: body !== undefined ? JSON.stringify(body) : undefined,
      },
      signal,
    );
    return resp.arrayBuffer();
  }

  async put(
    path: string,
    body?: unknown,
    extraHeaders: Record<string, string> = {},
    signal?: AbortSignal,
  ): Promise<unknown> {
    const resp = await this.fetchWithRetry(
      this.buildUrl(path).toString(),
      {
        method: "PUT",
        headers: { ...this.headers, "Content-Type": "application/json", ...extraHeaders },
        body: body !== undefined ? JSON.stringify(body) : undefined,
      },
      signal,
    );
    return this.parseJsonResponse(resp);
  }

  async patch(
    path: string,
    body?: unknown,
    extraHeaders: Record<string, string> = {},
    signal?: AbortSignal,
  ): Promise<unknown> {
    const resp = await this.fetchWithRetry(
      this.buildUrl(path).toString(),
      {
        method: "PATCH",
        headers: { ...this.headers, "Content-Type": "application/json", ...extraHeaders },
        body: body !== undefined ? JSON.stringify(body) : undefined,
      },
      signal,
    );
    return this.parseJsonResponse(resp);
  }

  async delete(path: string, params?: Record<string, string>, signal?: AbortSignal): Promise<unknown> {
    const resp = await this.fetchWithRetry(
      this.buildUrl(path, params).toString(),
      {
        method: "DELETE",
        headers: { ...this.headers },
      },
      signal,
    );
    return this.parseJsonResponse(resp);
  }

  async uploadRaw(
    path: string,
    form: FormData,
    params?: Record<string, string>,
    extraHeaders: Record<string, string> = {},
    signal?: AbortSignal,
  ): Promise<RawHttpResult> {
    const headers: Record<string, string> = { ...this.headers, ...extraHeaders };
    delete headers["Content-Type"];
    const url = this.buildUrl(path, params);
    const resp = await this.fetchWithRetry(
      url.toString(),
      {
        method: "POST",
        headers,
        body: form,
      },
      signal,
    );
    const data = await this.parseJsonResponse(resp);
    return { status: resp.status, headers: resp.headers, data };
  }

  async upload(
    path: string,
    form: FormData,
    params?: Record<string, string>,
    extraHeaders: Record<string, string> = {},
    signal?: AbortSignal,
  ): Promise<unknown> {
    const res = await this.uploadRaw(path, form, params, extraHeaders, signal);
    return res.data;
  }

  async *streamSse(
    path: string,
    body?: unknown,
    options: {
      method?: "GET" | "POST";
      params?: Record<string, string>;
      headers?: Record<string, string>;
      signal?: AbortSignal;
      idleTimeoutMs?: number;
    } = {},
  ): AsyncGenerator<StreamEvent> {
    const method = options.method ?? "POST";
    const headers: Record<string, string> = {
      ...this.headers,
      Accept: "text/event-stream",
      ...(options.headers ?? {}),
    };
    if (method !== "GET" && body !== undefined && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const fetchInit: RequestInit = {
      method,
      headers,
      signal: options.signal ?? undefined,
    };
    if (method !== "GET" && body !== undefined) {
      fetchInit.body = JSON.stringify(body);
    }

    const idleTimeoutMs = options.idleTimeoutMs ?? this.timeout;
    let resp: Response;
    try {
      resp = await fetch(this.buildUrl(path, options.params).toString(), fetchInit);
    } catch (err) {
      if (isTimeoutError(err, options.signal)) {
        throw new TimeoutError(`SSE connection timed out after ${idleTimeoutMs}ms`, { cause: err });
      }
      throw err;
    }
    if (!resp.ok) {
      throw await buildApiError(resp);
    }

    const parser = new SSEParser();

    if (resp.body && typeof resp.body.getReader === "function") {
      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      try {
        while (true) {
          const { done, value } = await readChunkWithIdleTimeout(
            reader,
            idleTimeoutMs,
            options.signal,
          );
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split(/\r?\n/);
          buffer = lines.pop() ?? "";
          for (const rawLine of lines) {
            const ev = parser.feedLine(rawLine);
            if (ev) yield ev;
          }
        }
        buffer += decoder.decode();
        if (buffer.length > 0) {
          for (const rawLine of buffer.split(/\r?\n/)) {
            const ev = parser.feedLine(rawLine);
            if (ev) yield ev;
          }
        }
        const trailing = parser.flush();
        if (trailing) yield trailing;
      } finally {
        reader.releaseLock();
      }
      return;
    }

    const text = await resp.text();
    for (const rawLine of text.split(/\r?\n/)) {
      const ev = parser.feedLine(rawLine);
      if (ev) yield ev;
    }
    const trailing = parser.flush();
    if (trailing) yield trailing;
  }
}

class AgentsResource {
  constructor(
    private http: HttpClient,
    private runs: RunsResource,
  ) {}

  async list(domain?: string): Promise<Record<string, unknown>[]> {
    const params = domain ? { domain } : undefined;
    const data = (await this.http.get("/api/v1/agents", params)) as any;
    return data.items ?? data;
  }

  async get(agentId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/agents/${encodeSegment(agentId, "agentId")}`)) as Record<string, unknown>;
  }

  async run(agentIdOrType: string, options: RunOptions = {}): Promise<AgentRunResult> {
    const payload: Record<string, unknown> = {
      action: options.action ?? "process",
      inputs: options.inputs ?? {},
      context: options.context ?? {},
    };
    if (options.companyId) {
      payload.company_id = options.companyId;
    }
    const headers = buildHybridHeaders(options);

    let res: RawHttpResult;
    if (isUuid(agentIdOrType)) {
      res = await this.http.postRaw(
        `/api/v1/agents/${encodeSegment(agentIdOrType, "agentId")}/run`,
        payload,
        "application/json",
        headers,
        undefined,
        options.signal,
      );
    } else {
      // The server requires company_id on /a2a/tasks (400 otherwise).
      if (!options.companyId) {
        throw new Error(
          "companyId is required when running an agent by type (POST /a2a/tasks)",
        );
      }
      res = await this.http.postRaw(
        "/api/v1/a2a/tasks",
        {
          agent_type: agentIdOrType,
          ...payload,
        },
        "application/json",
        headers,
        undefined,
        options.signal,
      );
    }

    const raw = (res.data ?? {}) as Record<string, unknown>;
    if (res.status === 202 && shouldWaitFor202(options)) {
      const runId = String(raw.run_id ?? "");
      if (runId) {
        const finalRun = await this.runs.wait(runId, {
          timeoutMs: options.waitTimeoutMs,
          pollIntervalMs: options.pollIntervalMs,
          signal: options.signal,
        });
        return toAgentRunResult(unwrapCompletedRun(finalRun));
      }
    }
    return toAgentRunResult(raw);
  }

  async *stream(
    agentId: string,
    options: AgentStreamOptions = {},
  ): AsyncGenerator<StreamEvent> {
    const payload: Record<string, unknown> = {
      action: options.action ?? "process",
      inputs: options.inputs ?? {},
      context: options.context ?? {},
    };
    if (options.companyId) {
      payload.company_id = options.companyId;
    }
    const params: Record<string, string> = {};
    if (options.replayRunId) params.replay_run_id = options.replayRunId;
    if (options.afterSeq !== undefined) params.after_seq = String(options.afterSeq);
    const headers: Record<string, string> = {};
    if (options.lastEventId) headers["Last-Event-ID"] = options.lastEventId;

    yield* this.http.streamSse(
      `/api/v1/agents/${encodeSegment(agentId, "agentId")}/run:stream`,
      payload,
      {
        params: Object.keys(params).length > 0 ? params : undefined,
        headers: Object.keys(headers).length > 0 ? headers : undefined,
        signal: options.signal,
        idleTimeoutMs: options.idleTimeoutMs,
      },
    );
  }

  async create(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/agents", data)) as Record<string, unknown>;
  }

  async update(agentId: string, fields: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.patch(
      `/api/v1/agents/${encodeSegment(agentId, "agentId")}`,
      fields,
    )) as Record<string, unknown>;
  }

  async delete(agentId: string): Promise<Record<string, unknown>> {
    return (await this.http.delete(
      `/api/v1/agents/${encodeSegment(agentId, "agentId")}`,
    )) as Record<string, unknown>;
  }

  async pause(agentId: string): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `/api/v1/agents/${encodeSegment(agentId, "agentId")}/pause`,
    )) as Record<string, unknown>;
  }

  async resume(agentId: string): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `/api/v1/agents/${encodeSegment(agentId, "agentId")}/resume`,
    )) as Record<string, unknown>;
  }

  async retire(agentId: string): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `/api/v1/agents/${encodeSegment(agentId, "agentId")}/retire`,
    )) as Record<string, unknown>;
  }

  async promote(agentId: string): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `/api/v1/agents/${encodeSegment(agentId, "agentId")}/promote`,
    )) as Record<string, unknown>;
  }

  async generate(
    description: string,
    options: GenerateAgentOptions = {},
  ): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      description,
      deploy: options.deploy ?? false,
    };
    if (options.companyId) payload.company_id = options.companyId;
    return (await this.http.post("/api/v1/agents/generate", payload)) as Record<string, unknown>;
  }

  async delegate(agentId: string, body: Record<string, unknown> = {}): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `/api/v1/agents/${encodeSegment(agentId, "agentId")}/delegate`,
      body,
    )) as Record<string, unknown>;
  }
}

class ConnectorsResource {
  constructor(private http: HttpClient) {}

  async list(category?: string): Promise<Record<string, unknown>[]> {
    const params = category ? { category } : undefined;
    const data = (await this.http.get("/api/v1/connectors", params)) as any;
    return data.items ?? data;
  }

  async get(connectorId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/connectors/${encodeSegment(connectorId, "connectorId")}`)) as Record<string, unknown>;
  }

  async health(connectorId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/connectors/${encodeSegment(connectorId, "connectorId")}/health`)) as Record<string, unknown>;
  }

  async test(connectorId: string): Promise<Record<string, unknown>> {
    return (await this.http.post(`/api/v1/connectors/${encodeSegment(connectorId, "connectorId")}/test`)) as Record<string, unknown>;
  }
}

class SOPResource {
  constructor(private http: HttpClient) {}

  async parseText(text: string, domainHint?: string, llmModel?: string): Promise<SOPParseResult> {
    const payload: Record<string, unknown> = {
      text,
      domain_hint: domainHint ?? "",
    };
    if (llmModel) payload.llm_model = llmModel;
    return (await this.http.post("/api/v1/sop/parse-text", payload)) as SOPParseResult;
  }

  async upload(file: Blob, filename: string, domainHint = ""): Promise<SOPParseResult> {
    const form = new FormData();
    form.append("file", file, filename);
    form.append("domain_hint", domainHint);
    return (await this.http.upload("/api/v1/sop/upload", form)) as SOPParseResult;
  }

  async deploy(config: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/sop/deploy", { config })) as Record<string, unknown>;
  }
}

class A2AResource {
  constructor(private http: HttpClient) {}

  async agentCard(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/a2a/agent-card")) as Record<string, unknown>;
  }

  async agents(): Promise<AgentSkill[]> {
    const data = (await this.http.get("/api/v1/a2a/agents")) as any;
    return data.agents ?? [];
  }

  async standardAgentCard(): Promise<Record<string, unknown>> {
    return (await this.http.get("/.well-known/agent-card.json", undefined, { "A2A-Version": "1.0" })) as Record<string, unknown>;
  }

  async extendedAgentCard(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/a2a/extendedAgentCard", undefined, { "A2A-Version": "1.0" })) as Record<string, unknown>;
  }

  async sendMessage(
    text: string,
    options: { agentType?: string; companyId?: string } = {},
  ): Promise<Record<string, unknown>> {
    if (!!options.agentType !== !!options.companyId) {
      throw new Error("agentType and companyId must be provided together");
    }
    const metadata = options.agentType
      ? { agentType: options.agentType, companyId: options.companyId }
      : {};
    return (await this.http.post("/api/v1/a2a/message:send", {
      message: {
        messageId: crypto.randomUUID(), role: "ROLE_USER",
        parts: [{ text }], metadata,
      },
    }, "application/a2a+json", { "A2A-Version": "1.0" })) as Record<string, unknown>;
  }

  async *streamMessage(
    text: string,
    options: { agentType?: string; companyId?: string } = {},
  ): AsyncGenerator<StreamEvent> {
    if (!!options.agentType !== !!options.companyId) {
      throw new Error("agentType and companyId must be provided together");
    }
    const metadata = options.agentType
      ? { agentType: options.agentType, companyId: options.companyId }
      : {};
    yield* this.http.streamSse(
      "/api/v1/a2a/message:stream",
      {
        message: {
          messageId: crypto.randomUUID(),
          role: "ROLE_USER",
          parts: [{ text }],
          metadata,
        },
      },
      { headers: { "Content-Type": "application/a2a+json", "A2A-Version": "1.0" } },
    );
  }

  async getTask(taskId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/a2a/tasks/${encodeSegment(taskId, "taskId")}`)) as Record<string, unknown>;
  }

  async createBuyerAccess(input: {
    merchantId: string; sellerAgentId: string; buyerAgentId: string; expiresDays?: number;
  }): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/a2a/commerce/buyer-access", {
      merchant_id: input.merchantId, seller_agent_id: input.sellerAgentId,
      buyer_agent_id: input.buyerAgentId, expires_days: input.expiresDays ?? 7,
    })) as Record<string, unknown>;
  }

  async listBuyerAccess(merchantId: string): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/a2a/commerce/buyer-access", {
      merchant_id: merchantId,
    })) as Record<string, unknown>;
  }

  async revokeBuyerAccess(accessId: string): Promise<Record<string, unknown>> {
    return (await this.http.delete(
      `/api/v1/a2a/commerce/buyer-access/${encodeSegment(accessId, "accessId")}`,
    )) as Record<string, unknown>;
  }
}

class MCPResource {
  constructor(
    private http: HttpClient,
    private runs: RunsResource,
  ) {}

  async tools(): Promise<MCPTool[]> {
    const data = (await this.http.get("/api/v1/mcp/tools")) as any;
    return data.tools ?? [];
  }

  async call(
    toolName: string,
    args?: Record<string, unknown>,
    options: HybridRunOptions = {},
  ): Promise<MCPCallResult> {
    const headers = buildHybridHeaders(options);
    const res = await this.http.postRaw(
      "/api/v1/mcp/call",
      {
        name: toolName,
        arguments: args ?? {},
      },
      "application/json",
      headers,
      undefined,
      options.signal,
    );
    const body = (res.data ?? {}) as Record<string, unknown>;
    if (res.status === 202 && shouldWaitFor202(options)) {
      const runId = String(body.run_id ?? "");
      if (runId) {
        const finalRun = await this.runs.wait(runId, {
          timeoutMs: options.waitTimeoutMs,
          pollIntervalMs: options.pollIntervalMs,
          signal: options.signal,
        });
        return unwrapCompletedRun(finalRun) as MCPCallResult;
      }
    }
    return body as MCPCallResult;
  }

  async stream(
    method: string,
    params?: Record<string, unknown>,
    id: string | number = 1,
    sessionId?: string,
  ): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = { jsonrpc: "2.0", id, method };
    if (params !== undefined) payload.params = params;
    const headers: Record<string, string> = sessionId ? { "Mcp-Session-Id": sessionId } : {};
    return (await this.http.post("/api/v1/mcp/stream", payload, "application/json", headers)) as Record<
      string,
      unknown
    >;
  }

  async *streamSse(
    method: string,
    params?: Record<string, unknown>,
    id: string | number = 1,
    options: { sessionId?: string; signal?: AbortSignal; idleTimeoutMs?: number } = {},
  ): AsyncGenerator<StreamEvent> {
    const payload: Record<string, unknown> = { jsonrpc: "2.0", id, method };
    if (params !== undefined) payload.params = params;
    const headers: Record<string, string> = {};
    if (options.sessionId) headers["Mcp-Session-Id"] = options.sessionId;
    yield* this.http.streamSse("/api/v1/mcp/stream", payload, {
      headers,
      signal: options.signal,
      idleTimeoutMs: options.idleTimeoutMs,
    });
  }
}

class CasesResource {
  constructor(private http: HttpClient) {}

  private casePath(caseRef: string): string {
    if (!/^case_[0-9a-f]{24}$/.test(caseRef)) {
      throw new Error("caseRef must be a case_ identifier with 24 lowercase hex characters");
    }
    return `/api/v1/governed-cases/${encodeURIComponent(caseRef)}`;
  }

  async submit(
    application: Record<string, unknown>,
    purpose: string,
    policyId?: string,
  ): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = { application, purpose };
    if (policyId !== undefined) payload.policy_id = policyId;
    return (await this.http.post("/api/v1/governed-cases", payload)) as Record<string, unknown>;
  }

  async list(options: { state?: string; limit?: number } = {}): Promise<Record<string, unknown>[]> {
    const limit = options.limit ?? 50;
    if (!Number.isInteger(limit) || limit < 1 || limit > 200) {
      throw new RangeError("limit must be between 1 and 200");
    }
    const params: Record<string, string> = { limit: String(limit) };
    if (options.state !== undefined) params.state = options.state;
    const data = (await this.http.get("/api/v1/governed-cases", params)) as { cases: Record<string, unknown>[] };
    return data.cases;
  }

  async get(caseRef: string): Promise<Record<string, unknown>> {
    return (await this.http.get(this.casePath(caseRef))) as Record<string, unknown>;
  }

  async investigate(caseRef: string): Promise<Record<string, unknown>> {
    return (await this.http.post(`${this.casePath(caseRef)}/investigate`)) as Record<string, unknown>;
  }
}

class WorkflowsResource {
  constructor(private http: HttpClient) {}

  async templates(domain?: string): Promise<Record<string, unknown>[]> {
    const params = domain ? { domain } : undefined;
    const data = (await this.http.get("/api/v1/workflows/templates", params)) as any;
    return data.items ?? data;
  }

  async list(options: { page?: number; perPage?: number; companyId?: string } = {}): Promise<Record<string, unknown>> {
    const params: Record<string, string> = {
      page: String(options.page ?? 1),
      per_page: String(options.perPage ?? 20),
    };
    if (options.companyId) params.company_id = options.companyId;
    return (await this.http.get("/api/v1/workflows", params)) as Record<string, unknown>;
  }

  async generate(description: string, options: { deploy?: boolean } = {}): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/workflows/generate", {
      description,
      deploy: options.deploy ?? false,
    })) as Record<string, unknown>;
  }

  async create(options: WorkflowCreateOptions): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      name: options.name,
      version: options.version ?? "1.0",
      definition: options.definition,
      replan_on_failure: options.replanOnFailure ?? false,
    };
    if (options.description !== undefined) payload.description = options.description;
    if (options.domain !== undefined) payload.domain = options.domain;
    if (options.triggerType !== undefined) payload.trigger_type = options.triggerType;
    if (options.triggerConfig !== undefined) payload.trigger_config = options.triggerConfig;
    if (options.companyId !== undefined) payload.company_id = options.companyId;
    return (await this.http.post("/api/v1/workflows", payload)) as Record<string, unknown>;
  }

  async get(workflowId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/workflows/${encodeSegment(workflowId, "workflowId")}`)) as Record<string, unknown>;
  }

  async delete(workflowId: string): Promise<Record<string, unknown>> {
    return (await this.http.delete(
      `/api/v1/workflows/${encodeSegment(workflowId, "workflowId")}`,
    )) as Record<string, unknown>;
  }

  async run(workflowId: string, options: WorkflowRunOptions = {}): Promise<Record<string, unknown>> {
    return (await this.http.post(`/api/v1/workflows/${encodeSegment(workflowId, "workflowId")}/run`, {
      payload: options.payload ?? {},
    })) as Record<string, unknown>;
  }

  async getRun(runId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/workflows/runs/${encodeSegment(runId, "runId")}`)) as Record<string, unknown>;
  }

  async cancelRun(runId: string): Promise<Record<string, unknown>> {
    return (await this.http.post(`/api/v1/workflows/runs/${encodeSegment(runId, "runId")}/cancel`)) as Record<string, unknown>;
  }

  async listRuns(
    workflowId: string,
    options: { page?: number; perPage?: number } = {},
  ): Promise<Record<string, unknown>> {
    return (await this.http.get(
      `/api/v1/workflows/${encodeSegment(workflowId, "workflowId")}/runs`,
      {
        page: String(options.page ?? 1),
        per_page: String(options.perPage ?? 20),
      },
    )) as Record<string, unknown>;
  }

  async validate(definition: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/workflows/validate", { definition })) as Record<
      string,
      unknown
    >;
  }

  async graph(workflowId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(
      `/api/v1/workflows/${encodeSegment(workflowId, "workflowId")}/graph`,
    )) as Record<string, unknown>;
  }
}

class KnowledgeResource {
  constructor(private http: HttpClient) {}

  async search(query: string, options: { topK?: number } = {}): Promise<KnowledgeSearchResult[]> {
    const data = (await this.http.post("/api/v1/knowledge/search", {
      query,
      top_k: options.topK ?? 5,
    })) as any;
    return data.results ?? data;
  }

  async supportedTypes(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/knowledge/supported-types")) as Record<string, unknown>;
  }

  async upload(
    file: Blob,
    filename: string,
    options: { duplicatePolicy?: "reject" | "replace" | "allow_duplicate" } = {},
  ): Promise<Record<string, unknown>> {
    const form = new FormData();
    form.append("file", file, filename);
    const policy = options.duplicatePolicy ?? "reject";
    return (await this.http.upload("/api/v1/knowledge/upload", form, {
      replace: String(policy === "replace"),
      allow_duplicate: String(policy === "allow_duplicate"),
    })) as Record<string, unknown>;
  }

  async documents(options: { page?: number; perPage?: number } = {}): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/knowledge/documents", {
      page: String(options.page ?? 1),
      per_page: String(options.perPage ?? 20),
    })) as Record<string, unknown>;
  }

  async delete(documentId: string): Promise<Record<string, unknown>> {
    return (await this.http.delete(`/api/v1/knowledge/documents/${encodeSegment(documentId, "documentId")}`)) as Record<string, unknown>;
  }

  async health(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/knowledge/health")) as Record<string, unknown>;
  }

  async stats(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/knowledge/stats")) as Record<string, unknown>;
  }
}

class VoiceResource {
  constructor(private http: HttpClient) {}

  async status(agentId?: string): Promise<Record<string, unknown>> {
    return (await this.http.get(
      "/api/v1/voice/status",
      agentId ? { agent_id: agentId } : undefined,
    )) as Record<string, unknown>;
  }

  async saveConfig(config: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/voice/config", config)) as Record<string, unknown>;
  }

  async testConnection(provider: string, credentials: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/voice/test-connection", {
      provider,
      credentials,
    })) as Record<string, unknown>;
  }

  async runtimeHealth(agentId: string): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/voice/runtime/health", {
      agent_id: agentId,
    })) as Record<string, unknown>;
  }

  async calls(agentId: string, limit = 25): Promise<Record<string, unknown>[]> {
    return (await this.http.get("/api/v1/voice/calls", {
      agent_id: agentId,
      limit: String(limit),
    })) as Record<string, unknown>[];
  }

  /** Place a real outbound call. This can incur provider charges. */
  async placeOutboundCall(agentId: string, toNumber: string): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/voice/calls/outbound", {
      agent_id: agentId,
      to_number: toNumber,
    })) as Record<string, unknown>;
  }

  async engines(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/voice/engines")) as Record<string, unknown>;
  }

  async transcribe(
    file: Blob,
    filename: string,
    options: {
      language?: string;
      engine?: string;
      storeInVault?: boolean;
      companyId?: string;
      threadId?: string;
      keyterms?: string;
    } = {},
  ): Promise<Record<string, unknown>> {
    const form = new FormData();
    form.append("file", file, filename);
    form.append("language", options.language ?? "en-IN");
    form.append("engine", options.engine ?? "auto");
    form.append("store_in_vault", String(options.storeInVault ?? false));
    if (options.companyId) form.append("company_id", options.companyId);
    if (options.threadId) form.append("thread_id", options.threadId);
    if (options.keyterms) form.append("keyterms", options.keyterms);
    return (await this.http.upload("/api/v1/voice/transcribe", form)) as Record<string, unknown>;
  }

  async synthesize(
    text: string,
    options: {
      language?: string;
      engine?: string;
      voice?: string;
      speakingRate?: number;
    } = {},
  ): Promise<ArrayBuffer> {
    const payload: Record<string, unknown> = {
      text,
      language: options.language ?? "en-IN",
      engine: options.engine ?? "auto",
      speaking_rate: options.speakingRate ?? 1.0,
      response_mode: "audio",
    };
    if (options.voice !== undefined) payload.voice = options.voice;
    return this.http.postBytes("/api/v1/voice/synthesize:stream", payload);
  }

  async *synthesizeStream(
    text: string,
    options: {
      language?: string;
      engine?: string;
      voice?: string;
      speakingRate?: number;
    } = {},
  ): AsyncGenerator<StreamEvent> {
    const payload: Record<string, unknown> = {
      text,
      language: options.language ?? "en-IN",
      engine: options.engine ?? "auto",
      speaking_rate: options.speakingRate ?? 1.0,
      response_mode: "sse",
    };
    if (options.voice !== undefined) payload.voice = options.voice;
    yield* this.http.streamSse("/api/v1/voice/synthesize:stream", payload);
  }

  async createSession(options: {
    agentId?: string;
    threadId?: string;
    companyId?: string;
    engineMode?: string;
    /** @deprecated Use engineMode. */
    pipelineMode?: string;
    realtimeProvider?: "realtime_openai" | "realtime_gemini";
    transport?: string;
    language?: string;
    /** @deprecated Use language. */
    locale?: string;
    sttEngine?: string;
    ttsEngine?: string;
  } = {}): Promise<Record<string, unknown>> {
    const resolvedTransport =
      options.transport === "ws" || !options.transport ? "websocket" : options.transport;
    const payload: Record<string, unknown> = {
      engine_mode: options.engineMode ?? options.pipelineMode ?? "cascaded_governed",
      transport: resolvedTransport,
      language: options.language ?? options.locale ?? "en-IN",
      stt_engine: options.sttEngine ?? "auto",
      tts_engine: options.ttsEngine ?? "auto",
    };
    if (options.agentId) payload.agent_id = options.agentId;
    if (options.threadId) payload.thread_id = options.threadId;
    if (options.companyId) payload.company_id = options.companyId;
    if (options.realtimeProvider) payload.realtime_provider = options.realtimeProvider;
    return (await this.http.post("/api/v1/voice/sessions", payload)) as Record<string, unknown>;
  }

  async listSessions(options: { agentId?: string; threadId?: string; limit?: number } = {}): Promise<Record<string, unknown>> {
    const params: Record<string, string> = { limit: String(options.limit ?? 25) };
    if (options.agentId) params.agent_id = options.agentId;
    if (options.threadId) params.thread_id = options.threadId;
    return (await this.http.get("/api/v1/voice/sessions", params)) as Record<string, unknown>;
  }

  async getSession(sessionId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/voice/sessions/${encodeSegment(sessionId, "sessionId")}`)) as Record<string, unknown>;
  }

  async stepUp(
    sessionId: string,
    options: { action: "initiate_dtmf" | "verify_grant"; expectedDtmfCode?: string; grantToken?: string },
  ): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = { action: options.action };
    if (options.expectedDtmfCode !== undefined) payload.expected_dtmf_code = options.expectedDtmfCode;
    if (options.grantToken !== undefined) payload.grant_token = options.grantToken;
    return (await this.http.post(
      `/api/v1/voice/sessions/${encodeSegment(sessionId, "sessionId")}/step-up`,
      payload,
    )) as Record<string, unknown>;
  }

  async closeSession(
    sessionId: string,
    options: { saveRecordingToVault?: boolean } = {},
  ): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `/api/v1/voice/sessions/${encodeSegment(sessionId, "sessionId")}/close`,
      { save_recording_to_vault: options.saveRecordingToVault ?? false },
    )) as Record<string, unknown>;
  }
}

class RPAResource {
  constructor(
    private http: HttpClient,
    private runs: RunsResource,
  ) {}

  async scripts(): Promise<Record<string, unknown>[]> {
    return (await this.http.get("/api/v1/rpa/scripts")) as Record<string, unknown>[];
  }

  async history(limit = 50): Promise<Record<string, unknown>[]> {
    return (await this.http.get("/api/v1/rpa/history", { limit: String(limit) })) as Record<string, unknown>[];
  }

  /** Run an RPA script. The selected script may perform external actions. */
  async run(
    scriptId: string,
    params: Record<string, unknown> = {},
    options: HybridRunOptions = {},
  ): Promise<Record<string, unknown>> {
    const headers = buildHybridHeaders(options);
    const res = await this.http.postRaw(
      `/api/v1/rpa/scripts/${encodeSegment(scriptId, "scriptId")}/run`,
      { params },
      "application/json",
      headers,
      undefined,
      options.signal,
    );
    const body = (res.data ?? {}) as Record<string, unknown>;
    if (res.status === 202 && shouldWaitFor202(options)) {
      const runId = String(body.run_id ?? "");
      if (runId) {
        const finalRun = await this.runs.wait(runId, {
          timeoutMs: options.waitTimeoutMs,
          pollIntervalMs: options.pollIntervalMs,
          signal: options.signal,
        });
        return unwrapCompletedRun(finalRun);
      }
    }
    return body;
  }
}

class BridgesResource {
  constructor(private http: HttpClient) {}

  async list(): Promise<Record<string, unknown>[]> {
    return (await this.http.get("/api/v1/bridge/list")) as Record<string, unknown>[];
  }

  async register(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/bridge/register", data)) as Record<string, unknown>;
  }

  async status(bridgeId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/bridge/${encodeSegment(bridgeId, "bridgeId")}/status`)) as Record<string, unknown>;
  }

  async deregister(bridgeId: string): Promise<Record<string, unknown>> {
    return (await this.http.delete(`/api/v1/bridge/${encodeSegment(bridgeId, "bridgeId")}`)) as Record<string, unknown>;
  }

  async route(connectorType: string, payload: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(`/api/v1/bridge/route/${encodeSegment(connectorType, "connectorType")}`, payload)) as Record<string, unknown>;
  }
}

class CommerceResource {
  private prefix = "/api/v1/commerce/runtime";

  constructor(private http: HttpClient) {}

  async createOnboardingPacket(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(`${this.prefix}/seller-agents/onboarding-packets`, data)) as Record<string, unknown>;
  }

  async onboardingPacket(packetId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`${this.prefix}/seller-agents/onboarding-packets/${encodeSegment(packetId, "packetId")}`)) as Record<string, unknown>;
  }

  async configureShopify(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(`${this.prefix}/seller-agents/connectors/shopify/credentials`, data)) as Record<string, unknown>;
  }

  async shopifyStatus(merchantId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`${this.prefix}/seller-agents/connectors/shopify/status`, {
      merchant_id: merchantId,
    })) as Record<string, unknown>;
  }

  async syncShopify(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(`${this.prefix}/seller-agents/shopify/sync`, data)) as Record<string, unknown>;
  }

  async requestGrantexAuthority(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(`${this.prefix}/authority/grantex/request`, data)) as Record<string, unknown>;
  }

  async cacheArtifacts(artifacts: Record<string, unknown>[], buyerAgentId?: string): Promise<Record<string, unknown>> {
    return (await this.http.post(`${this.prefix}/artifacts/cache`, {
      artifacts,
      buyer_agent_id: buyerAgentId,
    })) as Record<string, unknown>;
  }

  async ask(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(`${this.prefix}/buyer-sessions/ask`, data)) as Record<string, unknown>;
  }

  async products(
    merchantId: string,
    options: { sellerAgentId?: string; query?: string } = {},
  ): Promise<Record<string, unknown>> {
    const params: Record<string, string> = { merchant_id: merchantId };
    if (options.sellerAgentId) params.seller_agent_id = options.sellerAgentId;
    if (options.query) params.q = options.query;
    return (await this.http.get(`${this.prefix}/products`, params)) as Record<string, unknown>;
  }

  async protocolAdapters(
    merchantId: string,
    sellerAgentId: string,
    buyerAgentId?: string,
  ): Promise<Record<string, unknown>> {
    const params: Record<string, string> = {
      merchant_id: merchantId,
      seller_agent_id: sellerAgentId,
    };
    if (buyerAgentId) params.buyer_agent_id = buyerAgentId;
    return (await this.http.get(`${this.prefix}/protocol-adapters`, params)) as Record<string, unknown>;
  }

  async protocolAdapter(
    surface: string,
    merchantId: string,
    sellerAgentId: string,
    buyerAgentId?: string,
  ): Promise<Record<string, unknown>> {
    const params: Record<string, string> = {
      merchant_id: merchantId,
      seller_agent_id: sellerAgentId,
    };
    if (buyerAgentId) params.buyer_agent_id = buyerAgentId;
    return (await this.http.get(`${this.prefix}/protocol-adapters/${encodeSegment(surface, "surface")}`, params)) as Record<string, unknown>;
  }

  async bridgeSurfaces(): Promise<Record<string, unknown>> {
    return (await this.http.get(`${this.prefix}/bridges/surfaces`)) as Record<string, unknown>;
  }

  async verifyMandateCapability(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `${this.prefix}/providers/plural-pine/mandate-capability/verify`,
      data,
    )) as Record<string, unknown>;
  }

  /** Prepare a non-executing purchase handoff. */
  async preparePurchase(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(`${this.prefix}/purchase/prepare`, data)) as Record<string, unknown>;
  }

  async offlinePosReadiness(): Promise<Record<string, unknown>> {
    return (await this.http.get(`${this.prefix}/pos/offline/readiness`)) as Record<string, unknown>;
  }

  async createOfflinePosHandoff(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(`${this.prefix}/pos/offline/handoffs`, data)) as Record<string, unknown>;
  }

  async confirmOfflinePosHandoff(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(`${this.prefix}/pos/offline/confirmations`, data)) as Record<string, unknown>;
  }

  async simulateOfflinePosConfirmation(data: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(`${this.prefix}/pos/offline/simulator/confirm`, data)) as Record<string, unknown>;
  }
}

class MediaResource {
  constructor(private http: HttpClient) {}

  async upload(
    file: Blob,
    filename = "upload.bin",
    options: {
      source?: string;
      companyId?: string;
      threadId?: string;
      normalizeAudio?: boolean;
    } = {},
  ): Promise<Record<string, unknown>> {
    const form = new FormData();
    form.append("file", file, filename);
    form.append("source", options.source ?? "chat_upload");
    form.append("normalize_audio", String(options.normalizeAudio ?? false));
    if (options.companyId) form.append("company_id", options.companyId);
    if (options.threadId) form.append("thread_id", options.threadId);
    return (await this.http.upload("/api/v1/media/uploads", form)) as Record<string, unknown>;
  }

  async get(assetId: string, options: { companyId?: string } = {}): Promise<Record<string, unknown>> {
    const params = options.companyId ? { company_id: options.companyId } : undefined;
    return (await this.http.get(`/api/v1/media/${encodeSegment(assetId, "assetId")}`, params)) as Record<string, unknown>;
  }

  async download(
    assetId: string,
    options: { disposition?: "attachment" | "inline"; companyId?: string } = {},
  ): Promise<ArrayBuffer> {
    const params: Record<string, string> = { disposition: options.disposition ?? "attachment" };
    if (options.companyId) params.company_id = options.companyId;
    return this.http.getBytes(`/api/v1/media/${encodeSegment(assetId, "assetId")}/content`, params);
  }

  async delete(assetId: string, options: { companyId?: string } = {}): Promise<Record<string, unknown>> {
    const params = options.companyId ? { company_id: options.companyId } : undefined;
    return (await this.http.delete(`/api/v1/media/${encodeSegment(assetId, "assetId")}`, params)) as Record<string, unknown>;
  }
}

class ChatResource {
  constructor(
    private http: HttpClient,
    private runs: RunsResource,
  ) {}

  async query(
    query: string,
    options: HybridRunOptions & {
      companyId?: string;
      agentId?: string;
      threadId?: string;
      attachments?: string[];
      contentBlocks?: Record<string, unknown>[];
    } = {},
  ): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      query,
      company_id: options.companyId ?? "",
      agent_id: options.agentId ?? "",
      thread_id: options.threadId ?? "",
    };
    if (options.attachments !== undefined) payload.attachments = options.attachments;
    if (options.contentBlocks !== undefined) payload.content_blocks = options.contentBlocks;
    const headers = buildHybridHeaders(options);
    const res = await this.http.postRaw(
      "/api/v1/chat/query",
      payload,
      "application/json",
      headers,
      undefined,
      options.signal,
    );
    const body = (res.data ?? {}) as Record<string, unknown>;
    if (res.status === 202 && shouldWaitFor202(options)) {
      const runId = String(body.run_id ?? "");
      if (runId) {
        const finalRun = await this.runs.wait(runId, {
          timeoutMs: options.waitTimeoutMs,
          pollIntervalMs: options.pollIntervalMs,
          signal: options.signal,
        });
        return unwrapCompletedRun(finalRun);
      }
    }
    return body;
  }

  async history(options: { companyId?: string; agentId?: string } = {}): Promise<Record<string, unknown>> {
    const params: Record<string, string> = {};
    if (options.companyId) params.company_id = options.companyId;
    if (options.agentId) params.agent_id = options.agentId;
    return (await this.http.get(
      "/api/v1/chat/history",
      Object.keys(params).length > 0 ? params : undefined,
    )) as Record<string, unknown>;
  }

  async status(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/chat/status")) as Record<string, unknown>;
  }

  async listThreads(options: {
    companyId?: string;
    agentId?: string;
    search?: string;
    includeArchived?: boolean;
    limit?: number;
  } = {}): Promise<Record<string, unknown>> {
    const params: Record<string, string> = {
      include_archived: String(options.includeArchived ?? false),
      limit: String(options.limit ?? 50),
    };
    if (options.companyId) params.company_id = options.companyId;
    if (options.agentId) params.agent_id = options.agentId;
    if (options.search) params.search = options.search;
    return (await this.http.get("/api/v1/chat/threads", params)) as Record<string, unknown>;
  }

  async createThread(options: {
    companyId?: string;
    agentId?: string;
    title?: string;
  } = {}): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      company_id: options.companyId ?? "",
      agent_id: options.agentId ?? "",
    };
    if (options.title !== undefined) payload.title = options.title;
    return (await this.http.post("/api/v1/chat/threads", payload)) as Record<string, unknown>;
  }

  async getThread(threadId: string, options: { limit?: number } = {}): Promise<Record<string, unknown>> {
    return (await this.http.get(
      `/api/v1/chat/threads/${encodeSegment(threadId, "threadId")}`,
      { limit: String(options.limit ?? 100) },
    )) as Record<string, unknown>;
  }

  async updateThread(
    threadId: string,
    patch: { title?: string; pinned?: boolean; archived?: boolean },
  ): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {};
    if (patch.title !== undefined) payload.title = patch.title;
    if (patch.pinned !== undefined) payload.pinned = patch.pinned;
    if (patch.archived !== undefined) payload.archived = patch.archived;
    return (await this.http.patch(
      `/api/v1/chat/threads/${encodeSegment(threadId, "threadId")}`,
      payload,
    )) as Record<string, unknown>;
  }

  async deleteThread(threadId: string): Promise<Record<string, unknown>> {
    return (await this.http.delete(`/api/v1/chat/threads/${encodeSegment(threadId, "threadId")}`)) as Record<string, unknown>;
  }

  async *streamMessage(
    threadId: string,
    options: {
      query: string;
      companyId?: string;
      agentId?: string;
      attachments?: string[];
      contentBlocks?: Record<string, unknown>[];
      parentMessageId?: string;
    },
  ): AsyncGenerator<StreamEvent> {
    const payload: Record<string, unknown> = {
      query: options.query,
      company_id: options.companyId ?? "",
      agent_id: options.agentId ?? "",
    };
    if (options.attachments !== undefined) payload.attachments = options.attachments;
    if (options.contentBlocks !== undefined) payload.content_blocks = options.contentBlocks;
    if (options.parentMessageId !== undefined) payload.parent_message_id = options.parentMessageId;
    yield* this.http.streamSse(
      `/api/v1/chat/threads/${encodeSegment(threadId, "threadId")}/messages:stream`,
      payload,
    );
  }
}

class MemoryResource {
  constructor(private http: HttpClient) {}

  async policy(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/memory/policy")) as Record<string, unknown>;
  }

  async recall(
    subject: string,
    query?: string,
    limit = 10,
    options: { agentId?: string } = {},
  ): Promise<Record<string, unknown>> {
    const params: Record<string, string> = { subject, limit: String(limit) };
    if (query) params.q = query;
    if (options.agentId) params.agent_id = options.agentId;
    return (await this.http.get("/api/v1/memory", params)) as Record<string, unknown>;
  }

  async remember(data: {
    subject: string;
    content: string;
    kind?: string;
    importance?: number;
    agentId?: string;
    retentionDays?: number;
  }): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      subject: data.subject,
      content: data.content,
      kind: data.kind ?? "fact",
      importance: data.importance ?? 3,
    };
    if (data.agentId !== undefined) payload.agent_id = data.agentId;
    if (data.retentionDays !== undefined) payload.retention_days = data.retentionDays;
    return (await this.http.post("/api/v1/memory", payload)) as Record<string, unknown>;
  }

  async erase(subject: string, options: { agentId?: string } = {}): Promise<Record<string, unknown>> {
    const params: Record<string, string> = { subject };
    if (options.agentId) params.agent_id = options.agentId;
    return (await this.http.delete("/api/v1/memory", params)) as Record<string, unknown>;
  }

  async prune(): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/memory/prune")) as Record<string, unknown>;
  }
}

class EvalsResource {
  constructor(
    private http: HttpClient,
    private runs: RunsResource,
  ) {}

  async summary(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/evals")) as Record<string, unknown>;
  }

  async listDatasets(options: { includeArchived?: boolean } = {}): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/eval-datasets", {
      include_archived: String(options.includeArchived ?? false),
    })) as Record<string, unknown>;
  }

  async createDataset(input: {
    name: string;
    cases: Record<string, unknown>[];
    description?: string;
    note?: string;
  }): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = { name: input.name, cases: input.cases };
    if (input.description !== undefined) payload.description = input.description;
    if (input.note !== undefined) payload.note = input.note;
    return (await this.http.post("/api/v1/eval-datasets", payload)) as Record<string, unknown>;
  }

  async getDataset(datasetId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/eval-datasets/${encodeSegment(datasetId, "datasetId")}`)) as Record<string, unknown>;
  }

  async addDatasetVersion(
    datasetId: string,
    input: { cases: Record<string, unknown>[]; note?: string; expectedLatest?: number },
  ): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = { cases: input.cases };
    if (input.note !== undefined) payload.note = input.note;
    if (input.expectedLatest !== undefined) payload.expected_latest = input.expectedLatest;
    return (await this.http.post(
      `/api/v1/eval-datasets/${encodeSegment(datasetId, "datasetId")}/versions`,
      payload,
    )) as Record<string, unknown>;
  }

  async archiveDataset(datasetId: string): Promise<Record<string, unknown>> {
    return (await this.http.delete(`/api/v1/eval-datasets/${encodeSegment(datasetId, "datasetId")}`)) as Record<string, unknown>;
  }

  async runDataset(
    datasetId: string,
    input: HybridRunOptions & {
      model: string;
      version?: number;
      system?: string;
      agentId?: string;
      maxTokens?: number;
      offset?: number;
      limit?: number;
      judges?: string[];
      judgeModel?: string;
      promptLabel?: string;
      store?: boolean;
    },
  ): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      model: input.model,
      offset: input.offset ?? 0,
      limit: input.limit ?? 25,
      store: input.store ?? true,
    };
    if (input.version !== undefined) payload.version = input.version;
    if (input.system !== undefined) payload.system = input.system;
    if (input.agentId !== undefined) payload.agent_id = input.agentId;
    if (input.maxTokens !== undefined) payload.max_tokens = input.maxTokens;
    if (input.judges !== undefined) payload.judges = input.judges;
    if (input.judgeModel !== undefined) payload.judge_model = input.judgeModel;
    if (input.promptLabel !== undefined) payload.prompt_label = input.promptLabel;
    const headers = buildHybridHeaders(input);
    const res = await this.http.postRaw(
      `/api/v1/eval-datasets/${encodeSegment(datasetId, "datasetId")}/run`,
      payload,
      "application/json",
      headers,
      undefined,
      input.signal,
    );
    const body = (res.data ?? {}) as Record<string, unknown>;
    if (res.status === 202 && shouldWaitFor202(input)) {
      const runId = String(body.run_id ?? "");
      if (runId) {
        const finalRun = await this.runs.wait(runId, {
          timeoutMs: input.waitTimeoutMs,
          pollIntervalMs: input.pollIntervalMs,
          signal: input.signal,
        });
        return unwrapCompletedRun(finalRun);
      }
    }
    return body;
  }

  async listRuns(datasetId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/eval-datasets/${encodeSegment(datasetId, "datasetId")}/runs`)) as Record<string, unknown>;
  }

  async compareModels(datasetId: string, options: { version?: number } = {}): Promise<Record<string, unknown>> {
    const params = options.version !== undefined ? { version: String(options.version) } : undefined;
    return (await this.http.get(
      `/api/v1/eval-datasets/${encodeSegment(datasetId, "datasetId")}/compare`,
      params,
    )) as Record<string, unknown>;
  }

  async getRun(runId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/eval-runs/${encodeSegment(runId, "runId")}`)) as Record<string, unknown>;
  }
}

class GuardrailsResource {
  constructor(private http: HttpClient) {}

  async status(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/guardrails/status")) as Record<string, unknown>;
  }

  async listRules(options: { includeDisabled?: boolean } = {}): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/guardrails/rules", {
      include_disabled: String(options.includeDisabled ?? false),
    })) as Record<string, unknown>;
  }

  async evaluate(
    text: string,
    options: {
      stage?: "input" | "retrieval" | "output" | "action";
      agentId?: string;
      useCase?: string;
      riskTier?: string;
      context?: string[];
      userInput?: string[];
    } = {},
  ): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      stage: options.stage ?? "input",
      text,
    };
    if (options.agentId !== undefined) payload.agent_id = options.agentId;
    if (options.useCase !== undefined) payload.use_case = options.useCase;
    if (options.riskTier !== undefined) payload.risk_tier = options.riskTier;
    if (options.context !== undefined) payload.context = options.context;
    if (options.userInput !== undefined) payload.user_input = options.userInput;
    return (await this.http.post("/api/v1/guardrails/evaluate", payload)) as Record<string, unknown>;
  }

  async check(
    text: string,
    stage: "input" | "retrieval" | "output" | "action" = "input",
  ): Promise<Record<string, unknown>> {
    return this.evaluate(text, { stage });
  }

  async contentSafetyCheck(
    text: string,
    config?: Record<string, unknown>,
  ): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = { text };
    if (config !== undefined) payload.config = config;
    return (await this.http.post("/api/v1/content-safety/check", payload)) as Record<string, unknown>;
  }
}

class ApprovalsResource {
  constructor(private http: HttpClient) {}

  async list(options: {
    status?: string;
    domain?: string;
    priority?: string;
    includeExpired?: boolean;
    page?: number;
    perPage?: number;
  } = {}): Promise<Record<string, unknown>> {
    const params: Record<string, string> = {
      include_expired: String(options.includeExpired ?? false),
      page: String(options.page ?? 1),
      per_page: String(options.perPage ?? 20),
    };
    if (options.status !== undefined) params.status = options.status;
    if (options.domain !== undefined) params.domain = options.domain;
    if (options.priority !== undefined) params.priority = options.priority;
    return (await this.http.get("/api/v1/approvals", params)) as Record<string, unknown>;
  }

  async listPending(options: {
    domain?: string;
    priority?: string;
    page?: number;
    perPage?: number;
  } = {}): Promise<Record<string, unknown>> {
    return this.list({ ...options, status: "pending" });
  }

  async decide(
    hitlId: string,
    decision: "approve" | "reject" | "defer",
    notes = "",
  ): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `/api/v1/approvals/${encodeSegment(hitlId, "hitlId")}/decide`,
      { decision, notes },
    )) as Record<string, unknown>;
  }
}

class ToolRegistryResource {
  constructor(private http: HttpClient) {}

  async list(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/tools/registry")) as Record<string, unknown>;
  }

  async register(registration: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/tools/registry", registration)) as Record<string, unknown>;
  }

  async check(name: string, params: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(
      "/api/v1/tools/registry/check",
      { params },
      "application/json",
      {},
      { name },
    )) as Record<string, unknown>;
  }

  async upsertHttpTool(name: string, config: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.put(
      `/api/v1/tools/registry-http/${encodeSegment(name, "name")}`,
      config,
    )) as Record<string, unknown>;
  }

  async getHttpTool(name: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/tools/registry-http/${encodeSegment(name, "name")}`)) as Record<string, unknown>;
  }

  async invokeHttpTool(name: string, params: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `/api/v1/tools/registry-http/${encodeSegment(name, "name")}/invoke`,
      { params },
    )) as Record<string, unknown>;
  }

  async importOpenApi(
    spec: Record<string, unknown>,
    namePrefix = "custom_http",
    options: {
      baseUrlOverride?: string;
      authHeader?: string;
      authSecret?: string;
      hmacSigningSecret?: string;
    } = {},
  ): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      spec,
      name_prefix: namePrefix,
      auth_header: options.authHeader ?? "",
      auth_secret: options.authSecret ?? "",
      hmac_signing_secret: options.hmacSigningSecret ?? "",
    };
    if (options.baseUrlOverride !== undefined) payload.base_url_override = options.baseUrlOverride;
    return (await this.http.post("/api/v1/tools/registry-openapi/import", payload)) as Record<string, unknown>;
  }
}

class SpendResource {
  constructor(private http: HttpClient) {}

  async status(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/spend/status")) as Record<string, unknown>;
  }

  async coverage(options: { start?: string; end?: string } = {}): Promise<Record<string, unknown>> {
    const { start, end } = defaultDateWindow(options.start, options.end);
    return (await this.http.get("/api/v1/spend/coverage", { start, end })) as Record<string, unknown>;
  }

  async rollups(options: {
    start?: string;
    end?: string;
    groupBy?: string;
    provider?: string;
    usageType?: string;
    orgNodeId?: string;
  } = {}): Promise<Record<string, unknown>> {
    const { start, end } = defaultDateWindow(options.start, options.end);
    const params: Record<string, string> = {
      start,
      end,
      group_by: options.groupBy ?? "provider",
    };
    if (options.provider) params.provider = options.provider;
    if (options.usageType) params.usage_type = options.usageType;
    if (options.orgNodeId) params.org_node_id = options.orgNodeId;
    return (await this.http.get("/api/v1/spend/rollups", params)) as Record<string, unknown>;
  }

  async gate(period: string): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/spend/gate", { period })) as Record<string, unknown>;
  }
}

class AgentTeamsResource {
  constructor(private http: HttpClient) {}

  async list(domain?: string): Promise<Record<string, unknown>> {
    const params = domain ? { domain } : undefined;
    return (await this.http.get("/api/v1/agent-teams", params)) as Record<string, unknown>;
  }

  async get(teamId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/agent-teams/${encodeSegment(teamId, "teamId")}`)) as Record<string, unknown>;
  }

  async create(input: {
    name: string;
    domain?: string;
    routingRules?: Record<string, unknown>[];
    members?: Array<{ agent_id: string; role: string; weight?: number }>;
  }): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      name: input.name,
      routing_rules: input.routingRules ?? [],
      members: input.members ?? [],
    };
    if (input.domain !== undefined) payload.domain = input.domain;
    return (await this.http.post("/api/v1/agent-teams", payload)) as Record<string, unknown>;
  }
}

class TracesResource {
  constructor(private http: HttpClient) {}

  async store(input: {
    runId: string;
    payload: Record<string, unknown>;
    agentId?: string;
    failureCode?: string;
    retentionDays?: number;
  }): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = {
      run_id: input.runId,
      payload: input.payload,
      failure_code: input.failureCode ?? "",
      retention_days: input.retentionDays ?? 30,
    };
    if (input.agentId !== undefined) body.agent_id = input.agentId;
    return (await this.http.post("/api/v1/traces/vault", body)) as Record<string, unknown>;
  }

  async get(runId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(`/api/v1/traces/vault/${encodeSegment(runId, "runId")}`)) as Record<string, unknown>;
  }

  async delete(runId: string): Promise<Record<string, unknown>> {
    return (await this.http.delete(`/api/v1/traces/vault/${encodeSegment(runId, "runId")}`)) as Record<string, unknown>;
  }
}

export class AgenticOrg {
  public runs: RunsResource;
  public agents: AgentsResource;
  public connectors: ConnectorsResource;
  public sop: SOPResource;
  public a2a: A2AResource;
  public mcp: MCPResource;
  /** Machine-safe case operations. Human-only review, withdrawal and decisions are not exposed. */
  public cases: CasesResource;
  public workflows: WorkflowsResource;
  public knowledge: KnowledgeResource;
  public voice: VoiceResource;
  public rpa: RPAResource;
  public bridges: BridgesResource;
  public commerce: CommerceResource;
  public media: MediaResource;
  public chat: ChatResource;
  public memory: MemoryResource;
  public evals: EvalsResource;
  public guardrails: GuardrailsResource;
  public approvals: ApprovalsResource;
  public toolRegistry: ToolRegistryResource;
  public spend: SpendResource;
  public agentTeams: AgentTeamsResource;
  public traces: TracesResource;
  public companies: CompaniesResource;
  public idp: IDPResource;
  public audit: AuditResource;
  public operatorOverrides: OperatorOverridesResource;
  public webhooks: WebhooksResource;
  public promptTemplates: PromptTemplatesResource;

  constructor(config: AgenticOrgConfig = {}) {
    const apiKey = config.apiKey ?? readEnv("AGENTICORG_API_KEY") ?? "";
    const grantexToken = config.grantexToken ?? readEnv("AGENTICORG_GRANTEX_TOKEN") ?? "";
    const baseUrl = (
      config.baseUrl ??
      readEnv("AGENTICORG_BASE_URL") ??
      "https://app.agenticorg.ai"
    ).replace(/\/$/, "");
    const timeout = config.timeout ?? 60000;
    const maxRetries = config.maxRetries ?? 2;
    const retryBaseDelayMs = config.retryBaseDelayMs ?? 500;

    if (!apiKey && !grantexToken) {
      throw new Error(
        "Provide apiKey or grantexToken, or set AGENTICORG_API_KEY / AGENTICORG_GRANTEX_TOKEN env var."
      );
    }

    const token = grantexToken || apiKey;
    const headers: Record<string, string> = {
      Authorization: `Bearer ${token}`,
    };

    const http = new HttpClient(baseUrl, headers, timeout, maxRetries, retryBaseDelayMs);

    this.runs = new RunsResource(http);
    this.agents = new AgentsResource(http, this.runs);
    this.connectors = new ConnectorsResource(http);
    this.sop = new SOPResource(http);
    this.a2a = new A2AResource(http);
    this.mcp = new MCPResource(http, this.runs);
    this.cases = new CasesResource(http);
    this.workflows = new WorkflowsResource(http);
    this.knowledge = new KnowledgeResource(http);
    this.voice = new VoiceResource(http);
    this.rpa = new RPAResource(http, this.runs);
    this.bridges = new BridgesResource(http);
    this.commerce = new CommerceResource(http);
    this.media = new MediaResource(http);
    this.chat = new ChatResource(http, this.runs);
    this.memory = new MemoryResource(http);
    this.evals = new EvalsResource(http, this.runs);
    this.guardrails = new GuardrailsResource(http);
    this.approvals = new ApprovalsResource(http);
    this.toolRegistry = new ToolRegistryResource(http);
    this.spend = new SpendResource(http);
    this.agentTeams = new AgentTeamsResource(http);
    this.traces = new TracesResource(http);
    this.companies = new CompaniesResource(http);
    this.idp = new IDPResource(http, this.runs);
    this.audit = new AuditResource(http);
    this.operatorOverrides = new OperatorOverridesResource(http);
    this.webhooks = new WebhooksResource(http);
    this.promptTemplates = new PromptTemplatesResource(http);
  }
}
