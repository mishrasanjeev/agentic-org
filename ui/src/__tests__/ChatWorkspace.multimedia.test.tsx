// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { mockGet, mockPost, mockPatch, mockDelete } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockPatch: vi.fn(),
  mockDelete: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  default: {
    get: (...args: unknown[]) => mockGet(...args),
    post: (...args: unknown[]) => mockPost(...args),
    patch: (...args: unknown[]) => mockPatch(...args),
    delete: (...args: unknown[]) => mockDelete(...args),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  },
  extractApiError: (_err: unknown, fallback: string) => fallback,
}));

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({
    user: {
      user_id: "u-admin",
      tenant_id: "t-1",
      email: "admin@acme.example",
      name: "Admin",
      role: "admin",
    },
    isAuthenticated: true,
  }),
}));

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (_key: string, fallback?: string) => fallback ?? _key,
    i18n: { language: "en", changeLanguage: vi.fn(), on: vi.fn(), off: vi.fn() },
  }),
}));

import { parseSseFrames } from "@/lib/chatStream";
import {
  CitationPills,
  CitationPreviewDrawer,
  HitlInlineCard,
  SafeMarkdown,
  ToolCallsAccordion,
} from "@/components/chat/ChatRichContent";
import ChatWorkspace from "@/pages/ChatWorkspace";

describe("Wave 2 SSE Parser & Safe Multimodal Rich Renderers", () => {
  it("parses multi-event SSE buffers and preserves trailing partial frames", () => {
    const chunk =
      'id: 1\nevent: run.started\ndata: {"seq":1,"event":"run.started","data":{"thread_id":"t1"}}\n\n' +
      'id: 2\nevent: text.delta\ndata: {"seq":2,"event":"text.delta","data":{"delta":"Hello **world**"}}\n\n' +
      "id: 3\nevent: text.del";

    const { frames, remainder } = parseSseFrames(chunk);
    expect(frames).toHaveLength(2);
    expect(frames[0].event).toBe("run.started");
    expect(frames[1].data.delta).toBe("Hello **world**");
    expect(remainder).toBe("id: 3\nevent: text.del");
  });

  it("renders GFM tables, code blocks, and strips unsafe javascript: links without dangerouslySetInnerHTML", () => {
    const md = [
      "### Variance Report",
      "| Vendor | Delta |",
      "| --- | --- |",
      "| Demo Metals | INR 0 |",
      "",
      "Check [Safe Portal](https://merchant.example/inv) and [Bad](javascript:alert(1)).",
      "```sql\nSELECT * FROM ledger;\n```",
    ].join("\n");

    render(<SafeMarkdown text={md} />);
    expect(screen.getByText("Variance Report")).toBeInTheDocument();
    expect(screen.getByText("Demo Metals")).toBeInTheDocument();
    expect(screen.getByText("SELECT * FROM ledger;")).toBeInTheDocument();

    const safeLink = screen.getByRole("link", { name: "Safe Portal" });
    expect(safeLink).toHaveAttribute("href", "https://merchant.example/inv");
    expect(screen.queryByRole("link", { name: "Bad" })).toBeNull();
    expect(screen.getByText(/Bad/)).toBeInTheDocument();
  });

  it("expands ToolCallsAccordion, opens CitationPreviewDrawer, and submits inline HITL approval", async () => {
    mockPost.mockResolvedValueOnce({ data: { status: "approved" } });
    let selectedCit: any = null;

    const { rerender } = render(
      <div>
        <ToolCallsAccordion
          toolCalls={[{ tool_name: "zoho_books_get_invoices", connector: "zoho_books", status: "success", latency_ms: 84 }]}
        />
        <CitationPills
          citations={[{ id: "c-1", title: "GSTR-2B Filing.pdf", excerpt: "Matched ITC INR 1,24,000", page: 4, score: 0.96 }]}
          onSelect={(c) => {
            selectedCit = c;
          }}
        />
        <HitlInlineCard trigger="high_value_tds" hitlItemId="hitl-99" canDecide />
      </div>,
    );

    fireEvent.click(screen.getByRole("button", { name: /1 tool invocation/i }));
    expect(screen.getByText("zoho_books_get_invoices")).toBeInTheDocument();
    expect(screen.getByText("84ms")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /GSTR-2B Filing\.pdf/i }));
    expect(selectedCit?.title).toBe("GSTR-2B Filing.pdf");

    rerender(<CitationPreviewDrawer citation={selectedCit} onClose={() => undefined} />);
    expect(screen.getByText("Matched ITC INR 1,24,000")).toBeInTheDocument();

    rerender(<HitlInlineCard trigger="high_value_tds" hitlItemId="hitl-99" canDecide />);
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/approvals/hitl-99/decide",
        expect.objectContaining({ decision: "approve" }),
      );
    });
    expect(await screen.findByText(/Decision recorded: approved/i)).toBeInTheDocument();
  });
});

