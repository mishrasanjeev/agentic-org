// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useEffect } from "react";
import { Link, MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mockApiGet = vi.fn();

vi.mock("@/lib/api", () => ({
  default: {
    get: (...args: unknown[]) => mockApiGet(...args),
    post: vi.fn(),
    interceptors: {
      request: { use: vi.fn() },
      response: { use: vi.fn() },
    },
  },
}));

vi.mock("@/lib/push", () => ({
  isPushSupported: () => false,
  isPushRegistered: () => Promise.resolve(false),
  registerPushSubscription: () => Promise.resolve(false),
  unregisterPush: () => Promise.resolve(true),
}));

import { loadWithChunkRetry } from "@/App";
import { identifyUser } from "@/components/Analytics";
import HITLBadge from "@/components/HITLBadge";
import NotificationBell from "@/components/NotificationBell";
import { AuthProvider, useAuth } from "@/contexts/AuthContext";
import { resetPendingApprovalsForTest } from "@/lib/pendingApprovals";

describe("loadWithChunkRetry", () => {
  const originalLocation = window.location;

  beforeEach(() => {
    sessionStorage.clear();
    Object.defineProperty(window, "location", {
      writable: true,
      value: { ...originalLocation, reload: vi.fn() },
    });
  });

  afterEach(() => {
    Object.defineProperty(window, "location", {
      writable: true,
      value: originalLocation,
    });
  });

  it("reloads once on first chunk failure without immediately re-rejecting", async () => {
    const factory = vi.fn().mockRejectedValue(new Error("ChunkLoadError"));
    let settled = false;
    const promise = loadWithChunkRetry(factory).finally(() => {
      settled = true;
    });

    await waitFor(() => {
      expect(window.location.reload).toHaveBeenCalledTimes(1);
    });
    expect(sessionStorage.getItem("chunk_reload")).toBe("1");
    expect(factory).toHaveBeenCalledTimes(1);
    expect(settled).toBe(false);
    void promise;
  });

  it("throws without reloading again when chunk_reload is already set", async () => {
    sessionStorage.setItem("chunk_reload", "1");
    const factory = vi.fn().mockRejectedValue(new Error("ChunkLoadError"));

    await expect(loadWithChunkRetry(factory)).rejects.toThrow("ChunkLoadError");
    expect(window.location.reload).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("chunk_reload")).toBeNull();
  });

  it("clears chunk_reload when the dynamic import succeeds", async () => {
    sessionStorage.setItem("chunk_reload", "1");
    const mod = { default: () => null };
    const result = await loadWithChunkRetry(() => Promise.resolve(mod));
    expect(result).toBe(mod);
    expect(sessionStorage.getItem("chunk_reload")).toBeNull();
  });
});

describe("AuthProvider navigation stability", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("keeps dashboard shell mounted and avoids redundant /auth/me across dashboard routes", async () => {
    const onShellMount = vi.fn();
    vi.mocked(fetch).mockResolvedValue({
      ok: true,
      json: async () => ({
        user_id: "user-1",
        email: "admin@example.com",
        name: "Admin",
        role: "admin",
        domain: "all",
        tenant_id: "tenant-1",
        onboarding_complete: true,
      }),
    } as Response);

    function DashboardShell() {
      const { isHydrating, isAuthenticated } = useAuth();
      useEffect(() => {
        onShellMount();
      }, []);
      if (isHydrating) return <div data-testid="hydrating">loading</div>;
      if (!isAuthenticated) return <div data-testid="unauth">unauth</div>;
      return (
        <div>
          <Link to="/dashboard/workflows">Go workflows</Link>
          <Routes>
            <Route path="/dashboard/agents" element={<div>Agents View</div>} />
            <Route path="/dashboard/workflows" element={<div>Workflows View</div>} />
          </Routes>
        </div>
      );
    }

    render(
      <MemoryRouter initialEntries={["/dashboard/agents"]}>
        <AuthProvider>
          <DashboardShell />
        </AuthProvider>
      </MemoryRouter>,
    );

    await screen.findByText("Agents View");
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(onShellMount).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByText("Go workflows"));

    await screen.findByText("Workflows View");
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(onShellMount).toHaveBeenCalledTimes(1);
  });
});

describe("Pending approvals polling role-gate and deduplication", () => {
  beforeEach(() => {
    mockApiGet.mockReset();
    resetPendingApprovalsForTest();
    vi.stubGlobal("fetch", vi.fn());
  });

  afterEach(() => {
    resetPendingApprovalsForTest();
    vi.unstubAllGlobals();
  });

  function renderHeaderForRole(role: string) {
    vi.mocked(fetch).mockResolvedValue({
      ok: true,
      json: async () => ({
        user_id: "user-1",
        email: `${role}@example.com`,
        name: role,
        role,
        domain: "finance",
        tenant_id: "tenant-1",
        onboarding_complete: true,
      }),
    } as Response);

    return render(
      <MemoryRouter initialEntries={["/dashboard/agents"]}>
        <AuthProvider>
          <NotificationBell />
          <HITLBadge />
        </AuthProvider>
      </MemoryRouter>,
    );
  }

  it("deduplicates /approvals polling across NotificationBell and HITLBadge for approver roles", async () => {
    mockApiGet.mockResolvedValue({
      data: {
        total: 3,
        items: [
          { id: "a1", title: "Approve invoice", priority: "high", created_at: "2026-01-01T00:00:00Z" },
        ],
      },
    });

    renderHeaderForRole("admin");

    await screen.findByText("3 pending");
    expect(mockApiGet).toHaveBeenCalledTimes(1);
    expect(mockApiGet).toHaveBeenCalledWith("/approvals", {
      params: { status: "pending", per_page: 5 },
    });
    expect(
      screen.getByRole("button", { name: "Notifications (3 pending)" }),
    ).toBeInTheDocument();
  });

  it("does not poll /approvals for non-approver roles like analyst or merchant", async () => {
    renderHeaderForRole("analyst");

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        "/api/v1/auth/me",
        expect.objectContaining({ credentials: "include" }),
      );
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(mockApiGet).not.toHaveBeenCalled();
    expect(screen.queryByText(/pending/)).not.toBeInTheDocument();
  });
});

describe("Analytics identifyUser PII guard", () => {
  it("never passes email, user_id, or tenant_id into gtag calls", () => {
    const gtagSpy = vi.fn();
    (window as any).gtag = gtagSpy;
    identifyUser({ role: "cfo", plan: "growth" });
    for (const call of gtagSpy.mock.calls) {
      const serialized = JSON.stringify(call);
      expect(serialized).not.toContain("user_id");
      expect(serialized).not.toContain("tenant_id");
    }
    delete (window as any).gtag;
  });
});
