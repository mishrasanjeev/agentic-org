// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { useCallback, useEffect, useState, type FormEvent } from "react";
import { Brain, Trash2, Search, Plus, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import api, { extractApiError } from "@/lib/api";

export interface MemoryEntryItem {
  id: string;
  subject: string;
  agent_id?: string | null;
  kind: string;
  content: string;
  importance: number;
  source: string;
  provenance?: string;
  retention_days: number;
  created_at?: string | null;
  expires_at?: string | null;
  recall_count: number;
}

export default function MemoryConsolePage() {
  const [subject, setSubject] = useState("user:default");
  const [queryText, setQueryText] = useState("");
  const [entries, setEntries] = useState<MemoryEntryItem[]>([]);
  const [policyEnabled, setPolicyEnabled] = useState(true);
  const [kinds, setKinds] = useState<string[]>(["fact", "preference", "summary", "event"]);
  const [newContent, setNewContent] = useState("");
  const [newKind, setNewKind] = useState("fact");
  const [newImportance, setNewImportance] = useState(3);
  const [statusMsg, setStatusMsg] = useState("");
  const [errorMsg, setErrorMsg] = useState("");
  const [busy, setBusy] = useState(false);

  const loadPolicy = useCallback(async () => {
    try {
      const resp = await api.get("/memory/policy");
      setPolicyEnabled(Boolean(resp.data?.enabled));
      if (Array.isArray(resp.data?.kinds) && resp.data.kinds.length > 0) {
        setKinds(resp.data.kinds);
      }
    } catch {
      // Policy endpoint is advisory when runtime memory flag is off
    }
  }, []);

  const searchMemories = useCallback(async () => {
    if (!subject.trim()) return;
    setBusy(true);
    setErrorMsg("");
    try {
      const resp = await api.get("/memory", {
        params: {
          subject: subject.trim(),
          ...(queryText.trim() ? { q: queryText.trim() } : {}),
        },
      });
      setEntries(Array.isArray(resp.data?.entries) ? resp.data.entries : []);
    } catch (err: unknown) {
      setErrorMsg(extractApiError(err, "Unable to recall memories for subject"));
    } finally {
      setBusy(false);
    }
  }, [subject, queryText]);

  useEffect(() => {
    void loadPolicy();
  }, [loadPolicy]);

  async function handleStoreMemory(event: FormEvent) {
    event.preventDefault();
    if (!subject.trim() || !newContent.trim()) return;
    setBusy(true);
    setErrorMsg("");
    setStatusMsg("");
    try {
      await api.post("/memory", {
        subject: subject.trim(),
        content: newContent.trim(),
        kind: newKind,
        importance: Number(newImportance) || 3,
      });
      setNewContent("");
      setStatusMsg(`Stored ${newKind} memory for ${subject.trim()}`);
      await searchMemories();
    } catch (err: unknown) {
      setErrorMsg(extractApiError(err, "Failed to store memory"));
    } finally {
      setBusy(false);
    }
  }

  async function handleEraseSubject() {
    if (!subject.trim()) return;
    setBusy(true);
    setErrorMsg("");
    setStatusMsg("");
    try {
      const resp = await api.delete("/memory", { params: { subject: subject.trim() } });
      const erased = Number(resp.data?.erased ?? 0);
      setEntries([]);
      setStatusMsg(`Erased ${erased} memory entries for subject ${subject.trim()}`);
    } catch (err: unknown) {
      setErrorMsg(extractApiError(err, "Subject erasure failed"));
    } finally {
      setBusy(false);
    }
  }

  async function handlePruneExpired() {
    setBusy(true);
    setErrorMsg("");
    setStatusMsg("");
    try {
      const resp = await api.post("/memory/prune");
      setStatusMsg(`Pruned ${Number(resp.data?.pruned ?? 0)} expired entries`);
    } catch (err: unknown) {
      setErrorMsg(extractApiError(err, "Memory prune failed"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-6">
      <header className="flex flex-wrap items-start justify-between gap-4 border-b pb-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Cognitive Memory &amp; Subject Erasure</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Inspect hybrid long-term memories by subject, enforce provenance quarantine, and execute 1-click DPDP/GDPR erasure.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <span className="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium">
            <Brain size={14} />
            {policyEnabled ? "Runtime memory active" : "Runtime memory off"}
          </span>
          <Button variant="outline" size="sm" disabled={busy} onClick={() => void handlePruneExpired()}>
            <RefreshCw size={14} className="mr-1.5" />
            Prune Expired
          </Button>
        </div>
      </header>

      {statusMsg && (
        <div role="status" className="rounded-md border px-4 py-3 text-sm font-medium">
          {statusMsg}
        </div>
      )}

      {errorMsg && (
        <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {errorMsg}
        </div>
      )}

      <section className="grid gap-4 rounded-lg border p-4 md:grid-cols-4" aria-label="Subject recall controls">
        <label className="text-sm font-medium md:col-span-2">
          Subject identifier
          <input
            value={subject}
            onChange={(e) => setSubject(e.target.value)}
            placeholder="user:123 or vendor:acme-01"
            aria-label="Subject identifier"
            className="mt-1 w-full rounded border bg-background px-3 py-2 font-mono text-sm"
          />
        </label>
        <label className="text-sm font-medium">
          Semantic / keyword filter
          <input
            value={queryText}
            onChange={(e) => setQueryText(e.target.value)}
            placeholder="Optional recall query..."
            aria-label="Semantic query filter"
            className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm"
          />
        </label>
        <div className="flex items-end gap-2">
          <Button type="button" disabled={busy || !subject.trim()} onClick={() => void searchMemories()}>
            <Search size={14} className="mr-1.5" />
            Recall
          </Button>
          <Button
            type="button"
            variant="outline"
            disabled={busy || !subject.trim()}
            onClick={() => void handleEraseSubject()}
            aria-label="Erase all memories for subject"
          >
            <Trash2 size={14} className="mr-1.5" />
            Erase Subject
          </Button>
        </div>
      </section>

      <form onSubmit={(e) => void handleStoreMemory(e)} className="space-y-3 rounded-lg border p-4" aria-label="Store verified memory form">
        <div className="grid gap-3 md:grid-cols-4">
          <label className="text-sm font-medium md:col-span-2">
            Memory content
            <input
              required
              value={newContent}
              onChange={(e) => setNewContent(e.target.value)}
              placeholder="Preferred settlement currency: INR"
              aria-label="Memory content"
              className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm"
            />
          </label>
          <label className="text-sm font-medium">
            Kind
            <select
              value={newKind}
              onChange={(e) => setNewKind(e.target.value)}
              className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm"
            >
              {kinds.map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </select>
          </label>
          <label className="text-sm font-medium">
            Importance (1–5)
            <input
              type="number"
              min={1}
              max={5}
              value={newImportance}
              onChange={(e) => setNewImportance(Number(e.target.value))}
              className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm tabular-nums"
            />
          </label>
        </div>
        <div className="flex justify-end">
          <Button type="submit" size="sm" disabled={busy}>
            <Plus size={14} className="mr-1.5" />
            Store Memory
          </Button>
        </div>
      </form>

      <section className="space-y-3" aria-label="Recalled memories list">
        {entries.length === 0 ? (
          <div className="rounded-lg border p-6 text-center text-sm text-muted-foreground">
            Enter a subject identifier and click Recall to inspect active long-term memories.
          </div>
        ) : (
          <div className="divide-y rounded-lg border">
            {entries.map((entry) => (
              <div key={entry.id} className="flex flex-wrap items-start justify-between gap-3 p-4">
                <div className="min-w-0 space-y-1">
                  <div className="flex flex-wrap items-center gap-2 text-xs">
                    <span className="rounded border px-2 py-0.5 font-medium uppercase">{entry.kind}</span>
                    <span className="rounded border px-2 py-0.5 text-muted-foreground">
                      {entry.provenance || "user_direct"}
                    </span>
                    <span className="text-muted-foreground tabular-nums">
                      Importance {entry.importance}/5 · Recalled {entry.recall_count}×
                    </span>
                  </div>
                  <p className="text-sm font-medium break-words">{entry.content}</p>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
