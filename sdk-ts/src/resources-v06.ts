// SPDX-License-Identifier: Apache-2.0
/**
 * v0.6.0 resources and Wave 4 hybrid durable-run helpers for agenticorg-sdk.
 */

import { StreamEvent, TimeoutError } from "./errors.js";

export const TERMINAL_RUN_STATUSES = new Set(["completed", "failed", "cancelled", "timed_out"]);

export interface RequestOptions {
  signal?: AbortSignal;
  idempotencyKey?: string;
}

export interface HybridRunOptions extends RequestOptions {
  preferAsync?: boolean;
  wait?: boolean;
  waitTimeoutMs?: number;
  pollIntervalMs?: number;
}

export interface RawHttpResult {
  status: number;
  headers: Headers;
  data: unknown;
}

export interface HttpClientLike {
  get(
    path: string,
    params?: Record<string, string>,
    extraHeaders?: Record<string, string>,
    signal?: AbortSignal,
  ): Promise<unknown>;
  post(
    path: string,
    body?: unknown,
    contentType?: string,
    extraHeaders?: Record<string, string>,
    params?: Record<string, string>,
    signal?: AbortSignal,
  ): Promise<unknown>;
  postRaw(
    path: string,
    body?: unknown,
    contentType?: string,
    extraHeaders?: Record<string, string>,
    params?: Record<string, string>,
    signal?: AbortSignal,
  ): Promise<RawHttpResult>;
  put(
    path: string,
    body?: unknown,
    extraHeaders?: Record<string, string>,
    signal?: AbortSignal,
  ): Promise<unknown>;
  patch(
    path: string,
    body?: unknown,
    extraHeaders?: Record<string, string>,
    signal?: AbortSignal,
  ): Promise<unknown>;
  delete(
    path: string,
    params?: Record<string, string>,
    signal?: AbortSignal,
  ): Promise<unknown>;
  uploadRaw(
    path: string,
    form: FormData,
    params?: Record<string, string>,
    extraHeaders?: Record<string, string>,
    signal?: AbortSignal,
  ): Promise<RawHttpResult>;
  streamSse(
    path: string,
    body?: unknown,
    options?: {
      method?: "GET" | "POST";
      params?: Record<string, string>;
      headers?: Record<string, string>;
      signal?: AbortSignal;
      idleTimeoutMs?: number;
    },
  ): AsyncGenerator<StreamEvent>;
}

