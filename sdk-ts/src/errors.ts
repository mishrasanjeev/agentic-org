// SPDX-License-Identifier: Apache-2.0
/**
 * Typed error hierarchy, Retry-After parsing, and W3C SSE frame parser
 * for the AgenticOrg TypeScript SDK.
 */

export interface AgenticOrgErrorOptions {
  status?: number;
  code?: string;
  body?: unknown;
  retryAfter?: number;
  requestId?: string;
  cause?: unknown;
}

export class AgenticOrgError extends Error {
  public readonly status?: number;
  public readonly code?: string;
  public readonly body?: unknown;
  public readonly retryAfter?: number;
  public readonly requestId?: string;

  constructor(message: string, options: AgenticOrgErrorOptions = {}) {
    super(message);
    this.name = new.target.name;
    this.status = options.status;
    this.code = options.code;
    this.body = options.body;
    this.retryAfter = options.retryAfter;
    this.requestId = options.requestId;
    if (options.cause !== undefined) {
      (this as { cause?: unknown }).cause = options.cause;
    }
    Object.setPrototypeOf(this, new.target.prototype);
  }
}

export class AuthenticationError extends AgenticOrgError {}
export class PermissionDeniedError extends AgenticOrgError {}
export class NotFoundError extends AgenticOrgError {}
export class ValidationError extends AgenticOrgError {}
export class RateLimitError extends AgenticOrgError {}
export class ServerError extends AgenticOrgError {}
export class TimeoutError extends AgenticOrgError {}

export interface StreamEvent {
  event: string;
  id?: string;
  data: Record<string, unknown>;
}

export function parseRetryAfterMs(headerValue: string | null): number | undefined {
  if (!headerValue) return undefined;
  const trimmed = headerValue.trim();
  if (!trimmed) return undefined;
  const seconds = Number(trimmed);
  if (Number.isFinite(seconds)) {
    return Math.max(0, Math.round(seconds * 1000));
  }
  const parsedDate = Date.parse(trimmed);
  if (!Number.isNaN(parsedDate)) {
    return Math.max(0, parsedDate - Date.now());
  }
  return undefined;
}

export async function buildApiError(resp: Response): Promise<AgenticOrgError> {
  const rawText = await resp.text().catch(() => "");
  let body: unknown = rawText || undefined;
  let code: string | undefined;
  let detailText = rawText.trim();

  if (rawText.trim()) {
    try {
      const parsed = JSON.parse(rawText) as unknown;
      body = parsed;
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        const obj = parsed as Record<string, unknown>;
        const err = obj.error;
        if (err && typeof err === "object" && !Array.isArray(err)) {
          const eObj = err as Record<string, unknown>;
          const rawCode = eObj.code ?? eObj.reason_code ?? eObj.reason;
          if (rawCode !== undefined) code = String(rawCode);
          const msg = eObj.message ?? eObj.detail ?? eObj.reason;
          if (msg !== undefined) detailText = String(msg);
        } else if (typeof err === "string") {
          code = err;
          detailText = typeof obj.message === "string" ? obj.message : err;
        } else if (obj.detail !== undefined) {
          if (obj.detail && typeof obj.detail === "object" && !Array.isArray(obj.detail)) {
            const dObj = obj.detail as Record<string, unknown>;
            const rawCode = dObj.reason_code ?? dObj.code ?? dObj.error;
            if (rawCode !== undefined) code = String(rawCode);
            const msg = dObj.message ?? dObj.detail;
            detailText = msg !== undefined ? String(msg) : rawText.trim();
          } else {
            detailText = String(obj.detail);
          }
        }
      }
    } catch {
      body = rawText;
    }
  }

  const retryAfterMs = parseRetryAfterMs(resp.headers.get("retry-after"));
  const retryAfter = retryAfterMs !== undefined ? retryAfterMs / 1000 : undefined;
  const requestId =
    resp.headers.get("x-request-id") ?? resp.headers.get("x-correlation-id") ?? undefined;
  const summary = detailText ? `HTTP ${resp.status}: ${detailText}` : `HTTP ${resp.status}`;
  const opts: AgenticOrgErrorOptions = {
    status: resp.status,
    code,
    body,
    retryAfter,
    requestId,
  };

  if (resp.status === 401) return new AuthenticationError(summary, opts);
  if (resp.status === 403) return new PermissionDeniedError(summary, opts);
  if (resp.status === 404) return new NotFoundError(summary, opts);
  if (resp.status === 400 || resp.status === 422) return new ValidationError(summary, opts);
  if (resp.status === 429) return new RateLimitError(summary, opts);
  if (resp.status >= 500) return new ServerError(summary, opts);
  return new AgenticOrgError(summary, opts);
}

/**
 * W3C Server-Sent Events parser buffering multi-line `data:` fields until a blank
 * line (or EOF flush), ignoring `: keepalive` comments, and preserving `event:` & `id:`.
 */
export class SSEParser {
  private eventName = "message";
  private dataLines: string[] = [];
  private lastEventId: string | undefined;
  private hasIdInFrame = false;

  feedLine(rawLine: string): StreamEvent | null {
    const line = rawLine.replace(/\r$/, "");
    if (line === "") {
      return this.dispatch();
    }
    if (line.startsWith(":")) {
      return null;
    }
    const colonIdx = line.indexOf(":");
    let field: string;
    let value: string;
    if (colonIdx === -1) {
      field = line;
      value = "";
    } else {
      field = line.slice(0, colonIdx);
      value = line.slice(colonIdx + 1);
      if (value.startsWith(" ")) value = value.slice(1);
    }

    if (field === "event") {
      this.eventName = value || "message";
    } else if (field === "data") {
      this.dataLines.push(value);
    } else if (field === "id") {
      if (!value.includes("\u0000")) {
        this.lastEventId = value || undefined;
        this.hasIdInFrame = true;
      }
    }
    return null;
  }

  flush(): StreamEvent | null {
    return this.dispatch();
  }

  private dispatch(): StreamEvent | null {
    if (this.dataLines.length === 0) {
      this.eventName = "message";
      this.hasIdInFrame = false;
      return null;
    }
    const raw = this.dataLines.join("\n");
    const event = this.eventName || "message";
    const id = this.hasIdInFrame || this.lastEventId !== undefined ? this.lastEventId : undefined;
    this.dataLines = [];
    this.eventName = "message";
    this.hasIdInFrame = false;

    const trimmed = raw.trim();
    if (!trimmed || trimmed === "[DONE]") {
      return null;
    }
    let parsed: Record<string, unknown>;
    try {
      const decoded = JSON.parse(trimmed) as unknown;
      parsed =
        decoded && typeof decoded === "object" && !Array.isArray(decoded)
          ? (decoded as Record<string, unknown>)
          : { data: decoded };
    } catch {
      parsed = { raw: trimmed };
    }
    return id !== undefined ? { event, id, data: parsed } : { event, data: parsed };
  }
}
