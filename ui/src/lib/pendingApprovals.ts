// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { useEffect, useSyncExternalStore } from "react";
import api from "./api";

export interface PendingApprovalItem {
  id: string;
  title: string;
  priority: string;
  created_at: string;
}

export interface PendingApprovalsSnapshot {
  count: number;
  items: PendingApprovalItem[];
}

const POLL_INTERVAL_MS = 30_000;
const EMPTY_SNAPSHOT: PendingApprovalsSnapshot = { count: 0, items: [] };

let snapshot: PendingApprovalsSnapshot = EMPTY_SNAPSHOT;
const listeners = new Set<() => void>();
let activePollers = 0;
let pollTimer: ReturnType<typeof setInterval> | null = null;
let inFlight: Promise<void> | null = null;

function emit() {
  for (const listener of listeners) {
    listener();
  }
}

async function fetchPendingApprovals(): Promise<void> {
  if (inFlight) return inFlight;
  inFlight = (async () => {
    try {
      const { data } = await api.get("/approvals", {
        params: { status: "pending", per_page: 5 },
      });
      if (activePollers === 0) return;
      const rawItems = Array.isArray(data)
        ? data
        : Array.isArray(data?.items)
          ? data.items
          : [];
      const count =
        typeof data?.total === "number" ? data.total : rawItems.length;
      const items: PendingApprovalItem[] = rawItems.slice(0, 5).map((item: any) => ({
        id: String(item.id ?? ""),
        title: item.title || "Pending Approval",
        priority: item.priority || "normal",
        created_at: item.created_at || "",
      }));
      snapshot = { count, items };
      emit();
    } catch {
      // Silently ignore — user may not have access or network is offline
    } finally {
      inFlight = null;
    }
  })();
  return inFlight;
}

function handleVisibilityChange() {
  if (activePollers > 0 && document.visibilityState === "visible") {
    void fetchPendingApprovals();
  }
}

function startPolling() {
  activePollers += 1;
  if (activePollers === 1) {
    void fetchPendingApprovals();
    pollTimer = setInterval(() => {
      if (document.visibilityState !== "hidden") {
        void fetchPendingApprovals();
      }
    }, POLL_INTERVAL_MS);
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", handleVisibilityChange);
    }
  }
}

function stopPolling() {
  activePollers = Math.max(0, activePollers - 1);
  if (activePollers === 0) {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    if (typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    }
    if (snapshot !== EMPTY_SNAPSHOT) {
      snapshot = EMPTY_SNAPSHOT;
      emit();
    }
  }
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function getSnapshot(): PendingApprovalsSnapshot {
  return snapshot;
}

/**
 * Subscribe to the shared pending-approvals poller.
 * Only polls when ``enabled`` is true (e.g. caller holds an approval role),
 * and deduplicates requests across NotificationBell and HITLBadge.
 */
export function usePendingApprovals(enabled: boolean): PendingApprovalsSnapshot {
  const current = useSyncExternalStore(subscribe, getSnapshot, () => EMPTY_SNAPSHOT);

  useEffect(() => {
    if (!enabled) return;
    startPolling();
    return () => {
      stopPolling();
    };
  }, [enabled]);

  return enabled ? current : EMPTY_SNAPSHOT;
}

/** Reset module-level polling state between unit tests. */
export function resetPendingApprovalsForTest(): void {
  if (pollTimer !== null) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  if (typeof document !== "undefined") {
    document.removeEventListener("visibilitychange", handleVisibilityChange);
  }
  activePollers = 0;
  inFlight = null;
  snapshot = EMPTY_SNAPSHOT;
  emit();
}
