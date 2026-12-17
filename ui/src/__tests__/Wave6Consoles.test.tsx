// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import MemoryConsolePage from "@/pages/MemoryConsolePage";
import SpendOperationsPage from "@/pages/SpendOperationsPage";

const mockGet = vi.fn();
const mockPost = vi.fn();
const mockDelete = vi.fn();

vi.mock("@/lib/api", () => ({
  default: {
    get: (...args: unknown[]) => mockGet(...args),
    post: (...args: unknown[]) => mockPost(...args),
    delete: (...args: unknown[]) => mockDelete(...args),
  },
  extractApiError: (_err: unknown, fallback: string) => fallback,
}));

describe("Wave 6 Memory & Spend Consoles", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("recalls, stores, and erases subject memories in MemoryConsolePage", async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === "/memory/policy") {
        return Promise.resolve({ data: { enabled: true, kinds: ["fact", "preference"] } });
      }
      return Promise.resolve({
        data: {
          subject: "user:default",
          entries: [
            {
              id: "m1",
              subject: "user:default",
              kind: "fact",
              content: "Preferred currency: INR",
              importance: 4,
              source: "api",
              provenance: "user_direct",
              retention_days: 365,
              recall_count: 2,
            },
          ],
        },
      });
    });
    mockPost.mockResolvedValue({ data: { id: "m2" } });
    mockDelete.mockResolvedValue({ data: { erased: 1 } });

    render(<MemoryConsolePage />);

    fireEvent.click(screen.getByRole("button", { name: /^Recall$/i }));
    expect(await screen.findByText("Preferred currency: INR")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Memory content"), { target: { value: "Settlement cycle: T+1" } });
    fireEvent.click(screen.getByRole("button", { name: /Store Memory/i }));
    await waitFor(() => expect(mockPost).toHaveBeenCalledWith("/memory", expect.objectContaining({ content: "Settlement cycle: T+1" })));

    fireEvent.click(screen.getByRole("button", { name: /Erase all memories for subject/i }));
    await waitFor(() => expect(mockDelete).toHaveBeenCalledWith("/memory", { params: { subject: "user:default" } }));
  });

  it("renders spend coverage and rollups in SpendOperationsPage", async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === "/spend/status") return Promise.resolve({ data: { enabled: true } });
      if (url === "/spend/coverage") return Promise.resolve({ data: { attributed_share: 0.964 } });
      return Promise.resolve({
        data: {
          items: [{ model: "gemini-3.8-flash", provider: "gemini", usage_count: 42, total_cost_usd: "1.28" }],
        },
      });
    });

    render(<SpendOperationsPage />);
    expect(await screen.findByText("96.4%")).toBeInTheDocument();
    expect(await screen.findByText("gemini-3.8-flash")).toBeInTheDocument();
  });
});