export function encodePathSegment(value: string, label: string): string {
  if (!value || value === "." || value === ".." || /[/\\?#\u0000-\u001f\u007f]/.test(value)) {
    throw new Error(`Invalid ${label}: must be a single non-empty path segment`);
  }
  return encodeURIComponent(value);
}

export function buildHybridHeaders(
  options: HybridRunOptions = {},
  extra: Record<string, string> = {},
): Record<string, string> {
  const headers: Record<string, string> = { ...extra };
  if (options.preferAsync) {
    headers.Prefer = "respond-async";
  }
  if (options.idempotencyKey) {
    headers["Idempotency-Key"] = options.idempotencyKey;
  }
  return headers;
}

export function shouldWaitFor202(options: HybridRunOptions = {}): boolean {
  if (options.wait !== undefined) {
    return options.wait;
  }
  return !options.preferAsync;
}

export function unwrapCompletedRun(runPayload: Record<string, unknown>): Record<string, unknown> {
  if (
    runPayload.status === "completed" &&
    runPayload.result &&
    typeof runPayload.result === "object" &&
    !Array.isArray(runPayload.result)
  ) {
    const unwrapped = { ...(runPayload.result as Record<string, unknown>) };
    if (!("run_id" in unwrapped) && runPayload.run_id) {
      unwrapped.run_id = runPayload.run_id;
    }
    return unwrapped;
  }
  return runPayload;
}

function sleepWithSignal(ms: number, signal?: AbortSignal): Promise<void> {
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

export class RunsResource {
  constructor(private http: HttpClientLike) {}

  async get(runId: string, options: RequestOptions = {}): Promise<Record<string, unknown>> {
    return (await this.http.get(
      `/api/v1/runs/${encodePathSegment(runId, "runId")}`,
      undefined,
      undefined,
      options.signal,
    )) as Record<string, unknown>;
  }

  async *stream(
    runId: string,
    options: { lastEventId?: string; after?: string; signal?: AbortSignal; idleTimeoutMs?: number } = {},
  ): AsyncGenerator<StreamEvent> {
    const params: Record<string, string> = {};
    if (options.after) params.after = options.after;
    const headers: Record<string, string> = {};
    if (options.lastEventId) headers["Last-Event-ID"] = options.lastEventId;

    yield* this.http.streamSse(`/api/v1/runs/${encodePathSegment(runId, "runId")}/stream`, undefined, {
      method: "GET",
      params: Object.keys(params).length > 0 ? params : undefined,
      headers: Object.keys(headers).length > 0 ? headers : undefined,
      signal: options.signal,
      idleTimeoutMs: options.idleTimeoutMs,
    });
  }

  async cancel(runId: string, options: RequestOptions = {}): Promise<Record<string, unknown>> {
    const headers: Record<string, string> = options.idempotencyKey
      ? { "Idempotency-Key": options.idempotencyKey }
      : {};
    return (await this.http.post(
      `/api/v1/runs/${encodePathSegment(runId, "runId")}/cancel`,
      undefined,
      "application/json",
      headers,
      undefined,
      options.signal,
    )) as Record<string, unknown>;
  }

  async wait(
    runId: string,
    options: { timeoutMs?: number; pollIntervalMs?: number; signal?: AbortSignal } = {},
  ): Promise<Record<string, unknown>> {
    const timeoutMs = Math.max(0, options.timeoutMs ?? 300_000);
    const pollIntervalMs = Math.max(50, options.pollIntervalMs ?? 1_000);
    const deadline = Date.now() + timeoutMs;

    while (true) {
      const state = await this.get(runId, { signal: options.signal });
      const status = String(state.status ?? "");
      if (TERMINAL_RUN_STATUSES.has(status)) {
        return state;
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) {
        throw new TimeoutError(
          `Timed out waiting for durable run '${runId}' after ${timeoutMs}ms (last status: '${status}')`,
        );
      }
      await sleepWithSignal(Math.min(pollIntervalMs, remaining), options.signal);
    }
  }
}

export class CompaniesResource {
  constructor(private http: HttpClientLike) {}

  async list(options: {
    page?: number;
    perPage?: number;
    industry?: string;
    isActive?: boolean;
    search?: string;
  } = {}): Promise<Record<string, unknown>> {
    const params: Record<string, string> = {
      page: String(options.page ?? 1),
      per_page: String(options.perPage ?? 20),
    };
    if (options.industry !== undefined) params.industry = options.industry;
    if (options.isActive !== undefined) params.is_active = String(options.isActive);
    if (options.search !== undefined) params.search = options.search;
    return (await this.http.get("/api/v1/companies", params)) as Record<string, unknown>;
  }

  async get(companyId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(
      `/api/v1/companies/${encodePathSegment(companyId, "companyId")}`,
    )) as Record<string, unknown>;
  }

  async create(input: { name: string; pan: string; [key: string]: unknown }): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/companies", input)) as Record<string, unknown>;
  }

  async update(companyId: string, patch: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.patch(
      `/api/v1/companies/${encodePathSegment(companyId, "companyId")}`,
      patch,
    )) as Record<string, unknown>;
  }

  async delete(companyId: string): Promise<Record<string, unknown>> {
    return (await this.http.delete(
      `/api/v1/companies/${encodePathSegment(companyId, "companyId")}`,
    )) as Record<string, unknown>;
  }
}

export class IDPResource {
  constructor(
    private http: HttpClientLike,
    private runs: RunsResource,
  ) {}

