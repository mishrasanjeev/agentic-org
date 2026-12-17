// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import React, { useCallback, useEffect, useRef, useState } from "react";
import api, { extractApiError } from "@/lib/api";

export type VoiceOrbState =
  | "connecting"
  | "listening"
  | "thinking"
  | "speaking"
  | "tool_calling"
  | "step_up"
  | "transferred"
  | "closed";

export interface LiveVoiceOrbProps {
  open: boolean;
  threadId: string | null;
  agentId: string | null;
  companyId: string | null;
  onClose: () => void;
  onTurnCompleted?: () => void;
}

interface LiveCaption {
  role: "user" | "agent" | "system";
  text: string;
}

const STATE_LABELS: Record<VoiceOrbState, string> = {
  connecting: "Connecting duplex session…",
  listening: "Listening",
  thinking: "Thinking…",
  speaking: "Speaking",
  tool_calling: "Running governed tool…",
  step_up: "Identity step-up required",
  transferred: "Transferred to supervisor queue",
  closed: "Session ended",
};

function buildWsUrl(relativePath: string): string {
  if (relativePath.startsWith("ws://") || relativePath.startsWith("wss://")) {
    return relativePath;
  }
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}${relativePath}`;
}

export default function LiveVoiceOrb({
  open,
  threadId,
  agentId,
  companyId,
  onClose,
  onTurnCompleted,
}: LiveVoiceOrbProps) {
  const [orbState, setOrbState] = useState<VoiceOrbState>("connecting");
  const [engineMode, setEngineMode] = useState<"cascaded_governed" | "s2s_realtime">("cascaded_governed");
  const [language, setLanguage] = useState("en-IN");
  const [muted, setMuted] = useState(false);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [webrtcActive, setWebrtcActive] = useState(false);
  const [captions, setCaptions] = useState<LiveCaption[]>([]);
  const [quickPrompt, setQuickPrompt] = useState("");
  const [error, setError] = useState<string | null>(null);

  const wsRef = useRef<WebSocket | null>(null);
  const audioQueueRef = useRef<HTMLAudioElement[]>([]);
  const mediaStreamRef = useRef<MediaStream | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const processorRef = useRef<ScriptProcessorNode | null>(null);
  const mutedRef = useRef(false);

  useEffect(() => {
    mutedRef.current = muted;
  }, [muted]);

  const flushPlayback = useCallback(() => {
    for (const el of audioQueueRef.current) {
      try {
        el.pause();
        if (el.src.startsWith("blob:")) {
          URL.revokeObjectURL(el.src);
        }
      } catch {
        // Ignore playback cleanup errors
      }
    }
    audioQueueRef.current = [];
  }, []);

  const teardownMedia = useCallback(() => {
    flushPlayback();
    if (processorRef.current) {
      try {
        processorRef.current.disconnect();
      } catch {
        // Ignore disconnect error
      }
      processorRef.current = null;
    }
    if (audioCtxRef.current) {
      void audioCtxRef.current.close().catch(() => undefined);
      audioCtxRef.current = null;
    }
    if (mediaStreamRef.current) {
      mediaStreamRef.current.getTracks().forEach((t) => t.stop());
      mediaStreamRef.current = null;
    }
    if (wsRef.current) {
      try {
        if (wsRef.current.readyState === WebSocket.OPEN) {
          wsRef.current.send(JSON.stringify({ type: "session.close" }));
        }
        wsRef.current.close();
      } catch {
        // Ignore close error
      }
      wsRef.current = null;
    }
  }, [flushPlayback]);

  const playAudioChunk = useCallback((b64: string, mimeType: string) => {
    try {
      const binary = atob(b64);
      const bytes = new Uint8Array(binary.length);
      for (let i = 0; i < binary.length; i += 1) {
        bytes[i] = binary.charCodeAt(i);
      }
      const blob = new Blob([bytes], { type: mimeType || "audio/mpeg" });
      const url = URL.createObjectURL(blob);
      const audio = new Audio(url);
      audioQueueRef.current.push(audio);
      audio.onended = () => {
        URL.revokeObjectURL(url);
        audioQueueRef.current = audioQueueRef.current.filter((item) => item !== audio);
      };
      void audio.play().catch(() => {
        URL.revokeObjectURL(url);
      });
    } catch {
      // Safe fallback in headless/test environments without Audio decoding
    }
  }, []);

  const startMicrophoneCapture = useCallback(async (ws: WebSocket) => {
    if (!navigator.mediaDevices?.getUserMedia || typeof AudioContext === "undefined") {
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          sampleRate: 16000,
        },
      });
      mediaStreamRef.current = stream;
      const ctx = new AudioContext({ sampleRate: 16000 });
      audioCtxRef.current = ctx;
      const source = ctx.createMediaStreamSource(stream);
      const processor = ctx.createScriptProcessor(4096, 1, 1);
      processorRef.current = processor;
      processor.onaudioprocess = (ev) => {
        if (mutedRef.current || ws.readyState !== WebSocket.OPEN) return;
        const input = ev.inputBuffer.getChannelData(0);
        const pcm16 = new Int16Array(input.length);
        for (let i = 0; i < input.length; i += 1) {
          const clamped = Math.max(-1, Math.min(1, input[i]));
          pcm16[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
        }
        ws.send(pcm16.buffer);
      };
      source.connect(processor);
      processor.connect(ctx.destination);
    } catch {
      // Microphone permission declined or unavailable; user can still send voice/text turns or retry
    }
  }, []);

  const startSession = useCallback(async () => {
    teardownMedia();
    setError(null);
    setCaptions([]);
    setOrbState("connecting");
    try {
      const { data } = await api.post("/voice/sessions", {
        agent_id: agentId || null,
        thread_id: threadId || null,
        company_id: companyId || null,
        engine_mode: engineMode,
        language,
        transport: "webrtc",
      });
      const createdId = String(data?.session?.id || "");
      const wsPath = String(data?.ws_url || `/api/v1/ws/voice/session/${createdId}`);
      setSessionId(createdId);
      setWebrtcActive(Boolean(data?.webrtc_available));

      const ws = new WebSocket(buildWsUrl(wsPath));
      wsRef.current = ws;

      ws.onopen = () => {
        setOrbState("listening");
        void startMicrophoneCapture(ws);
      };

      ws.onmessage = (event) => {
        if (typeof event.data !== "string") return;
        try {
          const msg = JSON.parse(event.data) as Record<string, unknown>;
          const type = String(msg.type || "");
          if (type === "session.ready" || type === "session.state") {
            const nextState = String(msg.state || "listening") as VoiceOrbState;
            setOrbState(nextState);
          } else if (type === "audio.clear") {
            flushPlayback();
          } else if (type === "transcript.final") {
            const text = String(msg.text || "").trim();
            if (text) {
              setCaptions((prev) => [...prev.slice(-11), { role: "user", text }]);
            }
          } else if (type === "tool.filler") {
            const text = String(msg.text || "").trim();
            if (text) {
              setCaptions((prev) => [...prev.slice(-11), { role: "system", text }]);
            }
          } else if (type === "audio.delta") {
            const seg = String(msg.text_segment || "").trim();
            if (seg) {
              setCaptions((prev) => [...prev.slice(-11), { role: "agent", text: seg }]);
            }
            if (typeof msg.audio_b64 === "string" && msg.audio_b64) {
              playAudioChunk(msg.audio_b64, String(msg.mime_type || "audio/mpeg"));
            }
          } else if (type === "hitl.transfer") {
            setOrbState("transferred");
            setCaptions((prev) => [
              ...prev.slice(-11),
              { role: "system", text: `Queued for supervisor review (${String(msg.reason || "approval")}).` },
            ]);
          } else if (type === "turn.completed") {
            onTurnCompleted?.();
          }
        } catch {
          // Ignore malformed non-JSON frame
        }
      };

      ws.onerror = () => {
        setError("Live voice connection interrupted.");
      };

      ws.onclose = () => {
        setOrbState("closed");
      };
    } catch (err) {
      setError(extractApiError(err, "Could not start live duplex voice session."));
      setOrbState("closed");
    }
  }, [agentId, companyId, engineMode, flushPlayback, language, onTurnCompleted, playAudioChunk, startMicrophoneCapture, teardownMedia, threadId]);

  useEffect(() => {
    if (!open) {
      teardownMedia();
      return undefined;
    }
    void startSession();
    return () => {
      teardownMedia();
    };
  }, [open, startSession, teardownMedia]);

  const handleBargeIn = () => {
    flushPlayback();
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: "barge_in" }));
    }
    setOrbState("listening");
  };

  const handleSendSpokenPrompt = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = quickPrompt.trim();
    if (!trimmed || wsRef.current?.readyState !== WebSocket.OPEN) return;
    wsRef.current.send(JSON.stringify({ type: "text.turn", text: trimmed }));
    setQuickPrompt("");
  };

  const handleClose = async () => {
    const activeId = sessionId;
    teardownMedia();
    if (activeId) {
      await api.post(`/voice/sessions/${activeId}/close`, { save_recording_to_vault: false }).catch(() => undefined);
    }
    onClose();
  };

  if (!open) return null;

  return (
    <section
      aria-label="Live duplex voice mode"
      data-testid="live-voice-orb-panel"
      className="border-b border-slate-800 bg-slate-900/95 px-4 py-3 text-slate-100"
    >
      <div className="mx-auto flex max-w-4xl flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-3">
            <span
              data-testid="live-voice-state-indicator"
              className={`inline-flex h-3.5 w-3.5 rounded-full ${
                orbState === "speaking"
                  ? "bg-teal-400 ring-4 ring-teal-400/20"
                  : orbState === "listening"
                    ? "bg-emerald-400 ring-4 ring-emerald-400/20"
                    : orbState === "thinking" || orbState === "tool_calling"
                      ? "bg-amber-400"
                      : "bg-slate-500"
              }`}
            />
            <div>
              <p className="text-xs font-semibold text-white" data-testid="live-voice-state-label">
                {STATE_LABELS[orbState]}
              </p>
              <p className="text-[11px] text-slate-400">
                {engineMode === "s2s_realtime" ? "Native S2S Realtime" : "Governed Cascaded STT → LangGraph → TTS"}
                {webrtcActive ? " · LiveKit WebRTC" : " · Duplex WebSocket"}
                {threadId ? " · Synced to active thread" : ""}
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <label className="sr-only" htmlFor="live-voice-engine-mode">
              Voice engine mode
            </label>
            <select
              id="live-voice-engine-mode"
              data-testid="live-voice-engine-select"
              value={engineMode}
              onChange={(e) => setEngineMode(e.target.value as "cascaded_governed" | "s2s_realtime")}
              className="min-h-[36px] rounded-lg border border-slate-700 bg-slate-950 px-2.5 text-xs text-slate-200"
            >
              <option value="cascaded_governed">Cascaded Governed (Indic + PII Gate)</option>
              <option value="s2s_realtime">Realtime S2S (Low Latency)</option>
            </select>

            <label className="sr-only" htmlFor="live-voice-locale">
              Voice language
            </label>
            <select
              id="live-voice-locale"
              data-testid="live-voice-locale-select"
              value={language}
              onChange={(e) => setLanguage(e.target.value)}
              className="min-h-[36px] rounded-lg border border-slate-700 bg-slate-950 px-2.5 text-xs text-slate-200"
            >
              <option value="en-IN">English (India)</option>
              <option value="hi-IN">Hindi (हिन्दी)</option>
              <option value="hi-Latn">Hinglish (Code-Switched)</option>
              <option value="ta-IN">Tamil (தமிழ்)</option>
              <option value="te-IN">Telugu (తెలుగు)</option>
              <option value="kn-IN">Kannada (ಕನ್ನಡ)</option>
              <option value="mr-IN">Marathi (मराठी)</option>
              <option value="bn-IN">Bengali (বাংলা)</option>
              <option value="en-US">English (US)</option>
              <option value="auto_detect">Auto-Detect Language</option>
            </select>

            <button
              type="button"
              data-testid="live-voice-mute-btn"
              onClick={() => setMuted((m) => !m)}
              className={`min-h-[36px] rounded-lg border px-3 text-xs font-medium transition-colors ${
                muted
                  ? "border-amber-500/50 bg-amber-950/60 text-amber-200"
                  : "border-slate-700 bg-slate-950 text-slate-200 hover:bg-slate-800"
              }`}
            >
              {muted ? "Unmute Mic" : "Mute Mic"}
            </button>

            <button
              type="button"
              data-testid="live-voice-barge-in-btn"
              onClick={handleBargeIn}
              disabled={orbState !== "speaking" && orbState !== "thinking"}
              className="min-h-[36px] rounded-lg border border-teal-500/40 bg-teal-950/50 px-3 text-xs font-medium text-teal-200 hover:bg-teal-900/60 disabled:opacity-40"
            >
              Interrupt
            </button>

            <button
              type="button"
              data-testid="live-voice-close-btn"
              onClick={() => void handleClose()}
              className="min-h-[36px] rounded-lg border border-rose-500/40 bg-rose-950/50 px-3 text-xs font-medium text-rose-200 hover:bg-rose-900/60"
            >
              End Voice
            </button>
          </div>
        </div>

        {error && (
          <div
            role="alert"
            className="rounded-lg border border-rose-500/40 bg-rose-950/60 px-3 py-1.5 text-xs text-rose-200"
          >
            {error}
          </div>
        )}

        <div
          data-testid="live-voice-captions"
          aria-live="polite"
          className="max-h-28 overflow-y-auto rounded-lg border border-slate-800 bg-slate-950/80 px-3 py-2 text-xs space-y-1"
        >
          {captions.length === 0 ? (
            <p className="text-slate-400">
              Speak naturally — turns are redacted for sensitive numbers before reaching the model and saved to this thread.
            </p>
          ) : (
            captions.map((cap, idx) => (
              <p key={idx} className="text-slate-200">
                <span className="mr-1.5 font-semibold text-teal-300">
                  {cap.role === "user" ? "You:" : cap.role === "agent" ? "Agent:" : "System:"}
                </span>
                <span>{cap.text}</span>
              </p>
            ))
          )}
        </div>

        <form onSubmit={handleSendSpokenPrompt} className="flex items-center gap-2">
          <input
            type="text"
            data-testid="live-voice-text-fallback"
            value={quickPrompt}
            onChange={(e) => setQuickPrompt(e.target.value)}
            placeholder="Or type a live spoken turn here…"
            className="min-h-[36px] flex-1 rounded-lg border border-slate-800 bg-slate-950 px-3 text-xs text-slate-100 placeholder:text-slate-500 focus:border-teal-500 focus:outline-none"
          />
          <button
            type="submit"
            data-testid="live-voice-text-send"
            disabled={!quickPrompt.trim()}
            className="min-h-[36px] rounded-lg bg-teal-600 px-3 text-xs font-medium text-white hover:bg-teal-500 disabled:opacity-40"
          >
            Speak Turn
          </button>
        </form>
      </div>
    </section>
  );
}
