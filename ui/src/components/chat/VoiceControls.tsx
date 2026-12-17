// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { useEffect, useRef, useState } from "react";
import api, { extractApiError } from "@/lib/api";
import type { ChatAttachmentItem } from "@/lib/chatStream";

export interface VoiceComposerControlsProps {
  onDictationTranscript: (text: string) => void;
  onVoiceNoteCreated: (attachment: ChatAttachmentItem, transcript: string) => void;
  onError?: (message: string) => void;
  language?: string;
  companyId?: string;
  threadId?: string | null;
  disabled?: boolean;
  compact?: boolean;
}

function pickRecorderMimeType(): string {
  if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") {
    return "";
  }
  const candidates = [
    "audio/webm;codecs=opus",
    "audio/webm",
    "audio/ogg;codecs=opus",
    "audio/mp4",
    "audio/wav",
  ];
  for (const mime of candidates) {
    if (MediaRecorder.isTypeSupported(mime)) {
      return mime;
    }
  }
  return "";
}

function extensionForMime(mime: string): string {
  const clean = mime.toLowerCase();
  if (clean.includes("wav")) return "wav";
  if (clean.includes("ogg")) return "ogg";
  if (clean.includes("mp4") || clean.includes("m4a")) return "m4a";
  if (clean.includes("mpeg") || clean.includes("mp3")) return "mp3";
  return "webm";
}

function formatDuration(seconds: number): string {
  const mins = Math.floor(seconds / 60);
  const secs = seconds % 60;
  return `${mins}:${secs.toString().padStart(2, "0")}`;
}

