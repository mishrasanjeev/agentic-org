// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import api, { extractApiError } from "@/lib/api";
import { extractReadableAgentOutput } from "@/lib/agent-output";
import { useSelectedCompanyId } from "@/lib/companyScope";
import { useAuth } from "@/contexts/AuthContext";
import { APPROVAL_ROLES } from "@/lib/roles";
import {
  streamSsePost,
  uploadMediaAsset,
  type ChatArtifactItem,
  type ChatAttachmentItem,
  type ChatCitationItem,
  type ChatThreadMessageItem,
  type ChatThreadSummaryItem,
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
import LiveVoiceOrb from "@/components/chat/LiveVoiceOrb";

interface AgentOption {
  id: string;
  name: string;
  employee_name?: string;
  domain: string;
  agent_type: string;
}

const STARTER_PROMPTS = [
  {
    title: "Reconcile vendor invoice & GST",
    prompt: "Review the attached vendor invoice PDF, verify GSTIN and line-item totals, and flag any three-way match variances.",
    domain: "Finance",
  },
  {
    title: "Cash runway & burn breakdown",
    prompt: "Summarize our current cash runway, monthly net burn, and top receivables aging buckets in a Markdown table.",
    domain: "Finance",
  },
  {
    title: "Headcount & attrition analysis",
    prompt: "Analyze quarterly headcount movement, open requisitions, and attrition drivers across departments.",
    domain: "HR",
  },
  {
    title: "Campaign funnel & CAC summary",
    prompt: "Compare paid acquisition channel conversions, pipeline velocity, and CAC efficiency for this month.",
    domain: "Marketing",
  },
];

export default function ChatWorkspace() {
  useTranslation();
  const auth = useAuth();
  const companyId = useSelectedCompanyId();
  const canApproveInline = APPROVAL_ROLES.includes((auth.user?.role || "") as any);

  const [threads, setThreads] = useState<ChatThreadSummaryItem[]>([]);
  const [activeThreadId, setActiveThreadId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatThreadMessageItem[]>([]);
  const [agents, setAgents] = useState<AgentOption[]>([]);
  const [selectedAgentId, setSelectedAgentId] = useState<string>("");
  const [threadSearch, setThreadSearch] = useState("");
  const [loadingThreads, setLoadingThreads] = useState(false);
  const [loadingMessages, setLoadingMessages] = useState(false);
  const [mobileThreadsOpen, setMobileThreadsOpen] = useState(false);

  const [input, setInput] = useState("");
  const [pendingAttachments, setPendingAttachments] = useState<ChatAttachmentItem[]>([]);
  const [uploadingFiles, setUploadingFiles] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [dragActive, setDragActive] = useState(false);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [activeCitation, setActiveCitation] = useState<ChatCitationItem | null>(null);
  const [liveVoiceOpen, setLiveVoiceOpen] = useState(false);

  const fileInputRef = useRef<HTMLInputElement>(null);
  const cameraInputRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const abortControllerRef = useRef<AbortController | null>(null);

  const selectedAgent = useMemo(
    () => agents.find((a) => a.id === selectedAgentId) ?? null,
    [agents, selectedAgentId],
  );

  // Load visible active agents for explicit selection
  useEffect(() => {
    let active = true;
    const params: Record<string, unknown> = { page: 1, per_page: 100 };
    if (companyId) params.company_id = companyId;
    api
      .get("/agents", { params })
      .then(({ data }) => {
        if (!active) return;
        const items: AgentOption[] = Array.isArray(data?.items) ? data.items : [];
        setAgents(items);
      })
      .catch(() => {
        if (active) setAgents([]);
      });
    return () => {
      active = false;
    };
  }, [companyId]);

  const fetchThreads = useCallback(async () => {
    setLoadingThreads(true);
    try {
      const qs = new URLSearchParams();
      if (companyId) qs.set("company_id", companyId);
      if (threadSearch.trim()) qs.set("search", threadSearch.trim());
      const suffix = qs.toString() ? `?${qs.toString()}` : "";
      const { data } = await api.get(`/chat/threads${suffix}`);
      const items: ChatThreadSummaryItem[] = Array.isArray(data?.items) ? data.items : [];
      setThreads(items);
    } catch {
      setThreads([]);
    } finally {
      setLoadingThreads(false);
    }
  }, [companyId, threadSearch]);

  useEffect(() => {
    void fetchThreads();
  }, [fetchThreads]);

  const selectThread = useCallback(async (threadId: string) => {
    setActiveThreadId(threadId);
    setMobileThreadsOpen(false);
    setLoadingMessages(true);
    setErrorBanner(null);
    try {
      const { data } = await api.get(`/chat/threads/${threadId}`);
      const loaded: ChatThreadMessageItem[] = Array.isArray(data?.messages) ? data.messages : [];
      setMessages(loaded);
      if (data?.thread?.agent_id) {
        setSelectedAgentId(String(data.thread.agent_id));
      }
    } catch (err) {
      setErrorBanner(extractApiError(err, "Could not load conversation messages."));
    } finally {
      setLoadingMessages(false);
    }
  }, []);

  // Auto-scroll conversation canvas on message updates
  useEffect(() => {
    if (scrollContainerRef.current) {
      scrollContainerRef.current.scrollTop = scrollContainerRef.current.scrollHeight;
    }
  }, [messages, streaming]);

  // Auto-grow multiline composer textarea
  const adjustTextareaHeight = () => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`;
  };

  const handleFilesSelected = useCallback(
    async (files: FileList | File[]) => {
      const list = Array.from(files);
      if (list.length === 0) return;
      setUploadingFiles(true);
      setErrorBanner(null);
      try {
        const uploaded: ChatAttachmentItem[] = [];
        for (const file of list) {
          const item = await uploadMediaAsset(file, {
            source: "chat_upload",
            companyId: companyId || undefined,
            threadId: activeThreadId || undefined,
          });
          uploaded.push(item);
        }
        setPendingAttachments((prev) => [...prev, ...uploaded]);
      } catch (err) {
        setErrorBanner(extractApiError(err, "Attachment upload failed. Check file format and size."));
      } finally {
        setUploadingFiles(false);
      }
    },
    [companyId, activeThreadId],
  );

  const handlePaste = useCallback(
    (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
      const items = e.clipboardData?.items;
      if (!items) return;
      const files: File[] = [];
      for (let i = 0; i < items.length; i += 1) {
        const item = items[i];
        if (item.kind === "file") {
          const file = item.getAsFile();
          if (file) files.push(file);
        }
      }
      if (files.length > 0) {
        e.preventDefault();
        void handleFilesSelected(files);
      }
    },
    [handleFilesSelected],
  );

  const handleDrop = useCallback(
    (e: React.DragEvent<HTMLDivElement>) => {
      e.preventDefault();
      setDragActive(false);
      if (e.dataTransfer?.files?.length) {
        void handleFilesSelected(e.dataTransfer.files);
      }
    },
    [handleFilesSelected],
  );

  const startNewThread = () => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
    setActiveThreadId(null);
    setMessages([]);
    setPendingAttachments([]);
    setErrorBanner(null);
    setMobileThreadsOpen(false);
    setTimeout(() => textareaRef.current?.focus(), 80);
  };

  const handleTogglePin = async (thread: ChatThreadSummaryItem, e: React.MouseEvent) => {
    e.stopPropagation();
    try {
      await api.patch(`/chat/threads/${thread.id}`, { pinned: !thread.pinned });
      await fetchThreads();
    } catch (err) {
      setErrorBanner(extractApiError(err, "Could not update thread pin state."));
    }
  };

  const handleDeleteThread = async (threadId: string, e: React.MouseEvent) => {
    e.stopPropagation();
    try {
      await api.delete(`/chat/threads/${threadId}`);
      if (activeThreadId === threadId) {
        setActiveThreadId(null);
        setMessages([]);
      }
      await fetchThreads();
    } catch (err) {
      setErrorBanner(extractApiError(err, "Could not delete conversation."));
    }
  };

  const stopStreaming = () => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
    setStreaming(false);
  };

  const sendTurn = async (overridePrompt?: string) => {
    const queryText = (overridePrompt ?? input).trim();
    if ((!queryText && pendingAttachments.length === 0) || streaming || uploadingFiles) return;

    setErrorBanner(null);
    const turnAttachments = [...pendingAttachments];
    setInput("");
    setPendingAttachments([]);
    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
    }

    const optimisticUserId = `user-${crypto.randomUUID()}`;
    const optimisticAgentId = `agent-${crypto.randomUUID()}`;
    const nowIso = new Date().toISOString();

    setMessages((prev) => [
      ...prev,
      {
        id: optimisticUserId,
        role: "user",
        text: queryText,
        attachments: turnAttachments,
        created_at: nowIso,
      },
      {
        id: optimisticAgentId,
        role: "agent",
        text: "",
        agent_name: selectedAgent ? selectedAgent.employee_name || selectedAgent.name : "Routing…",
        tool_calls: [],
        citations: [],
        artifacts: [],
        created_at: nowIso,
      },
    ]);
    setStreaming(true);

    try {
      let threadId = activeThreadId;
      if (!threadId) {
        const { data: created } = await api.post("/chat/threads", {
          company_id: companyId || "",
          agent_id: selectedAgentId || "",
          title: queryText.slice(0, 120) || turnAttachments[0]?.filename || "New conversation",
        });
        threadId = String(created.id);
        setActiveThreadId(threadId);
      }

      const controller = new AbortController();
      abortControllerRef.current = controller;

      let streamedText = "";
      const liveToolCalls: ChatToolCallItem[] = [];
      const liveCitations: ChatCitationItem[] = [];
      const liveArtifacts: ChatArtifactItem[] = [];

      const updateOptimisticAgent = (patch: Partial<ChatThreadMessageItem>) => {
        setMessages((prev) =>
          prev.map((m) => (m.id === optimisticAgentId ? { ...m, ...patch } : m)),
        );
      };

      await streamSsePost(
        `/chat/threads/${threadId}/messages:stream`,
        {
          query: queryText,
          company_id: companyId || "",
          agent_id: selectedAgentId || "",
          attachments: turnAttachments.map((a) => a.asset_id),
        },
        (ev) => {
          if (ev.event === "text.delta") {
            const delta = typeof ev.data.delta === "string" ? ev.data.delta : "";
            streamedText += delta;
            updateOptimisticAgent({ text: streamedText });
          } else if (ev.event === "tool.started") {
            liveToolCalls.push({
              tool_name: String(ev.data.tool_name || ev.data.tool || "tool"),
              connector: typeof ev.data.connector === "string" ? ev.data.connector : undefined,
              status: "running",
            });
            updateOptimisticAgent({ tool_calls: [...liveToolCalls] });
          } else if (ev.event === "tool.completed") {
            const toolName = String(ev.data.tool_name || ev.data.tool || "tool");
            const idx = liveToolCalls.findIndex(
              (t) => (t.tool_name || t.tool) === toolName && t.status === "running",
            );
            const updatedItem: ChatToolCallItem = {
              tool_name: toolName,
              connector: typeof ev.data.connector === "string" ? ev.data.connector : undefined,
              status: String(ev.data.status || "success"),
              latency_ms: typeof ev.data.latency_ms === "number" ? ev.data.latency_ms : undefined,
            };
            if (idx >= 0) {
              liveToolCalls[idx] = updatedItem;
            } else {
              liveToolCalls.push(updatedItem);
            }
            updateOptimisticAgent({ tool_calls: [...liveToolCalls] });
          } else if (ev.event === "citation.added") {
            liveCitations.push({
              id: String(ev.data.id || `cit-${liveCitations.length + 1}`),
              title: String(ev.data.title || "Source"),
              excerpt: String(ev.data.excerpt || ""),
              page: typeof ev.data.page === "number" ? ev.data.page : undefined,
              score: typeof ev.data.score === "number" ? ev.data.score : undefined,
              url: typeof ev.data.url === "string" ? ev.data.url : undefined,
            });
            updateOptimisticAgent({ citations: [...liveCitations] });
          } else if (ev.event === "artifact.created") {
            liveArtifacts.push({
              id: String(ev.data.id || ev.data.asset_id || `art-${liveArtifacts.length + 1}`),
              asset_id: typeof ev.data.asset_id === "string" ? ev.data.asset_id : undefined,
              artifact_type: String(ev.data.artifact_type || "file"),
              title: typeof ev.data.title === "string" ? ev.data.title : undefined,
              filename: typeof ev.data.filename === "string" ? ev.data.filename : undefined,
              mime_type: typeof ev.data.mime_type === "string" ? ev.data.mime_type : undefined,
              size_bytes: typeof ev.data.size_bytes === "number" ? ev.data.size_bytes : undefined,
              content_url: typeof ev.data.content_url === "string" ? ev.data.content_url : undefined,
              spec:
                typeof ev.data.spec === "object" && ev.data.spec !== null
                  ? (ev.data.spec as Record<string, unknown>)
                  : undefined,
            });
            updateOptimisticAgent({ artifacts: [...liveArtifacts] });
          } else if (ev.event === "hitl.interrupt") {
            updateOptimisticAgent({
              hitl_trigger: typeof ev.data.hitl_trigger === "string" ? ev.data.hitl_trigger : "policy_gate",
              hitl_item_id: typeof ev.data.hitl_item_id === "string" ? ev.data.hitl_item_id : null,
            });
          } else if (ev.event === "run.completed") {
            const finalAnswer = extractReadableAgentOutput(
              ev.data.answer ?? streamedText,
              streamedText || "Completed.",
            );
            const agentMsg = ev.data.agent_message as ChatThreadMessageItem | undefined;
            updateOptimisticAgent({
              id: agentMsg?.id || optimisticAgentId,
              text: finalAnswer,
              agent_name: String(ev.data.agent || agentMsg?.agent_name || "Agent"),
              domain: typeof ev.data.domain === "string" ? ev.data.domain : undefined,
              confidence: typeof ev.data.confidence === "number" ? ev.data.confidence : undefined,
              hitl_trigger:
                typeof ev.data.hitl_trigger === "string" ? ev.data.hitl_trigger : undefined,
              tool_calls: Array.isArray(ev.data.tool_calls)
                ? (ev.data.tool_calls as ChatToolCallItem[])
                : liveToolCalls,
              citations: Array.isArray(ev.data.citations)
                ? (ev.data.citations as ChatCitationItem[])
                : liveCitations,
              artifacts: Array.isArray(ev.data.artifacts)
                ? (ev.data.artifacts as ChatArtifactItem[])
                : liveArtifacts,
            });
          } else if (ev.event === "run.error") {
            const detail =
              typeof ev.data.detail === "string"
                ? ev.data.detail
                : "The agent run encountered an error.";
            updateOptimisticAgent({
              text: detail,
              agent_name: "System",
            });
          }
        },
        controller.signal,
      );

      await fetchThreads();
    } catch (err) {
      if ((err as Error)?.name === "AbortError") {
        return;
      }
      const message = extractApiError(
        err,
        err instanceof Error ? err.message : "Could not complete chat turn.",
      );
      setErrorBanner(message);
      setMessages((prev) =>
        prev.map((m) =>
          m.id === optimisticAgentId
            ? { ...m, text: message, agent_name: "System" }
            : m,
        ),
      );
    } finally {
      abortControllerRef.current = null;
      setStreaming(false);
    }
  };

  const handleComposerKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void sendTurn();
    }
  };

  const threadRail = (
    <div className="flex h-full flex-col bg-slate-950 text-slate-100">
      <div className="border-b border-slate-800 p-3 space-y-2.5">
        <button
          type="button"
          onClick={startNewThread}
          data-testid="new-chat-thread-btn"
          className="flex min-h-[44px] w-full items-center justify-center gap-2 rounded-lg bg-teal-600 px-3.5 py-2 text-sm font-medium text-white hover:bg-teal-500 transition-colors"
        >
          <span>+ New Conversation</span>
        </button>
        <input
          type="search"
          value={threadSearch}
          onChange={(e) => setThreadSearch(e.target.value)}
          placeholder="Search threads…"
          aria-label="Search chat threads"
          className="min-h-[38px] w-full rounded-lg border border-slate-800 bg-slate-900 px-3 text-xs text-slate-200 placeholder:text-slate-400 focus:border-teal-500 focus:outline-none"
        />
      </div>

      <div className="flex-1 overflow-y-auto p-2 space-y-1">
        {loadingThreads && threads.length === 0 && (
          <p className="px-2 py-4 text-center text-xs text-slate-400">Loading threads…</p>
        )}
        {!loadingThreads && threads.length === 0 && (
          <p className="px-3 py-6 text-center text-xs leading-relaxed text-slate-400">
            No saved threads yet. Start a conversation or attach a file to create one.
          </p>
        )}
        {threads.map((thread) => {
          const active = thread.id === activeThreadId;
          return (
            <div
              key={thread.id}
              role="button"
              tabIndex={0}
              onClick={() => void selectThread(thread.id)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  void selectThread(thread.id);
                }
              }}
              className={`group flex min-h-[48px] cursor-pointer items-center justify-between gap-2 rounded-lg px-3 py-2 text-left transition-colors ${
                active
                  ? "bg-slate-800/90 text-white border border-slate-700"
                  : "text-slate-300 hover:bg-slate-900"
              }`}
            >
              <div className="min-w-0 flex-1">
                <p className="truncate text-xs font-medium">
                  {thread.pinned ? "★ " : ""}
                  {thread.title}
                </p>
                <p className="mt-0.5 truncate text-[11px] text-slate-400">
                  {thread.agent_name || thread.domain || "Auto-routed"}
                </p>
              </div>
              <div className="flex shrink-0 items-center gap-1 opacity-80 group-hover:opacity-100">
                <button
                  type="button"
                  onClick={(e) => void handleTogglePin(thread, e)}
                  aria-label={thread.pinned ? "Unpin thread" : "Pin thread"}
                  className="min-h-[28px] min-w-[28px] rounded px-1.5 text-xs text-slate-400 hover:bg-slate-700 hover:text-amber-300"
                >
                  ★
                </button>
                <button
                  type="button"
                  onClick={(e) => void handleDeleteThread(thread.id, e)}
                  aria-label="Delete thread"
                  className="min-h-[28px] min-w-[28px] rounded px-1.5 text-xs text-slate-400 hover:bg-slate-700 hover:text-rose-300"
                >
                  ×
                </button>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );

  return (
    <div
      onDragOver={(e) => {
        e.preventDefault();
        setDragActive(true);
      }}
      onDragLeave={(e) => {
        if (e.currentTarget === e.target) setDragActive(false);
      }}
      onDrop={handleDrop}
      className="relative flex h-[calc(100vh-4rem)] w-full overflow-hidden rounded-xl border border-slate-800 bg-slate-950 text-slate-100"
    >
      {dragActive && (
        <div className="pointer-events-none absolute inset-0 z-40 flex items-center justify-center bg-slate-950/85 backdrop-blur-xs">
          <div className="rounded-xl border-2 border-dashed border-teal-400 bg-slate-900/90 px-8 py-6 text-center">
            <p className="text-base font-semibold text-teal-300">Drop files to attach</p>
            <p className="mt-1 text-xs text-slate-300">
              PDFs, Office docs, spreadsheets, images, audio, and video are encrypted in MediaVault
            </p>
          </div>
        </div>
      )}

      {/* Desktop thread rail */}
      <aside className="hidden w-72 shrink-0 border-r border-slate-800 lg:block">{threadRail}</aside>

      {/* Mobile thread drawer */}
      {mobileThreadsOpen && (
        <div
          className="fixed inset-0 z-40 flex bg-black/60 lg:hidden"
          onClick={() => setMobileThreadsOpen(false)}
        >
          <div className="h-full w-72 max-w-[85vw]" onClick={(e) => e.stopPropagation()}>
            {threadRail}
          </div>
        </div>
      )}

      {/* Main workspace column */}
      <div className="flex min-w-0 flex-1 flex-col">
        {/* Workspace Header */}
        <header className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 bg-slate-900/70 px-4 py-2.5">
          <div className="flex min-w-0 items-center gap-2.5">
            <button
              type="button"
              onClick={() => setMobileThreadsOpen(true)}
              aria-label="Open conversations list"
              className="inline-flex min-h-[40px] min-w-[40px] items-center justify-center rounded-lg border border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800 lg:hidden"
            >
              ☰
            </button>
            <div className="min-w-0">
              <h1 className="truncate text-sm font-semibold text-white">Multimedia Agent Workspace</h1>
              <p className="truncate text-xs text-slate-400">
                Encrypted multi-thread chat with documents, images, audio, live tools, and citations
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <label htmlFor="workspace-agent-select" className="sr-only">
              Target agent
            </label>
            <select
              id="workspace-agent-select"
              value={selectedAgentId}
              onChange={(e) => setSelectedAgentId(e.target.value)}
              className="min-h-[38px] max-w-[220px] rounded-lg border border-slate-700 bg-slate-900 px-3 text-xs text-slate-200 focus:border-teal-500 focus:outline-none"
            >
              <option value="">Auto-route by domain</option>
              {agents.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.employee_name || a.name} ({a.domain})
                </option>
              ))}
            </select>
            <button
              type="button"
              data-testid="workspace-live-voice-toggle"
              onClick={() => setLiveVoiceOpen((v) => !v)}
              aria-pressed={liveVoiceOpen}
              className={`inline-flex min-h-[38px] items-center gap-1.5 rounded-lg border px-3 text-xs font-medium transition-colors ${
                liveVoiceOpen
                  ? "border-teal-400 bg-teal-950/70 text-teal-200"
                  : "border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800"
              }`}
            >
              <span aria-hidden="true">◉</span>
              <span>{liveVoiceOpen ? "Live Voice Active" : "Live Voice"}</span>
            </button>
          </div>
        </header>

        <LiveVoiceOrb
          open={liveVoiceOpen}
          threadId={activeThreadId}
          agentId={selectedAgentId || null}
          companyId={companyId || null}
          onClose={() => setLiveVoiceOpen(false)}
          onTurnCompleted={() => {
            if (activeThreadId) {
              void selectThread(activeThreadId);
            }
          }}
        />

        {errorBanner && (
          <div
            role="alert"
            className="flex items-center justify-between gap-3 border-b border-rose-500/30 bg-rose-950/50 px-4 py-2 text-xs text-rose-200"
          >
            <span>{errorBanner}</span>
            <button
              type="button"
              onClick={() => setErrorBanner(null)}
              className="rounded px-2 py-0.5 text-rose-200 hover:bg-rose-900/50"
            >
              Dismiss
            </button>
          </div>
        )}

        {/* Messages Canvas */}
        <div ref={scrollContainerRef} className="flex-1 overflow-y-auto px-4 py-5 space-y-4">
          {loadingMessages && (
            <p className="text-center text-xs text-slate-400">Decrypting thread history…</p>
          )}

          {!loadingMessages && messages.length === 0 && (
            <div className="mx-auto max-w-2xl py-8">
              <div className="text-center">
                <h2 className="text-lg font-semibold text-white">
                  Ask any domain agent or drop files to analyze
                </h2>
                <p className="mt-1.5 text-xs leading-relaxed text-slate-400">
                  Attach invoices, contracts, CSVs, screenshots, or voice recordings. Every upload is
                  magic-byte verified and encrypted with a per-asset key under your tenant KEK.
                </p>
              </div>
              <div className="mt-6 grid grid-cols-1 gap-3 sm:grid-cols-2">
                {STARTER_PROMPTS.map((card) => (
                  <button
                    key={card.title}
                    type="button"
                    onClick={() => void sendTurn(card.prompt)}
                    className="flex min-h-[84px] flex-col justify-between rounded-xl border border-slate-800 bg-slate-900/70 p-3.5 text-left hover:border-teal-500/50 hover:bg-slate-900 transition-colors"
                  >
                    <div>
                      <span className="inline-block rounded bg-teal-500/15 px-2 py-0.5 text-[10px] font-medium text-teal-300">
                        {card.domain}
                      </span>
                      <p className="mt-1.5 text-xs font-semibold text-slate-100">{card.title}</p>
                    </div>
                    <p className="mt-1 line-clamp-2 text-[11px] text-slate-400">{card.prompt}</p>
                  </button>
                ))}
              </div>
            </div>
          )}

          {messages.map((msg) => {
            const isUser = msg.role === "user";
            const displayAgent = msg.agent_name || msg.agent || "Agent";

            if (isUser) {
              return (
                <div key={msg.id} className="flex justify-end">
                  <div className="max-w-[88%] sm:max-w-[75%] space-y-2 rounded-2xl rounded-br-sm bg-sky-700 px-4 py-2.5 text-sm text-white shadow-sm">
                    {msg.attachments && msg.attachments.length > 0 && (
                      <AttachmentChipList attachments={msg.attachments} />
                    )}
                    {msg.text && (
                      <p className="whitespace-pre-wrap break-words leading-relaxed">{msg.text}</p>
                    )}
                  </div>
                </div>
              );
            }

            return (
              <div key={msg.id} className="flex justify-start">
                <div className="w-full max-w-[92%] sm:max-w-[82%] rounded-2xl rounded-bl-sm border border-slate-800 bg-slate-900/85 px-4 py-3 shadow-sm">
                  <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="inline-flex items-center rounded-full bg-teal-500/15 px-2.5 py-0.5 text-[11px] font-medium text-teal-300">
                        {displayAgent}
                      </span>
                      {msg.domain && (
                        <span className="text-[11px] capitalize text-slate-400">{msg.domain}</span>
                      )}
                      {typeof msg.confidence === "number" && (
                        <span className="font-mono text-[11px] text-slate-400">
                          {Math.round(msg.confidence * 100)}% confidence
                        </span>
                      )}
                    </div>
                    {msg.text && !streaming && (
                      <ReadAloudButton
                        text={msg.text}
                        onError={(errMsg) => setErrorBanner(errMsg)}
                      />
                    )}
                  </div>

                  {msg.text ? (
                    <SafeMarkdown text={msg.text} />
                  ) : (
                    streaming && (
                      <div className="flex items-center gap-2 py-1 text-xs text-slate-400">
                        <span className="h-2 w-2 rounded-full bg-teal-400 animate-pulse" />
                        <span>Reasoning and streaming response…</span>
                      </div>
                    )
                  )}

                  {msg.tool_calls && msg.tool_calls.length > 0 && (
                    <ToolCallsAccordion toolCalls={msg.tool_calls} />
                  )}

                  {msg.artifacts && msg.artifacts.length > 0 && (
                    <ArtifactCardList artifacts={msg.artifacts} />
                  )}

                  {msg.citations && msg.citations.length > 0 && (
                    <CitationPills citations={msg.citations} onSelect={setActiveCitation} />
                  )}

                  {msg.hitl_trigger && (
                    <HitlInlineCard
                      trigger={msg.hitl_trigger}
                      hitlItemId={msg.hitl_item_id}
                      canDecide={canApproveInline}
                    />
                  )}
                </div>
              </div>
            );
          })}
        </div>

        {/* Multimedia Composer */}
        <div
          role="region"
          aria-label="Chat composer"
          className="border-t border-slate-800 bg-slate-900/90 p-3 space-y-2.5"
        >
          {pendingAttachments.length > 0 && (
            <AttachmentChipList
              attachments={pendingAttachments}
              onRemove={(assetId) =>
                setPendingAttachments((prev) => prev.filter((item) => item.asset_id !== assetId))
              }
              compact
            />
          )}

          <div className="flex items-end gap-2">
            <input
              ref={fileInputRef}
              type="file"
              multiple
              data-testid="chat-workspace-file-input"
              onChange={(e) => {
                if (e.target.files) void handleFilesSelected(e.target.files);
                e.target.value = "";
              }}
              className="hidden"
            />
            <input
              ref={cameraInputRef}
              type="file"
              accept="image/*"
              capture="environment"
              onChange={(e) => {
                if (e.target.files) void handleFilesSelected(e.target.files);
                e.target.value = "";
              }}
              className="hidden"
            />

            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              disabled={uploadingFiles || streaming}
              aria-label="Attach files"
              title="Attach PDF, Office doc, CSV, image, audio, or video"
              className="inline-flex min-h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-lg border border-slate-700 bg-slate-950 text-base font-semibold text-slate-200 hover:border-teal-500/60 hover:bg-slate-800 disabled:opacity-50 transition-colors"
            >
              +
            </button>

            <button
              type="button"
              onClick={() => cameraInputRef.current?.click()}
              disabled={uploadingFiles || streaming}
              aria-label="Capture photo"
              title="Capture document or whiteboard image"
              className="hidden sm:inline-flex min-h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-lg border border-slate-700 bg-slate-950 px-2.5 text-xs font-medium text-slate-300 hover:border-teal-500/60 hover:bg-slate-800 disabled:opacity-50 transition-colors"
            >
              Cam
            </button>

            <VoiceComposerControls
              disabled={uploadingFiles || streaming}
              companyId={companyId || undefined}
              threadId={activeThreadId}
              onDictationTranscript={(transcript) => {
                setInput((prev) => (prev.trim() ? `${prev.trim()} ${transcript}` : transcript));
                setTimeout(() => adjustTextareaHeight(), 0);
              }}
              onVoiceNoteCreated={(attachment, transcript) => {
                setPendingAttachments((prev) => [...prev, attachment]);
                if (transcript) {
                  setInput((prev) => (prev.trim() ? `${prev.trim()} ${transcript}` : transcript));
                  setTimeout(() => adjustTextareaHeight(), 0);
                }
              }}
              onError={(errMsg) => setErrorBanner(errMsg)}
            />

            <textarea
              ref={textareaRef}
              rows={1}
              value={input}
              onChange={(e) => {
                setInput(e.target.value);
                adjustTextareaHeight();
              }}
              onKeyDown={handleComposerKeyDown}
              onPaste={handlePaste}
              placeholder={
                uploadingFiles
                  ? "Encrypting and uploading attachment…"
                  : "Message an agent, dictate voice, paste a screenshot, or drop files…"
              }
              disabled={streaming}
              className="min-h-[44px] max-h-[180px] min-w-0 flex-1 resize-none rounded-lg border border-slate-700 bg-slate-950 px-3.5 py-2.5 text-sm text-slate-100 placeholder:text-slate-400 focus:border-teal-500 focus:outline-none disabled:opacity-60"
            />

            {streaming ? (
              <button
                type="button"
                onClick={stopStreaming}
                className="min-h-[44px] shrink-0 rounded-lg bg-rose-600 px-4 text-xs font-semibold text-white hover:bg-rose-500 transition-colors"
              >
                Stop
              </button>
            ) : (
              <button
                type="button"
                onClick={() => void sendTurn()}
                disabled={uploadingFiles || (!input.trim() && pendingAttachments.length === 0)}
                className="min-h-[44px] min-w-[72px] shrink-0 rounded-lg bg-teal-600 px-4 text-sm font-medium text-white hover:bg-teal-500 disabled:cursor-not-allowed disabled:opacity-50 transition-colors"
              >
                Send
              </button>
            )}
          </div>
        </div>
      </div>

      <CitationPreviewDrawer citation={activeCitation} onClose={() => setActiveCitation(null)} />
    </div>
  );
}
