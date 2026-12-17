// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import api from "./api";

export interface ChatAttachmentItem {
  asset_id: string;
  filename: string;
  mime_type: string;
  modality: string;
  size_bytes: number;
  content_url: string;
  metadata?: Record<string, unknown>;
}

export interface ChatToolCallItem {
  tool_name?: string;
  tool?: string;
  connector?: string;
  status?: string;
  latency_ms?: number;
}

export interface ChatCitationItem {
  id: string;
  title: string;
  excerpt: string;
  page?: number;
  score?: number;
  url?: string;
}

export interface ChatArtifactItem {
  id: string;
  asset_id?: string;
  artifact_type: "chart" | "table" | "file" | "code" | string;
  title?: string;
  filename?: string;
  mime_type?: string;
  size_bytes?: number;
  content_url?: string;
  spec?: Record<string, unknown>;
}

export interface ChatThreadSummaryItem {
  id: string;
  tenant_id: string;
  company_id: string | null;
  owner_user_id: string | null;
  agent_id: string | null;
  agent_name: string | null;
  domain: string | null;
  title: string;
  pinned: boolean;
  archived_at: string | null;
  last_message_at: string;
  created_at: string;
}

export interface ChatThreadMessageItem {
  id: string;
  thread_id?: string;
  parent_message_id?: string | null;
  role: "user" | "agent" | "supervisor" | "system";
  text: string;
  agent?: string | null;
  agent_name?: string | null;
  agent_id?: string | null;
  domain?: string | null;
  confidence?: number | null;
  hitl_trigger?: string | null;
  hitl_item_id?: string | null;
  attachments?: ChatAttachmentItem[];
  tool_calls?: ChatToolCallItem[];
  citations?: ChatCitationItem[];
  artifacts?: ChatArtifactItem[];
  timestamp?: string;
  created_at?: string;
}

export interface ChatStreamEvent {
  seq: number;
  event: string;
  run_id?: string;
  agent_id?: string;
  timestamp?: string;
  data: Record<string, unknown>;
}

function getApiBase(): string {
  return import.meta.env.VITE_API_URL ? `${import.meta.env.VITE_API_URL}/api/v1` : "/api/v1";
}

function readCsrfCookie(): string {
  if (typeof document === "undefined") return "";
  const match = document.cookie.match(/(?:^|; )agenticorg_csrf=([^;]*)/);
  return match ? decodeURIComponent(match[1]) : "";
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export async function uploadMediaAsset(
  file: File,
  opts?: { source?: string; companyId?: string; threadId?: string },
): Promise<ChatAttachmentItem> {
  const form = new FormData();
  form.append("file", file);
  form.append("source", opts?.source ?? "chat_upload");
  if (opts?.companyId) form.append("company_id", opts.companyId);
  if (opts?.threadId) form.append("thread_id", opts.threadId);

  const { data } = await api.post("/media/uploads", form);
  return {
    asset_id: String(data.id),
    filename: String(data.filename || file.name),
    mime_type: String(data.mime_type || file.type || "application/octet-stream"),
    modality: String(data.modality || "document"),
    size_bytes: Number(data.size_bytes ?? file.size ?? 0),
    content_url: String(data.content_url || `/api/v1/media/${data.id}/content`),
    metadata: typeof data.metadata === "object" && data.metadata ? data.metadata : undefined,
  };
}

export function parseSseFrames(rawBuffer: string): { frames: ChatStreamEvent[]; remainder: string } {
  const normalized = rawBuffer.replace(/\r\n/g, "\n");
  const blocks = normalized.split("\n\n");
  const remainder = blocks.pop() ?? "";
  const frames: ChatStreamEvent[] = [];

  for (const block of blocks) {
    const trimmed = block.trim();
    if (!trimmed) continue;
    let eventName = "message";
    let seqId = 0;
    const dataLines: string[] = [];

    for (const line of trimmed.split("\n")) {
      if (line.startsWith(":")) continue;
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith("id:")) {
        const parsedId = Number(line.slice(3).trim());
        if (Number.isFinite(parsedId)) seqId = parsedId;
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trim());
      }
    }

    if (dataLines.length === 0) continue;
    const joined = dataLines.join("\n");
    try {
      const parsed = JSON.parse(joined) as Record<string, unknown>;
      const innerData =
        parsed && typeof parsed.data === "object" && parsed.data !== null
          ? (parsed.data as Record<string, unknown>)
          : parsed;
      frames.push({
        seq: typeof parsed.seq === "number" ? parsed.seq : seqId,
        event: typeof parsed.event === "string" ? parsed.event : eventName,
        run_id: typeof parsed.run_id === "string" ? parsed.run_id : undefined,
        agent_id: typeof parsed.agent_id === "string" ? parsed.agent_id : undefined,
        timestamp: typeof parsed.timestamp === "string" ? parsed.timestamp : undefined,
        data: innerData,
      });
    } catch {
      frames.push({
        seq: seqId,
        event: eventName,
        data: { raw: joined },
      });
    }
  }

  return { frames, remainder };
}

export async function streamSsePost(
  path: string,
  payload: Record<string, unknown>,
  onEvent: (ev: ChatStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "text/event-stream",
  };
  const csrf = readCsrfCookie();
  if (csrf) {
    headers["X-CSRF-Token"] = csrf;
  }

  const response = await fetch(`${getApiBase()}${path}`, {
    method: "POST",
    credentials: "include",
    headers,
    body: JSON.stringify(payload),
    signal,
  });

  if (!response.ok) {
    let message = `Request failed (${response.status})`;
    try {
      const errBody = await response.json();
      if (typeof errBody?.detail === "string") {
        message = errBody.detail;
      } else if (typeof errBody?.detail?.message === "string") {
        message = errBody.detail.message;
      }
    } catch {
      // ignore non-JSON error body
    }
    throw new Error(message);
  }

  if (!response.body) {
    const fullText = await response.text();
    const { frames } = parseSseFrames(`${fullText}\n\n`);
    for (const frame of frames) onEvent(frame);
    return;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const { frames, remainder } = parseSseFrames(buffer);
    buffer = remainder;
    for (const frame of frames) {
      onEvent(frame);
    }
  }

  buffer += decoder.decode();
  if (buffer.trim()) {
    const { frames } = parseSseFrames(`${buffer}\n\n`);
    for (const frame of frames) {
      onEvent(frame);
    }
  }
}