describe("ChatWorkspace Multimedia Upload & Live SSE Streaming", () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockPost.mockReset();
    mockPatch.mockReset();
    mockDelete.mockReset();

    mockGet.mockImplementation((url: string) => {
      if (url.startsWith("/agents")) {
        return Promise.resolve({
          data: {
            items: [{ id: "ag-1", name: "AP Processor", employee_name: "Priya (AP)", domain: "finance", agent_type: "ap_processor" }],
          },
        });
      }
      if (url.startsWith("/chat/threads")) {
        return Promise.resolve({ data: { items: [], total: 0 } });
      }
      return Promise.resolve({ data: {} });
    });
  });

  it("uploads an attachment to MediaVault, creates a thread, and streams SSE tokens + citations", async () => {
    mockPost.mockImplementation((url: string) => {
      if (url === "/media/uploads") {
        return Promise.resolve({
          data: {
            id: "asset-123",
            filename: "sample_invoice.pdf",
            mime_type: "application/pdf",
            modality: "document",
            size_bytes: 12800,
            content_url: "/api/v1/media/asset-123/content",
          },
        });
      }
      if (url === "/chat/threads") {
        return Promise.resolve({
          data: {
            id: "thread-777",
            title: "Verify invoice",
            pinned: false,
            last_message_at: new Date().toISOString(),
            created_at: new Date().toISOString(),
          },
        });
      }
      return Promise.resolve({ data: {} });
    });

    const sseBody =
      'id: 1\nevent: run.started\ndata: {"seq":1,"event":"run.started","data":{"thread_id":"thread-777"}}\n\n' +
      'id: 2\nevent: text.delta\ndata: {"seq":2,"event":"text.delta","data":{"delta":"Invoice **INV-2026** verified."}}\n\n' +
      'id: 3\nevent: citation.added\ndata: {"seq":3,"event":"citation.added","data":{"id":"cit-1","title":"sample_invoice.pdf","excerpt":"Total INR 7,82,000","page":1}}\n\n' +
      'id: 4\nevent: run.completed\ndata: {"seq":4,"event":"run.completed","data":{"answer":"Invoice **INV-2026** verified.","agent":"Priya (AP)","domain":"finance","confidence":0.95,"citations":[{"id":"cit-1","title":"sample_invoice.pdf","excerpt":"Total INR 7,82,000","page":1}]}}\n\n';

    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(sseBody, {
        status: 200,
        headers: { "Content-Type": "text/event-stream" },
      }),
    );

    render(
      <MemoryRouter initialEntries={["/dashboard/chat"]}>
        <ChatWorkspace />
      </MemoryRouter>,
    );

    const fileInput = screen.getByTestId("chat-workspace-file-input");
    const samplePdf = new File(["%PDF-1.7 fake"], "sample_invoice.pdf", { type: "application/pdf" });
    fireEvent.change(fileInput, { target: { files: [samplePdf] } });

    expect(await screen.findByText("sample_invoice.pdf")).toBeInTheDocument();

    const composer = screen.getByPlaceholderText(/Message an agent/i);
    fireEvent.change(composer, { target: { value: "Verify this invoice" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(await screen.findByText("INV-2026")).toBeInTheDocument();
    expect(screen.getByText("Priya (AP)")).toBeInTheDocument();
    expect(screen.getByText("95% confidence")).toBeInTheDocument();

    fetchSpy.mockRestore();
  });
});
