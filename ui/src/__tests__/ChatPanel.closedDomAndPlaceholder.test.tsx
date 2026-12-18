// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockGet = vi.fn();
const mockPost = vi.fn();

vi.mock("../lib/api", () => ({
  default: {
    get: (...args: unknown[]) => mockGet(...args),
    post: (...args: unknown[]) => mockPost(...args),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  },
  extractApiError: (_err: unknown, fallback: string) => fallback,
}));

vi.mock("@/lib/websocket", () => ({
  AgenticOrgWS: class {
    subscribe() {
      return () => undefined;
    }
    connect() {
      return undefined;
    }
    disconnect() {
      return undefined;
    }
  },
}));

vi.mock("../contexts/AuthContext", () => ({
  useAuth: () => ({ user: { tenant_id: "tenant-a", user_id: "user-1", role: "admin" } }),
}));

import ChatPanel from "@/components/ChatPanel";

beforeEach(() => {
  mockGet.mockReset();
  mockPost.mockReset();
  mockGet.mockResolvedValue({ data: [] });
  mockPost.mockResolvedValue({
    data: {
      answer: "Done",
      agent: "TDS Compliance Agent",
      confidence: 0.95,
      domain: "finance",
    },
  });
});

describe("ChatPanel closed DOM hygiene and composer contract", () => {
  it("renders no textarea, file input, or dialog when closed so sibling pages have strict single locators", () => {
    const { container } = render(
      <div>
        <textarea placeholder="{}" />
        <input type="file" aria-label="Browse Files" />
        <ChatPanel open={false} onClose={() => undefined} />
      </div>,
    );

    expect(container.querySelectorAll("textarea")).toHaveLength(1);
    expect(container.querySelectorAll('input[type="file"]')).toHaveLength(1);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("exposes the Type a message... placeholder when open and preserves turns across close/reopen", async () => {
    const { rerender } = render(
      <ChatPanel open={true} onClose={() => undefined} agentId="agent-tds" agentName="TDS Compliance Agent" />,
    );

    const dialog = screen.getByRole("dialog", { name: "Chat with TDS Compliance Agent" });
    const input = screen.getByPlaceholderText("Type a message...");
    expect(dialog).toContainElement(input);

    fireEvent.change(input, { target: { value: "Calculate TDS under Section 194C" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(await screen.findByText("Done")).toBeInTheDocument();

    // Closing removes drawer DOM controls while keeping the ChatPanel instance mounted.
    rerender(
      <ChatPanel open={false} onClose={() => undefined} agentId="agent-tds" agentName="TDS Compliance Agent" />,
    );
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(document.querySelectorAll("textarea")).toHaveLength(0);

    // Reopening retains the conversation state already rendered in this session.
    rerender(
      <ChatPanel open={true} onClose={() => undefined} agentId="agent-tds" agentName="TDS Compliance Agent" />,
    );
    expect(screen.getByText("Done")).toBeInTheDocument();
  });
});