  async analyse(
    file: Blob,
    filename: string,
    options: HybridRunOptions & { ocr?: boolean; withWords?: boolean; store?: boolean } = {},
  ): Promise<Record<string, unknown>> {
    const form = new FormData();
    form.append("file", file, filename);
    const params: Record<string, string> = {
      ocr: String(options.ocr ?? true),
      with_words: String(options.withWords ?? false),
      store: String(options.store ?? false),
    };
    const headers = buildHybridHeaders(options);
    const { status, data } = await this.http.uploadRaw(
      "/api/v1/idp/analyse",
      form,
      params,
      headers,
      options.signal,
    );
    const payload = (data ?? {}) as Record<string, unknown>;
    if (status === 202 && shouldWaitFor202(options)) {
      const runId = String(payload.run_id ?? "");
      if (runId) {
        const finalRun = await this.runs.wait(runId, {
          timeoutMs: options.waitTimeoutMs,
          pollIntervalMs: options.pollIntervalMs,
          signal: options.signal,
        });
        return unwrapCompletedRun(finalRun);
      }
    }
    return payload;
  }

  async documentTypes(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/idp/document-types")) as Record<string, unknown>;
  }

  async documents(options: { status?: string; limit?: number } = {}): Promise<Record<string, unknown>> {
    const params: Record<string, string> = { limit: String(options.limit ?? 50) };
    if (options.status !== undefined) params.status = options.status;
    return (await this.http.get("/api/v1/idp/documents", params)) as Record<string, unknown>;
  }

  async getDocument(documentId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(
      `/api/v1/idp/documents/${encodePathSegment(documentId, "documentId")}`,
    )) as Record<string, unknown>;
  }

  async classifyText(text: string, extra: Record<string, unknown> = {}): Promise<Record<string, unknown>> {
    return (await this.http.post("/api/v1/idp/classify-text", { text, ...extra })) as Record<
      string,
      unknown
    >;
  }
}

export class AuditResource {
  constructor(private http: HttpClientLike) {}

  async list(options: {
    eventType?: string;
    agentId?: string;
    companyId?: string;
    dateFrom?: string;
    dateTo?: string;
    page?: number;
    perPage?: number;
  } = {}): Promise<Record<string, unknown>> {
    const params: Record<string, string> = {
      page: String(options.page ?? 1),
      per_page: String(options.perPage ?? 50),
    };
    if (options.eventType !== undefined) params.event_type = options.eventType;
    if (options.agentId !== undefined) params.agent_id = options.agentId;
    if (options.companyId !== undefined) params.company_id = options.companyId;
    if (options.dateFrom !== undefined) params.date_from = options.dateFrom;
    if (options.dateTo !== undefined) params.date_to = options.dateTo;
    return (await this.http.get("/api/v1/audit", params)) as Record<string, unknown>;
  }

  async chain(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/audit/chain")) as Record<string, unknown>;
  }

  async verifyChain(options: {
    fromSeq?: number;
    limit?: number;
    expectedSeq?: number;
    expectedHash?: string;
  } = {}): Promise<Record<string, unknown>> {
    const params: Record<string, string> = {};
    if (options.fromSeq !== undefined) params.from_seq = String(options.fromSeq);
    if (options.limit !== undefined) params.limit = String(options.limit);
    if (options.expectedSeq !== undefined) params.expected_seq = String(options.expectedSeq);
    if (options.expectedHash !== undefined) params.expected_hash = options.expectedHash;
    return (await this.http.get(
      "/api/v1/audit/chain/verify",
      Object.keys(params).length > 0 ? params : undefined,
    )) as Record<string, unknown>;
  }

  async enforce(options: {
    result?: string;
    agentId?: string;
    connector?: string;
    dateFrom?: string;
    dateTo?: string;
    page?: number;
    perPage?: number;
  } = {}): Promise<Record<string, unknown>> {
    const params: Record<string, string> = {
      page: String(options.page ?? 1),
      per_page: String(options.perPage ?? 50),
    };
    if (options.result !== undefined) params.result = options.result;
    if (options.agentId !== undefined) params.agent_id = options.agentId;
    if (options.connector !== undefined) params.connector = options.connector;
    if (options.dateFrom !== undefined) params.date_from = options.dateFrom;
    if (options.dateTo !== undefined) params.date_to = options.dateTo;
    return (await this.http.get("/api/v1/audit/enforce", params)) as Record<string, unknown>;
  }
}

