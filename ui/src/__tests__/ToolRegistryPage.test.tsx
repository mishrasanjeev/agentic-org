// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import ToolRegistryPage from "@/pages/ToolRegistryPage";

const mockGet = vi.fn();
const mockPut = vi.fn();
const mockPost = vi.fn();

vi.mock("@/lib/api", () => ({
  default: {
    get: (...args: unknown[]) => mockGet(...args),
    put: (...args: unknown[]) => mockPut(...args),
    post: (...args: unknown[]) => mockPost(...args),
  },
  extractApiError: (_err: unknown, fallback: string) => fallback,
}));

describe("ToolRegistryPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGet.mockResolvedValue({
      data: {
        registrations: [
          {
            id: "reg-1",
            name: "custom_http:lookup_order",
            description: "Look up merchant order details",
            input_schema: { type: "object", properties: { order_id: { type: "string" } } },
            risk: "read",
            timeout_seconds: 30,
            max_output_bytes: 65536,
            untrusted_output: true,
            enabled: true,
          },
        ],
        total: 1,
        registration_required: true,
        risks: ["read", "write", "destructive"],
      },
    });
  });

  it("renders registered tools and runs governed test invocation", async () => {
    mockPost.mockResolvedValueOnce({
      data: { ok: true, result: { status_code: 200, data: { status: "shipped" } } },
    });

    render(<ToolRegistryPage />);

    expect(await screen.findByText("custom_http:lookup_order")).toBeInTheDocument();
    expect(screen.getByText(/Strict schema enforcement/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Test Tool/i }));
    fireEvent.click(screen.getByRole("button", { name: /Run Governed Invocation/i }));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/tools/registry-http/custom_http%3Alookup_order/invoke",
        { params: { order_id: "ORD-1001" } },
      );
    });
    expect(await screen.findByLabelText("Test invocation output")).toHaveTextContent("shipped");
  });

  it("submits custom HTTPS webhook tool registration", async () => {
    mockPut.mockResolvedValueOnce({ data: { id: "reg-2", name: "custom_http:lookup_order" } });

    render(<ToolRegistryPage />);
    await screen.findByText("custom_http:lookup_order");

    fireEvent.click(screen.getByRole("button", { name: /Register Custom HTTPS Tool/i }));
    fireEvent.click(screen.getByRole("button", { name: /Save Custom HTTPS Tool/i }));

    await waitFor(() => {
      expect(mockPut).toHaveBeenCalledTimes(1);
    });
    expect(await screen.findByRole("status")).toHaveTextContent("Saved custom HTTPS tool");
  });

  it("imports OpenAPI 3.1 operations", async () => {
    mockPost.mockResolvedValueOnce({ data: { imported_count: 1, imported: [{ name: "custom_http:lookup_order" }] } });

    render(<ToolRegistryPage />);
    await screen.findByText("custom_http:lookup_order");

    fireEvent.click(screen.getByRole("button", { name: /Import OpenAPI 3.1/i }));
    fireEvent.click(screen.getByRole("button", { name: /Import OpenAPI Operations/i }));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/tools/registry-openapi/import",
        expect.objectContaining({ name_prefix: "custom_http" }),
      );
    });
    expect(await screen.findByRole("status")).toHaveTextContent("Imported 1 OpenAPI tool operation(s)");
  });
});