export function VoiceComposerControls({
  onDictationTranscript,
  onVoiceNoteCreated,
  onError,
  language = "auto_detect",
  companyId,
  threadId,
  disabled = false,
  compact = false,
}: VoiceComposerControlsProps) {
  const [recordingMode, setRecordingMode] = useState<"dictate" | "voice_note" | null>(null);
  const [processing, setProcessing] = useState(false);
  const [elapsedSeconds, setElapsedSeconds] = useState(0);

  const recorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const cancelledRef = useRef(false);
  const timerRef = useRef<number | null>(null);
  const modeRef = useRef<"dictate" | "voice_note" | null>(null);

  const cleanupMedia = () => {
    if (timerRef.current !== null) {
      window.clearInterval(timerRef.current);
      timerRef.current = null;
    }
    if (streamRef.current) {
      for (const track of streamRef.current.getTracks()) {
        track.stop();
      }
      streamRef.current = null;
    }
    recorderRef.current = null;
  };

  useEffect(() => {
    return () => {
      cancelledRef.current = true;
      if (recorderRef.current && recorderRef.current.state !== "inactive") {
        try {
          recorderRef.current.stop();
        } catch {
          // Ignore unmount stop errors
        }
      }
      cleanupMedia();
    };
  }, []);

  const submitRecordedAudio = async (blob: Blob, mode: "dictate" | "voice_note") => {
    setProcessing(true);
    try {
      const mimeType = blob.type || "audio/webm";
      const ext = extensionForMime(mimeType);
      const file = new File([blob], `voice-${Date.now()}.${ext}`, { type: mimeType });
      const form = new FormData();
      form.append("file", file);
      form.append("language", language || "auto_detect");
      form.append("store_in_vault", mode === "voice_note" ? "true" : "false");
      if (companyId) form.append("company_id", companyId);
      if (threadId) form.append("thread_id", threadId);

      const { data } = await api.post("/voice/transcribe", form);
      const transcriptText = String(data?.transcript?.text || "").trim();

      if (mode === "voice_note" && data?.asset) {
        const asset = data.asset as Record<string, unknown>;
        const item: ChatAttachmentItem = {
          asset_id: String(asset.id),
          filename: String(asset.filename || file.name),
          mime_type: String(asset.mime_type || mimeType),
          modality: String(asset.modality || "audio"),
          size_bytes: Number(asset.size_bytes ?? file.size),
          content_url: String(asset.content_url || `/api/v1/media/${String(asset.id)}/content`),
          metadata:
            typeof asset.metadata === "object" && asset.metadata !== null
              ? (asset.metadata as Record<string, unknown>)
              : undefined,
        };
        onVoiceNoteCreated(item, transcriptText);
      } else if (transcriptText) {
        onDictationTranscript(transcriptText);
      } else {
        onError?.("No speech was detected in the recording.");
      }
    } catch (err) {
      onError?.(extractApiError(err, "Voice transcription failed."));
    } finally {
      setProcessing(false);
    }
  };

  const startRecording = async (mode: "dictate" | "voice_note") => {
    if (disabled || processing || recordingMode !== null) return;
    if (
      typeof navigator === "undefined" ||
      !navigator.mediaDevices ||
      typeof navigator.mediaDevices.getUserMedia !== "function" ||
      typeof MediaRecorder === "undefined"
    ) {
      onError?.("Microphone recording is not supported in this browser.");
      return;
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      streamRef.current = stream;
      chunksRef.current = [];
      cancelledRef.current = false;
      modeRef.current = mode;

      const preferredMime = pickRecorderMimeType();
      const recorder = preferredMime
        ? new MediaRecorder(stream, { mimeType: preferredMime })
        : new MediaRecorder(stream);
      recorderRef.current = recorder;

      recorder.ondataavailable = (ev: BlobEvent) => {
        if (ev.data && ev.data.size > 0) {
          chunksRef.current.push(ev.data);
        }
      };

      recorder.onstop = () => {
        const activeMode = modeRef.current;
        const wasCancelled = cancelledRef.current;
        const collected = [...chunksRef.current];
        const finalMime = recorder.mimeType || preferredMime || "audio/webm";
        chunksRef.current = [];
        setRecordingMode(null);
        setElapsedSeconds(0);
        cleanupMedia();

        if (!wasCancelled && activeMode && collected.length > 0) {
          const blob = new Blob(collected, { type: finalMime });
          if (blob.size > 0) {
            void submitRecordedAudio(blob, activeMode);
          }
        }
      };

      recorder.start(250);
      setRecordingMode(mode);
      setElapsedSeconds(0);
      timerRef.current = window.setInterval(() => {
        setElapsedSeconds((prev) => prev + 1);
      }, 1000);
    } catch (err) {
      cleanupMedia();
      const msg =
        err instanceof Error && err.name === "NotAllowedError"
          ? "Microphone permission was denied."
          : "Could not access microphone.";
      onError?.(msg);
    }
  };

  const stopRecording = (cancel: boolean) => {
    cancelledRef.current = cancel;
    if (recorderRef.current && recorderRef.current.state !== "inactive") {
      recorderRef.current.stop();
    } else {
      setRecordingMode(null);
      setElapsedSeconds(0);
      cleanupMedia();
    }
  };

  const sizeClass = compact ? "h-10 min-w-[40px] px-2.5 text-xs" : "min-h-[44px] min-w-[44px] px-2.5 text-xs";

  if (recordingMode !== null) {
    return (
      <div
        data-testid="voice-recording-pill"
        className="inline-flex items-center gap-2 rounded-lg border border-teal-500/50 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-100"
      >
        <span className="inline-flex items-center gap-1" aria-hidden="true">
          <span className="h-2.5 w-1 rounded-full bg-rose-500 animate-pulse" />
          <span className="h-3.5 w-1 rounded-full bg-teal-400 animate-pulse" />
          <span className="h-2 w-1 rounded-full bg-teal-300 animate-pulse" />
        </span>
        <span className="font-mono text-[11px] text-teal-300">{formatDuration(elapsedSeconds)}</span>
        <button
          type="button"
          onClick={() => stopRecording(false)}
          aria-label="Finish recording"
          className="min-h-[32px] rounded bg-teal-600 px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-teal-500 transition-colors"
        >
          {recordingMode === "voice_note" ? "Attach" : "Transcribe"}
        </button>
        <button
          type="button"
          onClick={() => stopRecording(true)}
          aria-label="Cancel recording"
          className="min-h-[32px] rounded border border-slate-700 bg-slate-900 px-2 py-1 text-[11px] text-slate-300 hover:bg-slate-800 transition-colors"
        >
          Cancel
        </button>
      </div>
    );
  }

  return (
    <div className="inline-flex shrink-0 items-center gap-1.5">
      <button
        type="button"
        onClick={() => void startRecording("dictate")}
        disabled={disabled || processing}
        aria-label="Dictate message"
        title="Dictate speech into message box"
        data-testid="voice-dictate-btn"
        className={`inline-flex shrink-0 items-center justify-center rounded-lg border border-slate-700 bg-slate-950 font-medium text-slate-200 hover:border-teal-500/60 hover:bg-slate-800 disabled:opacity-50 transition-colors ${sizeClass}`}
      >
        {processing ? "STT…" : "Mic"}
      </button>
      {!compact && (
        <button
          type="button"
          onClick={() => void startRecording("voice_note")}
          disabled={disabled || processing}
          aria-label="Record voice note"
          title="Record encrypted voice note attachment"
          data-testid="voice-note-btn"
          className={`hidden sm:inline-flex shrink-0 items-center justify-center rounded-lg border border-slate-700 bg-slate-950 font-medium text-slate-300 hover:border-teal-500/60 hover:bg-slate-800 disabled:opacity-50 transition-colors ${sizeClass}`}
        >
          Note
        </button>
      )}
    </div>
  );
}

