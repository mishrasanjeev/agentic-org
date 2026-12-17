// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockPost = vi.fn();

vi.mock("@/lib/api", () => ({
  default: {
    post: (...args: unknown[]) => mockPost(...args),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  },
  extractApiError: (_err: unknown, fallback: string) => fallback,
}));

import LiveVoiceOrb from "@/components/chat/LiveVoiceOrb";

class FakeWebSocket {
  static OPEN = 1;
  static instances: FakeWebSocket[] = [];
  url: string;
  readyState = FakeWebSocket.OPEN;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
    queueMicrotask(() => {
      this.onopen?.();
    });
  }

  send(payload: string) {
    this.sent.push(payload);
  }

  close() {
    this.readyState = 3;
    this.onclose?.();
  }
}

describe("LiveVoiceOrb", () => {
  beforeEach(() => {
    mockPost.mockReset();
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket);
  });

  it("opens a duplex voice session, displays live captions, handles barge-in, and closes cleanly", async () => {
    mockPost.mockImplementation((url: string) => {
      if (url === "/voice/sessions") {
        return Promise.resolve({
          data: {
            session: { id: "vs-123" },
            ws_url: "/api/v1/ws/voice/session/vs-123",
            webrtc_available: false,
          },
        });
      }
      if (url === "/voice/sessions/vs-123/close") {
        return Promise.resolve({ data: { session: { id: "vs-123", status: "closed" } } });
      }
      return Promise.reject(new Error(`unexpected ${url}`));
    });

    const onClose = vi.fn();
    const onTurnCompleted = vi.fn();

    render(
      <LiveVoiceOrb
        open={true}
        threadId="th-1"
        agentId="ag-1"
        companyId="co-1"
        onClose={onClose}
        onTurnCompleted={onTurnCompleted}
      />,
    );

    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith(
        "/voice/sessions",
        expect.objectContaining({
          agent_id: "ag-1",
          thread_id: "th-1",
          engine_mode: "cascaded_governed",
        }),
      ),
    );

    await waitFor(() => expect(FakeWebSocket.instances.length).toBe(1));
    const ws = FakeWebSocket.instances[0];
    await waitFor(() => expect(ws.onmessage).not.toBeNull());

    act(() => {
      ws.onmessage?.({
        data: JSON.stringify({ type: "session.state", state: "speaking" }),
      });
      ws.onmessage?.({
        data: JSON.stringify({ type: "transcript.final", text: "Check Q3 GST reconciliation" }),
      });
      ws.onmessage?.({
        data: JSON.stringify({ type: "audio.delta", text_segment: "All Q3 invoices are matched." }),
      });
    });

    expect(await screen.findByTestId("live-voice-state-label")).toHaveTextContent("Speaking");
    await waitFor(() => {
      expect(screen.getByTestId("live-voice-captions")).toHaveTextContent("Check Q3 GST reconciliation");
      expect(screen.getByTestId("live-voice-captions")).toHaveTextContent("All Q3 invoices are matched.");
    });

    // Trigger barge-in while speaking
    fireEvent.click(screen.getByTestId("live-voice-barge-in-btn"));
    expect(ws.sent.some((frame) => frame.includes('"barge_in"'))).toBe(true);

    // Send fallback spoken turn
    fireEvent.change(screen.getByTestId("live-voice-text-fallback"), {
      target: { value: "Show pending TDS items" },
    });
    fireEvent.click(screen.getByTestId("live-voice-text-send"));
    expect(ws.sent.some((frame) => frame.includes('"Show pending TDS items"'))).toBe(true);

    act(() => {
      ws.onmessage?.({ data: JSON.stringify({ type: "turn.completed" }) });
    });
    expect(onTurnCompleted).toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("live-voice-close-btn"));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });
});
