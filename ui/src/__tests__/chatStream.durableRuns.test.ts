// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cancelDurableRun,
  extractLastSseId,
  streamDurableRun,
  streamSsePost,
  type ChatStreamEvent,
} from "../lib/chatStream";

function sseStreamFromStrings(chunks: string[], failAfter = false): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  let idx = 0;
  return new ReadableStream<Uint8Array>({
    pull(controller) {
      if (idx < chunks.length) {
        controller.enqueue(encoder.encode(chunks[idx]));
        idx += 1;
        return;
      }
      if (failAfter) {
        controller.error(new Error("transient network drop"));
      } else {
        controller.close();
      }
    },
  });
}

describe("chatStream Wave 4 durable HTTP 202 and Last-Event-ID support", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("extracts the latest SSE id from multi-frame buffers", () => {
    const raw = ": keepalive\n\nid: 1700-1\nevent: run.started\ndata: {}\n\nid: 1700-2\nevent: text.delta\ndata: {}\n\n";
    expect(extractLastSseId(raw)).toBe("1700-2");
  });

  it("transparently follows HTTP 202 Accepted handoff to stream_url", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            run_id: "run-123",
            status: "running",
            status_url: "/api/v1/runs/run-123",
            stream_url: "/api/v1/runs/run-123/stream",
            cancel_url: "/api/v1/runs/run-123/cancel",
          }),
          { status: 202, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          sseStreamFromStrings([
            'id: 1700-1\nevent: run.completed\ndata: {"result":{"output":"done"}}\n\n',
          ]),
          { status: 200, headers: { "Content-Type": "text/event-stream" } },
        ),
      );
    vi.stubGlobal("fetch", fetchMock);

    const events: ChatStreamEvent[] = [];
    await streamSsePost("/agents/ag-1/run", { inputs: { task: "hi" } }, (ev) => events.push(ev));

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][0]).toContain("/api/v1/runs/run-123/stream");
    expect(events.map((e) => e.event)).toEqual(["run.accepted", "run.completed"]);
  });

  it("reconnects with Last-Event-ID after a transient stream drop", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          sseStreamFromStrings(['id: 1700-5\nevent: text.delta\ndata: {"delta":"hel"}\n\n'], true),
          { status: 200, headers: { "Content-Type": "text/event-stream" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          sseStreamFromStrings(['id: 1700-6\nevent: run.completed\ndata: {"status":"completed"}\n\n']),
          { status: 200, headers: { "Content-Type": "text/event-stream" } },
        ),
      );
    vi.stubGlobal("fetch", fetchMock);

    const events: ChatStreamEvent[] = [];
    await streamDurableRun("/api/v1/runs/run-9/stream", (ev) => events.push(ev), { maxReconnects: 2 });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const secondHeaders = fetchMock.mock.calls[1][1].headers as Record<string, string>;
    expect(secondHeaders["Last-Event-ID"]).toBe("1700-5");
    expect(events.map((e) => e.event)).toEqual(["text.delta", "run.completed"]);
  });

  it("posts explicit cancellation via cancelDurableRun", async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(
      new Response(JSON.stringify({ run_id: "run-9", status: "cancelled" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const result = await cancelDurableRun("/api/v1/runs/run-9/cancel");
    expect(result).toEqual({ run_id: "run-9", status: "cancelled" });
    expect(fetchMock.mock.calls[0][1].method).toBe("POST");
  });
});
