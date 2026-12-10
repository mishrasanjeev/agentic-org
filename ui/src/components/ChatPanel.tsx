import { useState, useRef, useEffect, useCallback } from "react";
import api, { extractApiError } from "../lib/api";
import { extractReadableAgentOutput } from "@/lib/agent-output";
import { AgenticOrgWS, type FeedMessage } from "@/lib/websocket";
import { useAuth } from "../contexts/AuthContext";
import { useSelectedCompanyId } from "@/lib/companyScope";

export interface Message {
  id: string;
  role: "user" | "agent";
  text: string;
  agent?: string;
  confidence?: number;
  domain?: string;
  hitlTrigger?: string;
  timestamp: Date;
}

interface ChatQueryResponse {
  answer: string;
  agent: string;
  confidence: number;
  domain: string;
  hitl_trigger?: string | null;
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
  const [sending, setSending] = useState(false);
  const [sessionKey, setSessionKey] = useState<string | null>(null);
  const auth = useAuth();
  const tenantId = auth.user?.tenant_id ?? "";
  const listRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);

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
      if (event.type !== "conversation.message" && event.type !== "conversation.takeover" && event.type !== "conversation.release") return;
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
    // Root-cause fix for Codex 2026-04-22 history isolation gap: the
    // write side (POST /chat/query) persists under
    // ``tenant:company:agent``, so reads must use the same triple or
    // the sidebar shows empty / wrong history. Previously this effect
    // only sent ``agent_id``, so the ``company_id`` part of the key
    // silently defaulted to empty string on the backend.
    const qs = new URLSearchParams();
    if (agentId) qs.set("agent_id", agentId);
    if (companyId) qs.set("company_id", companyId);
    const params = qs.toString() ? `?${qs.toString()}` : "";
    api.get(`/chat/history${params}`).then(({ data }) => {
      const items: any[] = Array.isArray(data) ? data : data?.messages || [];
      const loaded: Message[] = items.map((m: any) => ({
        id: m.id || crypto.randomUUID(),
        role: m.role === "user" ? "user" : "agent",
        text: m.text || m.content || "",
        agent: m.agent,
        confidence: m.confidence,
        domain: m.domain,
        hitlTrigger: m.hitl_trigger || undefined,
        timestamp: new Date(m.timestamp || m.created_at || Date.now()),
      }));
      if (loaded.length > 0) setMessages(loaded);
    }).catch(() => {
      // history endpoint unavailable — start fresh
    }).finally(() => {
      // Supervisor replies sent while the chat was closed are not in the chat history: replay them.
      void replaySupervisor();
    });
  }, [open, agentId, companyId, replaySupervisor]);

  // Focus input when panel opens
  useEffect(() => {
    if (open) {
      setTimeout(() => inputRef.current?.focus(), 200);
    }
  }, [open]);

  const sendMessage = async () => {
    const text = input.trim();
    if (!text || sending) return;

    const userMsg: Message = {
      id: crypto.randomUUID(),
      role: "user",
      text,
      timestamp: new Date(),
    };

    setMessages((prev) => [...prev, userMsg]);
    setInput("");
    setSending(true);

    try {
      const res = await api.post<ChatQueryResponse>("/chat/query", {
        query: text,
        company_id: companyId,
        agent_id: agentId,
      });
      const agentMsg: Message = {
        id: crypto.randomUUID(),
        role: "agent",
        text: extractReadableAgentOutput(res.data.answer, ""),
        agent: res.data.agent,
        confidence: res.data.confidence,
        domain: res.data.domain,
        hitlTrigger: res.data.hitl_trigger || undefined,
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
      sendMessage();
    }
  };

  return (
    <>
      {/* Backdrop */}
      {open && (
        <div
          className="fixed inset-0 bg-black/30 z-40"
          onClick={onClose}
        />
      )}

      {/* Panel */}
      <div
        role="dialog"
        aria-label={agentName ? `Chat with ${agentName}` : agentId ? "Agent Chat" : "Ask Anything"}
        aria-modal={open ? "true" : undefined}
        aria-hidden={!open}
        inert={open ? undefined : true}
        className={`fixed top-0 right-0 h-full w-full sm:w-[420px] bg-slate-900 border-l border-slate-700 z-50 flex flex-col transform transition-transform duration-300 ease-in-out ${
          open ? "translate-x-0" : "pointer-events-none translate-x-full"
        }`}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-4 py-3 border-b border-slate-700">
          <h2 className="text-sm font-semibold text-slate-200">
            {agentName ? `Chat with ${agentName}` : agentId ? "Agent Chat" : "Ask Anything"}
          </h2>
          <button
            onClick={onClose}
            className="p-1 rounded hover:bg-slate-800 text-slate-400 hover:text-slate-200 transition-colors"
            aria-label="Close chat"
          >
            <svg
              xmlns="http://www.w3.org/2000/svg"
              width="18"
              height="18"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              <line x1="18" y1="6" x2="6" y2="18" />
              <line x1="6" y1="6" x2="18" y2="18" />
            </svg>
          </button>
        </div>

        {/* Messages */}
        <div ref={listRef} className="flex-1 overflow-y-auto p-4 space-y-3">
          {messages.length === 0 && (
            <div className="text-center text-slate-500 text-sm mt-8">
              <p className="mb-1">Ask any question about your business.</p>
              <p className="text-xs">
                The right agent will be routed automatically.
              </p>
            </div>
          )}

          {messages.map((msg) =>
            msg.role === "user" ? (
              <div key={msg.id} className="flex justify-end">
                {/* Aishwarya 2026-04-27 TC_005: long unbroken tokens
                    (URLs, IDs, JSON snippets) overflowed the chat
                    bubble. `break-words` + `whitespace-pre-wrap`
                    forces them to wrap inside the bubble. */}
                <div className="max-w-[80%] rounded-lg bg-blue-600 px-3 py-2 text-sm text-white whitespace-pre-wrap break-words">
                  {msg.text}
                </div>
              </div>
            ) : (
              <div key={msg.id} className="flex justify-start">
                <div className="max-w-[80%] rounded-lg bg-slate-800 border border-slate-700 px-3 py-2">
                  {msg.agent && (
                    <div className="flex items-center gap-2 mb-1">
                      <span className="inline-flex items-center rounded-full bg-primary/20 px-2 py-0.5 text-[10px] font-medium text-primary">
                        {msg.agent}
                      </span>
                      {msg.confidence != null && (
                        <span className="text-[10px] text-slate-500">
                          {Math.round(msg.confidence * 100)}%
                        </span>
                      )}
                      {msg.hitlTrigger && (
                        <span className="inline-flex items-center rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-300">
                          HITL
                        </span>
                      )}
                    </div>
                  )}
                  <p className="text-sm text-slate-300 leading-relaxed whitespace-pre-wrap break-words">
                    {msg.text}
                  </p>
                </div>
              </div>
            ),
          )}

          {sending && (
            <div className="flex justify-start">
              <div className="rounded-lg bg-slate-800 border border-slate-700 px-3 py-2">
                <div className="flex items-center gap-1">
                  <div className="h-2 w-2 rounded-full bg-slate-500 animate-bounce" />
                  <div className="h-2 w-2 rounded-full bg-slate-500 animate-bounce [animation-delay:0.15s]" />
                  <div className="h-2 w-2 rounded-full bg-slate-500 animate-bounce [animation-delay:0.3s]" />
                </div>
              </div>
            </div>
          )}
        </div>

        {/* Input */}
        <div className="shrink-0 border-t border-slate-700 bg-slate-900 p-3">
          <div className="flex min-w-0 items-center gap-2">
            <input
              ref={inputRef}
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder="Type a message..."
              disabled={sending}
              className="h-9 min-w-0 flex-1 rounded-lg border border-slate-700 bg-slate-800/50 px-3 text-sm text-slate-200 placeholder:text-slate-500 focus:outline-none focus:ring-1 focus:ring-primary disabled:opacity-50"
            />
            <button
              onClick={sendMessage}
              disabled={sending || !input.trim()}
              className="h-9 min-w-[56px] shrink-0 rounded-lg bg-primary px-3 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary/90 disabled:cursor-not-allowed disabled:opacity-50"
            >
              Send
            </button>
          </div>
        </div>
      </div>
    </>
  );
}
