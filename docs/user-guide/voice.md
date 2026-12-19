## Shipped voice paths

AgenticOrg ships three voice layers under the same tenant, agent, guardrail and Grantex tool-authority boundaries:

1. **Streaming STT and TTS (24 locales plus `auto_detect`)**: authenticated endpoints `/api/v1/voice/engines`, `/api/v1/voice/transcribe`, `/api/v1/voice/synthesize:stream` and `WS /api/v1/ws/voice/stt` back inline chat microphone dictation, MediaVault voice notes and **Read aloud** playback in the Chat Workspace and chat panel. Supported STT adapters are `stt_sarvam`, `stt_deepgram` (with domain keyterms), `stt_azure`, `stt_google` and `whisper_local`. Supported sentence-chunked TTS adapters are `tts_sarvam`, `tts_cartesia`, `tts_elevenlabs`, `tts_azure`, `tts_openai` and `piper_local`, with Markdown stripping and Devanagari danda sentence splitting.
2. **Full-duplex voice-to-voice sessions**: authenticated `/api/v1/voice/sessions` and `WS /api/v1/ws/voice/session/{id}` (plus the browser **LiveVoiceOrb** control) run in two modes:
   - `cascaded_governed`: adaptive voice-activity detection, semantic end-of-turn checks, pre-LLM spoken PII redaction (including Hindi and Indic spoken digits, Aadhaar, PAN, GSTIN and account numbers), LangGraph agent execution with filler speech on slower turns, and sentence-chunked TTS playback.
   - `s2s_realtime`: OpenAI Realtime (`realtime_openai`) and Gemini Live (`realtime_gemini`) adapters that intercept every tool call through AgenticOrg's `ToolGateway` and Grantex authorization checks and fall back to `cascaded_governed` when a provider session is unavailable.
   Both modes implement 5-stage barge-in with spoken-text truncation, isolated DTMF keypad capture for mid-call Grantex step-up (`/api/v1/voice/sessions/{id}/step-up`), and `hitl_triggered` warm transfer when human escalation fires.
3. **Telephony (Twilio and LiveKit SIP)**: signed Twilio TwiML (`Say` + `Gather`) webhook turns remain active for configured Twilio numbers. Opt-in HMAC-verified Twilio Media Streams duplex WebSockets (`AGENTICORG_VOICE_STREAMING_TELEPHONY_ENABLED`, off by default) and LiveKit room JWT / SIP trunk integration (`AGENTICORG_LIVEKIT_SIP_ENABLED`, off by default) extend full-duplex sessions to phone lines. Opt-in messaging voice-note intake and replies for WhatsApp, Telegram and Messenger ship behind `AGENTICORG_CHANNEL_MEDIA_ENABLED` (off by default).

Each cloud STT, TTS, realtime or telephony adapter requires valid tenant credentials in **AI Credentials** or **Voice Agents**; saving a configuration does not prove provider quota or PSTN reachability until tested.

## Configure and validate

1. Open **AI Credentials** (`/dashboard/settings/ai-credentials`) and save keys for the chosen STT, TTS or realtime provider (`stt_*`, `tts_*`, `realtime_*`), then run the DNS-pinned health probe.
2. Open **Voice Agents** (`/dashboard/voice-setup`) and select the target agent, voice engines, language (one of the 24 supported locales or `auto_detect`) and duplex mode (`cascaded_governed` or `s2s_realtime`).
3. For Twilio telephony, enter the account SID, auth token and approved phone number through the protected form, test credentials, and configure the displayed inbound/status callback URLs (or Media Streams URL when `AGENTICORG_VOICE_STREAMING_TELEPHONY_ENABLED=true`).
4. Check runtime health for the exact agent and engine binding, not merely credential storage.

```flow
Audio turn arrives | Browser WebSocket, MediaVault voice note, Twilio Media Stream or signed TwiML callback.
Verify and redact | Tenant/agent binding, HMAC or JWT checks, VAD/EOT and spoken PII redaction run before the model.
Bounded agent turn | Approved model, guardrails and ToolGateway with Grantex grants prepare a safe response or request DTMF step-up.
Spoken reply and barge-in | Sentence-chunked TTS or S2S audio streams back; caller interruption truncates spoken history cleanly.
Encrypted evidence | Voice session metadata and encrypted transcripts are stored under forced tenant RLS; call history stays masked.
```

## Run a safe end-to-end test

Start with browser microphone dictation, **Read aloud**, and a browser duplex session against a synthetic prompt before enabling PSTN calling. For telephony, agree a test phone destination and time window with the owner. Use a synthetic script: ask a supported question, interrupt mid-sentence to test barge-in, stay silent, ask an ambiguous question and ask for a prohibited account/payment action. Verify recognition, spoken reply, escalation wording, provider call status and masked history.

Never place a paid outbound call to an unapproved number. A local signed-webhook or WebSocket simulation tests software behavior but not the PSTN connection, acoustic quality or provider routing. Both forms of evidence have different purposes.

## Privacy and service boundaries

Full-duplex sessions persist encrypted transcripts in `voice_sessions` (`transcript_ciphertext` under tenant KEK and forced RLS); optional audio artifacts stored in MediaVault follow per-asset encryption and soft-delete rules. In the legacy TwiML path, AgenticOrg does not store raw call audio and masks call history. The separate **Calls** screen (speech intelligence, off by default) keeps uploaded recordings and their transcripts encrypted; see [Calls](/docs/review-and-operations-screens#calls-recordings-transcripts-and-summaries). Provider-side recording, retention and regional settings are separate and must be reviewed with your data owner.

For BFSI, general policy answers and complaint-routing assistance are appropriate starting points. Voice identity, balance disclosure, account access, transfer instructions and card actions need institution-approved authentication, isolated DTMF step-up and integrations. A caller saying an account number is not identity verification.

## Troubleshoot

No callback or WebSocket disconnect: verify provider URLs, HMAC token and TLS/WebSocket proxy routing. Signature rejection: inspect canonical URL/signing configuration; do not disable validation. Provider-ready but no spoken reply: test the configured STT/TTS/realtime credential probe in **AI Credentials** and check agent activity and tool permissions. Bad transcription: verify the chosen locale (or `auto_detect`), microphone/network quality and domain keyterms. Business failure: return a safe spoken error, never claim the action succeeded.

Next: [Run and chat](/docs/run-and-chat), [BFSI customer service](/docs/bfsi-customer-service), [Troubleshooting](/docs/troubleshooting).
