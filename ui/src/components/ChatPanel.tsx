// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { useState, useRef, useEffect, useCallback } from "react";
import api, { extractApiError } from "../lib/api";
import { extractReadableAgentOutput } from "@/lib/agent-output";
import { AgenticOrgWS, type FeedMessage } from "@/lib/websocket";
import { useAuth } from "../contexts/AuthContext";
import { useSelectedCompanyId } from "@/lib/companyScope";
import {
  uploadMediaAsset,
  type ChatArtifactItem,
  type ChatAttachmentItem,
  type ChatCitationItem,
  type ChatToolCallItem,
} from "@/lib/chatStream";
import {
  ArtifactCardList,
  AttachmentChipList,
  CitationPills,
  CitationPreviewDrawer,
  HitlInlineCard,
  SafeMarkdown,
  ToolCallsAccordion,
} from "@/components/chat/ChatRichContent";
import { ReadAloudButton, VoiceComposerControls } from "@/components/chat/VoiceControls";

export interface Message {
  id: string;
  role: "user" | "agent";
  text: string;
  agent?: string;
  confidence?: number;
  domain?: string;
  hitlTrigger?: string;
  hitlItemId?: string | null;
  attachments?: ChatAttachmentItem[];
  toolCalls?: ChatToolCallItem[];
  citations?: ChatCitationItem[];
  artifacts?: ChatArtifactItem[];
  timestamp: Date;
}

interface ChatQueryResponse {
  answer: string;
  agent: string;
  confidence: number;
  domain: string;
  hitl_trigger?: string | null;
  hitl_item_id?: string | null;
  tool_calls?: ChatToolCallItem[] | null;
  citations?: ChatCitationItem[] | null;
  artifacts?: ChatArtifactItem[] | null;
  conversation?: { session_key?: string | null; kind?: string } | null;
}

/** A supervisor's reply or notice as the caller's own session returns it (GET /conversation/session). */
export interface SupervisorTurn {
  role?: string | null;
  text?: string | null;
  at?: string | null;
}

/**
 * Merge the supervisor's replies and notices from the persisted session into the chat, once each.
 * The live feed only says that a message arrived, so this is how replies reach the chat, including
 * the ones sent while the panel was closed or offline.
 */
export function mergeSupervisorTurns(prev: Message[], turns: SupervisorTurn[]): Message[] {
  const known = new Set(prev.map((m) => m.id));
  const fresh: Message[] = [];
  for (const turn of turns) {
    if (turn.role !== "supervisor" && turn.role !== "system") continue;
    const text = String(turn.text ?? "");
    const id = `conversation:${turn.role}:${turn.at ?? ""}:${text}`;
    if (!text || known.has(id)) continue;
    known.add(id);
    const at = turn.at ? new Date(turn.at) : new Date();
    fresh.push({
      id,
      role: "agent",
      text,
      agent: turn.role === "supervisor" ? "Supervisor" : "System",
      timestamp: Number.isNaN(at.getTime()) ? new Date() : at,
    });
  }
  if (fresh.length === 0) return prev;
  return [...prev, ...fresh].sort((a, b) => a.timestamp.getTime() - b.timestamp.getTime());
}