export class OperatorOverridesResource {
  constructor(private http: HttpClientLike) {}

  async list(options: { includeReleased?: boolean } = {}): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/operator-overrides", {
      include_released: String(options.includeReleased ?? false),
    })) as Record<string, unknown>;
  }

  async status(): Promise<Record<string, unknown>> {
    return (await this.http.get("/api/v1/operator-overrides/status")) as Record<string, unknown>;
  }

  async create(input: {
    targetKind: string;
    reason: string;
    targetId?: string;
    mode?: string;
    limitPerMinute?: number;
    expiresAt?: string;
  }): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      target_kind: input.targetKind,
      reason: input.reason,
    };
    if (input.targetId !== undefined) payload.target_id = input.targetId;
    if (input.mode !== undefined) payload.mode = input.mode;
    if (input.limitPerMinute !== undefined) payload.limit_per_minute = input.limitPerMinute;
    if (input.expiresAt !== undefined) payload.expires_at = input.expiresAt;
    return (await this.http.post("/api/v1/operator-overrides", payload)) as Record<string, unknown>;
  }

  async release(overrideId: string): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `/api/v1/operator-overrides/${encodePathSegment(overrideId, "overrideId")}/release`,
    )) as Record<string, unknown>;
  }
}

export class WebhooksResource {
  constructor(private http: HttpClientLike) {}

  async list(): Promise<unknown> {
    return this.http.get("/api/v1/webhooks");
  }
}

export class PromptTemplatesResource {
  constructor(private http: HttpClientLike) {}

  async list(options: { agentType?: string; domain?: string } = {}): Promise<unknown> {
    const params: Record<string, string> = {};
    if (options.agentType !== undefined) params.agent_type = options.agentType;
    if (options.domain !== undefined) params.domain = options.domain;
    return this.http.get(
      "/api/v1/prompt-templates",
      Object.keys(params).length > 0 ? params : undefined,
    );
  }

  async get(templateId: string): Promise<Record<string, unknown>> {
    return (await this.http.get(
      `/api/v1/prompt-templates/${encodePathSegment(templateId, "templateId")}`,
    )) as Record<string, unknown>;
  }

  async create(input: {
    name: string;
    agentType: string;
    domain: string;
    templateText: string;
    variables?: string[];
    description?: string;
    companyId?: string;
  }): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      name: input.name,
      agent_type: input.agentType,
      domain: input.domain,
      template_text: input.templateText,
    };
    if (input.variables !== undefined) payload.variables = input.variables;
    if (input.description !== undefined) payload.description = input.description;
    if (input.companyId !== undefined) payload.company_id = input.companyId;
    return (await this.http.post("/api/v1/prompt-templates", payload)) as Record<string, unknown>;
  }

  async update(templateId: string, patch: Record<string, unknown>): Promise<Record<string, unknown>> {
    return (await this.http.put(
      `/api/v1/prompt-templates/${encodePathSegment(templateId, "templateId")}`,
      patch,
    )) as Record<string, unknown>;
  }

  async delete(templateId: string): Promise<Record<string, unknown>> {
    return (await this.http.delete(
      `/api/v1/prompt-templates/${encodePathSegment(templateId, "templateId")}`,
    )) as Record<string, unknown>;
  }

  async history(templateId: string): Promise<unknown> {
    return this.http.get(
      `/api/v1/prompt-templates/${encodePathSegment(templateId, "templateId")}/history`,
    );
  }

  async render(templateId: string, values: Record<string, unknown> = {}): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `/api/v1/prompt-templates/${encodePathSegment(templateId, "templateId")}/render`,
      { values },
    )) as Record<string, unknown>;
  }

  async rollback(templateId: string, historyId: string): Promise<Record<string, unknown>> {
    return (await this.http.post(
      `/api/v1/prompt-templates/${encodePathSegment(templateId, "templateId")}/rollback`,
      undefined,
      "application/json",
      {},
      { history_id: historyId },
    )) as Record<string, unknown>;
  }
}
