// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { ReadAloudButton, VoiceComposerControls } from "@/components/chat/VoiceControls";

const { postMock } = vi.hoisted(() => ({
  postMock: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  default: {
    post: postMock,
  },
  extractApiError: (_err: unknown, fallback: string) => fallback,
}));

class FakeMediaRecorder {
  public state: "inactive" | "recording" = "inactive";
  public mimeType = "audio/webm";
  public ondataavailable: ((ev: { data: Blob }) => void) | null = null;
  public onstop: (() => void) | null = null;

  static isTypeSupported(mime: string): boolean {
    return mime.includes("webm");
  }

  start(): void {
    this.state = "recording";
  }

  stop(): void {
    this.state = "inactive";
    this.ondataavailable?.({ data: new Blob(["opus-bytes"], { type: "audio/webm" }) });
    this.onstop?.();
  }
}

describe("VoiceControls (Wave 3 Dictation, Voice Notes & Read Aloud)", () => {
  beforeEach(() => {
    postMock.mockReset();
    vi.stubGlobal("MediaRecorder", FakeMediaRecorder);
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: {
        getUserMedia: vi.fn().mockResolvedValue({
          getTracks: () => [{ stop: vi.fn() }],
        }),
      },
    });
    vi.stubGlobal(
      "Audio",
      class {
        public src = "";
        public onended: (() => void) | null = null;
        public onerror: (() => void) | null = null;
        public pause = vi.fn();
        public play = vi.fn().mockResolvedValue(undefined);
        constructor(url?: string) {
          this.src = url || "";
        }
      },
    );
    URL.createObjectURL = vi.fn(() => "blob:http://localhost/synth-audio");
    URL.revokeObjectURL = vi.fn();
  });

  it("records dictation audio via MediaRecorder and emits transcribed text", async () => {
    postMock.mockResolvedValueOnce({
      data: {
        transcript: {
          text: "Reconcile March GSTR-2B invoices",
          language: "en-IN",
          engine: "sarvam",
        },
        asset: null,
      },
    });

    const onDictation = vi.fn();
    const onVoiceNote = vi.fn();

    render(
      <VoiceComposerControls
        onDictationTranscript={onDictation}
        onVoiceNoteCreated={onVoiceNote}
      />,
    );

    fireEvent.click(screen.getByTestId("voice-dictate-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("voice-recording-pill")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Finish recording" }));

    await waitFor(() => {
      expect(onDictation).toHaveBeenCalledWith("Reconcile March GSTR-2B invoices");
    });
    expect(postMock).toHaveBeenCalledTimes(1);
    expect(postMock.mock.calls[0][0]).toBe("/voice/transcribe");
  });

  it("records a voice note with store_in_vault=true and emits attachment + transcript", async () => {
    postMock.mockResolvedValueOnce({
      data: {
        transcript: {
          text: "कृपया इस भुगतान को जांचें",
          language: "hi-IN",
          engine: "sarvam",
        },
        asset: {
          id: "11111111-2222-3333-4444-555555555555",
          filename: "voice-note.webm",
          mime_type: "audio/webm",
          modality: "audio",
          size_bytes: 4096,
          content_url: "/api/v1/media/11111111-2222-3333-4444-555555555555/content",
        },
      },
    });

    const onDictation = vi.fn();
    const onVoiceNote = vi.fn();

    render(
      <VoiceComposerControls
        onDictationTranscript={onDictation}
        onVoiceNoteCreated={onVoiceNote}
      />,
    );

    fireEvent.click(screen.getByTestId("voice-note-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("voice-recording-pill")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Finish recording" }));

    await waitFor(() => {
      expect(onVoiceNote).toHaveBeenCalledTimes(1);
    });
    expect(onVoiceNote.mock.calls[0][0].asset_id).toBe("11111111-2222-3333-4444-555555555555");
    expect(onVoiceNote.mock.calls[0][1]).toBe("कृपया इस भुगतान को जांचें");
  });

  it("synthesizes and plays streaming TTS audio when ReadAloudButton is clicked", async () => {
    postMock.mockResolvedValueOnce({
      data: new Blob(["mp3-audio"], { type: "audio/mpeg" }),
    });

    render(<ReadAloudButton text="Invoice batch reconciled cleanly." />);

    const btn = screen.getByTestId("read-aloud-btn");
    expect(btn).toHaveTextContent("Read aloud");

    fireEvent.click(btn);

    await waitFor(() => {
      expect(btn).toHaveTextContent("Stop audio");
    });
    expect(postMock).toHaveBeenCalledWith(
      "/voice/synthesize:stream",
      expect.objectContaining({
        text: "Invoice batch reconciled cleanly.",
        response_mode: "audio",
      }),
      expect.objectContaining({ responseType: "blob" }),
    );

    fireEvent.click(btn);
    await waitFor(() => {
      expect(btn).toHaveTextContent("Read aloud");
    });
  });
});