export default function ChatPanel({
  open,
  onClose,
  agentId,
  agentName,
}: {
  open: boolean;
  onClose: () => void;
  agentId?: string;
  agentName?: string;
}) {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [attachments, setAttachments] = useState<ChatAttachmentItem[]>([]);
  const [uploading, setUploading] = useState(false);
  const [sending, setSending] = useState(false);
  const [sessionKey, setSessionKey] = useState<string | null>(null);
  const [activeCitation, setActiveCitation] = useState<ChatCitationItem | null>(null);
  const auth = useAuth();
  const tenantId = auth.user?.tenant_id ?? "";
  const listRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const companyId = useSelectedCompanyId();

  // Auto-scroll to bottom on new messages
  useEffect(() => {
    if (listRef.current) {
      listRef.current.scrollTop = listRef.current.scrollHeight;
    }
  }, [messages]);

  // A supervisor's replies are read from the caller's own session; the feed never carries their text.
  const replaySupervisor = useCallback(async () => {
    const qs = new URLSearchParams();
    if (agentId) qs.set("agent_id", agentId);
    if (companyId) qs.set("company_id", companyId);
    try {
      const { data } = await api.get(`/conversation/session?${qs.toString()}`);
      if (typeof data?.session_key === "string") setSessionKey((current) => current ?? data.session_key);
      const turns: SupervisorTurn[] = Array.isArray(data?.messages) ? data.messages : [];
      setMessages((prev) => mergeSupervisorTurns(prev, turns));
    } catch {
      // conversational services off or unavailable: nothing to replay
    }
  }, [agentId, companyId]);

  // A supervisor who has taken the conversation over: the live feed says a message arrived, then it is read.
  useEffect(() => {
    if (!open || !sessionKey || !tenantId) return;
    const ws = new AgenticOrgWS();
    const unsubscribe = ws.subscribe((event: FeedMessage) => {
      if (event.session_key !== sessionKey) return;
      if (
        event.type !== "conversation.message" &&
        event.type !== "conversation.takeover" &&
        event.type !== "conversation.release"
      )
        return;
      if (event.role === "user") return;
      void replaySupervisor();
    });
    ws.connect(tenantId);
    return () => {
      unsubscribe();
      ws.disconnect();
    };
  }, [open, sessionKey, tenantId, replaySupervisor]);

  // Load chat history on open
  useEffect(() => {
    if (!open) return;
    const qs = new URLSearchParams();
    if (agentId) qs.set("agent_id", agentId);
    if (companyId) qs.set("company_id", companyId);
    const params = qs.toString() ? `?${qs.toString()}` : "";
    api
      .get(`/chat/history${params}`)
      .then(({ data }) => {
        const items: any[] = Array.isArray(data) ? data : data?.messages || [];
        const loaded: Message[] = items.map((m: any) => ({
          id: m.id || crypto.randomUUID(),
          role: m.role === "user" ? "user" : "agent",
          text: m.text || m.content || "",
          agent: m.agent,
          confidence: m.confidence,
          domain: m.domain,
          hitlTrigger: m.hitl_trigger || undefined,
          attachments: Array.isArray(m.attachments) ? m.attachments : undefined,
          toolCalls: Array.isArray(m.tool_calls) ? m.tool_calls : undefined,
          citations: Array.isArray(m.citations) ? m.citations : undefined,
          artifacts: Array.isArray(m.artifacts) ? m.artifacts : undefined,
          timestamp: new Date(m.timestamp || m.created_at || Date.now()),
        }));
        if (loaded.length > 0) setMessages(loaded);
      })
      .catch(() => {
        // history endpoint unavailable — start fresh
      })
      .finally(() => {
        void replaySupervisor();
      });
  }, [open, agentId, companyId, replaySupervisor]);

  // Focus input when panel opens
  useEffect(() => {
    if (open) {
      setTimeout(() => inputRef.current?.focus(), 200);
    }
  }, [open]);

  const handleUploadFiles = async (files: FileList | File[]) => {
    const list = Array.from(files);
    if (list.length === 0) return;
    setUploading(true);
    try {
      const uploaded: ChatAttachmentItem[] = [];
      for (const file of list) {
        const item = await uploadMediaAsset(file, {
          source: "chat_upload",
          companyId: companyId || undefined,
        });
        uploaded.push(item);
      }
      setAttachments((prev) => [...prev, ...uploaded]);
    } catch (err) {
      const errMsg: Message = {
        id: crypto.randomUUID(),
        role: "agent",
        text: extractApiError(err, "Attachment upload failed."),
        agent: "System",
        timestamp: new Date(),
      };
      setMessages((prev) => [...prev, errMsg]);
    } finally {
      setUploading(false);
    }
  };

  const sendMessage = async () => {
    const text = input.trim();
    if ((!text && attachments.length === 0) || sending || uploading) return;

    const turnAttachments = [...attachments];
    const userMsg: Message = {
      id: crypto.randomUUID(),
      role: "user",
      text,
      attachments: turnAttachments.length > 0 ? turnAttachments : undefined,
      timestamp: new Date(),
    };

    setMessages((prev) => [...prev, userMsg]);
    setInput("");
    setAttachments([]);
    setSending(true);

    try {
      const payload: Record<string, unknown> = {
        query: text || "Analyze the attached files.",
        company_id: companyId,
        agent_id: agentId,
      };
      if (turnAttachments.length > 0) {
        payload.attachments = turnAttachments.map((a) => a.asset_id);
      }
      const res = await api.post<ChatQueryResponse>("/chat/query", payload);
      const agentMsg: Message = {
        id: crypto.randomUUID(),
        role: "agent",
        text: extractReadableAgentOutput(res.data.answer, ""),
        agent: res.data.agent,
        confidence: res.data.confidence,
        domain: res.data.domain,
        hitlTrigger: res.data.hitl_trigger || undefined,
        hitlItemId: res.data.hitl_item_id || null,
        toolCalls: res.data.tool_calls || undefined,
        citations: res.data.citations || undefined,
        artifacts: res.data.artifacts || undefined,
        timestamp: new Date(),
      };
      setMessages((prev) => [...prev, agentMsg]);
      if (res.data.conversation?.session_key) setSessionKey(res.data.conversation.session_key);
    } catch (err) {
      const errMsg: Message = {
        id: crypto.randomUUID(),
        role: "agent",
        text: extractApiError(err, "Sorry, something went wrong. Please try again."),
        agent: "System",
        timestamp: new Date(),
      };
      setMessages((prev) => [...prev, errMsg]);
    } finally {
      setSending(false);
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void sendMessage();
    }
  };

  const handlePaste = (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const items = e.clipboardData?.items;
    if (!items) return;
    const files: File[] = [];
    for (let i = 0; i < items.length; i += 1) {
      if (items[i].kind === "file") {
        const f = items[i].getAsFile();
        if (f) files.push(f);
      }
    }
    if (files.length > 0) {
      e.preventDefault();
      void handleUploadFiles(files);
    }
  };

  return (
    <>
      {open && <div className="fixed inset-0 bg-black/40 z-40" onClick={onClose} />}

      <div
        role="dialog"
        aria-label={agentName ? `Chat with ${agentName}` : agentId ? "Agent Chat" : "Ask Anything"}
        aria-modal={open ? "true" : undefined}
        aria-hidden={!open}
        inert={open ? undefined : true}
        onDragOver={(e) => e.preventDefault()}
        onDrop={(e) => {
          e.preventDefault();
          if (e.dataTransfer?.files?.length) {
            void handleUploadFiles(e.dataTransfer.files);
          }
        }}
        className={`fixed top-0 right-0 h-full w-full sm:w-[440px] bg-slate-950 border-l border-slate-800 z-50 flex flex-col transform transition-transform duration-300 ease-out ${
          open ? "translate-x-0" : "pointer-events-none translate-x-full"
        }`}
      >
        {/* Header */}
        <div className="flex items-center justify-between gap-2 px-4 py-3 border-b border-slate-800 bg-slate-900/80">
          <h2 className="truncate text-sm font-semibold text-slate-100">
            {agentName ? `Chat with ${agentName}` : agentId ? "Agent Chat" : "Ask Anything"}
          </h2>
          <div className="flex items-center gap-1.5">
            <a
              href="/dashboard/chat"
              onClick={onClose}
              className="rounded-md border border-slate-700 bg-slate-900 px-2.5 py-1 text-xs font-medium text-teal-300 hover:bg-slate-800 transition-colors"
            >
              Workspace
            </a>
            <button
              type="button"
              onClick={onClose}
              className="min-h-[34px] min-w-[34px] inline-flex items-center justify-center rounded-md hover:bg-slate-800 text-slate-400 hover:text-slate-100 transition-colors"
              aria-label="Close chat"
            >
              ×
            </button>
          </div>
        </div>

        {/* Messages */}
        <div ref={listRef} className="flex-1 overflow-y-auto p-4 space-y-3">
          {messages.length === 0 && (
            <div className="text-center text-slate-400 text-sm mt-8 space-y-1">
              <p className="font-medium text-slate-300">Ask any question or attach files.</p>
              <p className="text-xs">
                Drop PDFs, spreadsheets, or images — the matching domain agent will be routed automatically.
              </p>
            </div>
          )}

          {messages.map((msg) =>
            msg.role === "user" ? (
              <div key={msg.id} className="flex justify-end">
                <div className="max-w-[84%] space-y-2 rounded-xl bg-sky-700 px-3.5 py-2 text-sm text-white whitespace-pre-wrap break-words">
                  {msg.attachments && msg.attachments.length > 0 && (
                    <AttachmentChipList attachments={msg.attachments} compact />
                  )}
                  {msg.text}
                </div>
              </div>
            ) : (
              <div key={msg.id} className="flex justify-start">
                <div className="w-full max-w-[88%] rounded-xl bg-slate-900 border border-slate-800 px-3.5 py-2.5">
                  {(msg.agent || msg.text) && (
                    <div className="flex flex-wrap items-center justify-between gap-2 mb-1.5">
                      <div className="flex flex-wrap items-center gap-2">
                        {msg.agent && (
                          <span className="inline-flex items-center rounded-full bg-teal-500/15 px-2 py-0.5 text-[10px] font-medium text-teal-300">
                            {msg.agent}
                          </span>
                        )}
                        {msg.confidence != null && (
                          <span className="font-mono text-[10px] text-slate-400">
                            {Math.round(msg.confidence * 100)}%
                          </span>
                        )}
                        {msg.hitlTrigger && (
                          <span className="inline-flex items-center rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-300">
                            HITL
                          </span>
                        )}
                      </div>
                      {msg.text && <ReadAloudButton text={msg.text} />}
                    </div>
                  )}

                  <SafeMarkdown text={msg.text} />

                  {msg.toolCalls && msg.toolCalls.length > 0 && (
                    <ToolCallsAccordion toolCalls={msg.toolCalls} />
                  )}
                  {msg.artifacts && msg.artifacts.length > 0 && (
                    <ArtifactCardList artifacts={msg.artifacts} />
                  )}
                  {msg.citations && msg.citations.length > 0 && (
                    <CitationPills citations={msg.citations} onSelect={setActiveCitation} />
                  )}
                  {msg.hitlTrigger && (
                    <HitlInlineCard trigger={msg.hitlTrigger} hitlItemId={msg.hitlItemId} />
                  )}
                </div>
              </div>
            ),
          )}

          {sending && (
            <div className="flex justify-start">
              <div className="rounded-xl bg-slate-900 border border-slate-800 px-3.5 py-2.5">
                <div className="flex items-center gap-2 text-xs text-slate-400">
                  <div className="h-2 w-2 rounded-full bg-teal-400 animate-pulse" />
                  <span>Agent is reasoning…</span>
                </div>
              </div>
            </div>
          )}
        </div>

        {/* Composer */}
        <div className="shrink-0 border-t border-slate-800 bg-slate-900/90 p-3 space-y-2">
          {attachments.length > 0 && (
            <AttachmentChipList
              attachments={attachments}
              onRemove={(id) => setAttachments((prev) => prev.filter((a) => a.asset_id !== id))}
              compact
            />
          )}
          <div className="flex min-w-0 items-end gap-2">
            <input
              ref={fileInputRef}
              type="file"
              multiple
              onChange={(e) => {
                if (e.target.files) void handleUploadFiles(e.target.files);
                e.target.value = "";
              }}
              className="hidden"
            />
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              disabled={sending || uploading}
              aria-label="Attach files"
              className="h-10 w-10 shrink-0 inline-flex items-center justify-center rounded-lg border border-slate-700 bg-slate-950 text-sm font-semibold text-slate-200 hover:border-teal-500/60 hover:bg-slate-800 disabled:opacity-50"
            >
              +
            </button>
            <VoiceComposerControls
              compact
              disabled={sending || uploading}
              companyId={companyId || undefined}
              onDictationTranscript={(transcript) => {
                setInput((prev) => (prev.trim() ? `${prev.trim()} ${transcript}` : transcript));
              }}
              onVoiceNoteCreated={(attachment, transcript) => {
                setAttachments((prev) => [...prev, attachment]);
                if (transcript) {
                  setInput((prev) => (prev.trim() ? `${prev.trim()} ${transcript}` : transcript));
                }
              }}
            />
            <textarea
              ref={inputRef}
              rows={1}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              onPaste={handlePaste}
              placeholder={uploading ? "Uploading attachment…" : "Type or dictate a message…"}
              disabled={sending}
              className="min-h-[40px] max-h-28 min-w-0 flex-1 resize-none rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100 placeholder:text-slate-400 focus:outline-none focus:border-teal-500 disabled:opacity-50"
            />
            <button
              type="button"
              onClick={() => void sendMessage()}
              disabled={sending || uploading || (!input.trim() && attachments.length === 0)}
              className="h-10 min-w-[60px] shrink-0 rounded-lg bg-teal-600 px-3 text-sm font-medium text-white transition-colors hover:bg-teal-500 disabled:cursor-not-allowed disabled:opacity-50"
            >
              Send
            </button>
          </div>
        </div>
      </div>

      <CitationPreviewDrawer citation={activeCitation} onClose={() => setActiveCitation(null)} />
    </>
  );
}