export interface ReadAloudButtonProps {
  text: string;
  language?: string;
  onError?: (message: string) => void;
}

export function ReadAloudButton({ text, language = "en-IN", onError }: ReadAloudButtonProps) {
  const [state, setState] = useState<"idle" | "loading" | "playing">("idle");
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const objectUrlRef = useRef<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  const stopPlayback = () => {
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current.src = "";
      audioRef.current = null;
    }
    if (objectUrlRef.current) {
      URL.revokeObjectURL(objectUrlRef.current);
      objectUrlRef.current = null;
    }
    setState("idle");
  };

  useEffect(() => {
    return () => {
      if (abortRef.current) abortRef.current.abort();
      if (audioRef.current) {
        audioRef.current.pause();
        audioRef.current.src = "";
      }
      if (objectUrlRef.current) {
        URL.revokeObjectURL(objectUrlRef.current);
      }
    };
  }, []);

  const handleToggle = async () => {
    if (state === "loading" || state === "playing") {
      stopPlayback();
      return;
    }
    const trimmed = text.trim();
    if (!trimmed) return;

    const controller = new AbortController();
    abortRef.current = controller;
    setState("loading");

    try {
      const response = await api.post(
        "/voice/synthesize:stream",
        {
          text: trimmed.slice(0, 4000),
          language,
          response_mode: "audio",
        },
        {
          responseType: "blob",
          signal: controller.signal,
        },
      );
      const blob: Blob =
        response.data instanceof Blob
          ? response.data
          : new Blob([response.data], { type: "audio/mpeg" });
      const url = URL.createObjectURL(blob);
      objectUrlRef.current = url;

      const audio = new Audio(url);
      audioRef.current = audio;
      audio.onended = () => {
        stopPlayback();
      };
      audio.onerror = () => {
        stopPlayback();
        onError?.("Could not play synthesized speech.");
      };

      setState("playing");
      await audio.play();
    } catch (err) {
      if (controller.signal.aborted) {
        setState("idle");
        return;
      }
      stopPlayback();
      onError?.(extractApiError(err, "Speech synthesis is unavailable."));
    }
  };

  if (!text.trim()) return null;

  return (
    <button
      type="button"
      onClick={() => void handleToggle()}
      aria-label={state === "playing" ? "Stop reading aloud" : "Read response aloud"}
      data-testid="read-aloud-btn"
      className="inline-flex min-h-[26px] items-center gap-1 rounded-md border border-slate-700/80 bg-slate-950/70 px-2 py-0.5 text-[11px] font-medium text-slate-300 hover:border-teal-500/60 hover:text-teal-300 transition-colors"
    >
      <span>
        {state === "loading"
          ? "Synthesizing…"
          : state === "playing"
            ? "Stop audio"
            : "Read aloud"}
      </span>
    </button>
  );
}
