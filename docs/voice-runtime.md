# Voice agent runtime

Status: shipped for the signed Twilio webhook path with provider-managed
speech-to-text and text-to-speech, plus pluggable async STT/TTS across 24
locales and full-duplex voice-to-voice sessions (`cascaded_governed` and
`s2s_realtime`). Streaming telephony (Twilio Media Streams) and LiveKit SIP
ship behind opt-in feature flags. Tenant provider setup and real call
verification remain configuration-dependent. See
[current product status](PRODUCT_STATUS.md) and the
[Voice user guide](user-guide/voice.md).

AgenticOrg voice agents use the same agent prompt, tools, tenant boundary, and
approval controls as web sessions. The runtime covers three layers:

1. **Signed Twilio webhook telephony** — provider-managed speech recognition
   and synthesis over TwiML `Say` and `Gather` with encrypted bounded
   transcripts.
2. **Streaming STT and TTS** — pluggable async STT (`stt_sarvam`,
   `stt_deepgram` with keyterm boosting, `stt_azure`, `stt_google`,
   `whisper_local`) and sentence-chunked TTS (`tts_sarvam`, `tts_cartesia`,
   `tts_elevenlabs`, `tts_azure`, `tts_openai`, `piper_local`) across 24
   multilingual, Indic, and Hinglish locales plus `auto_detect`, powering
   inline chat dictation, encrypted `MediaVault` voice notes, and Read aloud.
3. **Full-duplex voice-to-voice sessions** — tenant-RLS `voice_sessions` with
   encrypted `transcript_ciphertext`, supporting both `cascaded_governed` (VAD,
   semantic end-of-turn, pre-LLM spoken PII redaction, LangGraph, and
   sentence-chunked TTS) and `s2s_realtime` (OpenAI Realtime and Gemini Live
   with tool calls routed through `ToolGateway` and Grantex), 5-stage barge-in
   with `text_spoken` truncation, isolated DTMF keypad step-up verification,
   and graceful `hitl_triggered` warm transfer.

## Call flow

```mermaid
sequenceDiagram
    participant Human as Caller
    participant Twilio
    participant API as AgenticOrg API
    participant Agent as Agent runtime
    participant DB as Tenant database

    Human->>Twilio: Place or answer call
    Twilio->>API: Signed webhook + speech transcript
    API->>API: Verify HMAC signature and tenant/agent binding
    API->>Agent: Run one turn on voice:{CallSid}
    Agent-->>API: Text response
    API->>DB: Encrypt transcript and update call status
    API-->>Twilio: Escaped TwiML Say + Gather
    Twilio-->>Human: Speak response and collect next turn
```

## Setup

### Signed Twilio webhooks

1. Open the target agent and choose **Voice Setup**.
2. Select Twilio and enter the account SID, auth token, and Twilio number.
3. Test the provider credentials.
4. Select **Provider speech recognition** and **Provider text-to-speech**.
5. Select the call language and save.
6. Configure the displayed inbound and status callback URLs in Twilio if the
   number is not managed by an automated provisioning process.

### Streaming STT/TTS and full-duplex voice

1. Configure provider credentials under **Settings > AI Credentials** using the
   dedicated kinds (`stt_sarvam`, `stt_deepgram`, `stt_azure`, `stt_google`,
   `tts_sarvam`, `tts_cartesia`, `tts_elevenlabs`, `tts_azure`, `tts_openai`,
   `realtime_openai`, `realtime_gemini`), verified with DNS-pinned health
   probes (`core/ai_providers/health.py`).
2. Start browser duplex sessions from the **Chat Workspace** (`LiveVoiceOrb`)
   or the **Calls** / **LiveAssist** workspace views.
3. For bidirectional PSTN streaming over Twilio Media Streams, set
   `AGENTICORG_VOICE_STREAMING_TELEPHONY_ENABLED=true` (off by default).
4. For LiveKit SIP trunk room bridging, set
   `AGENTICORG_LIVEKIT_SIP_ENABLED=true` (off by default).
5. For WhatsApp, Telegram, and Messenger inbound/outbound voice notes, set
   `AGENTICORG_CHANNEL_MEDIA_ENABLED=true` (off by default).

The SIP and speech credentials are envelope-encrypted and scoped to the tenant
and agent. The UI only returns masked phone numbers and credential identifiers.

## Runtime API

| Route | Purpose |
| --- | --- |
| `GET /api/v1/voice/runtime/health?agent_id=...` | Truthful provider/STT/TTS readiness |
| `POST /api/v1/voice/calls/outbound` | Admin-initiated real outbound call |
| `GET /api/v1/voice/calls?agent_id=...` | Tenant-scoped masked call history |
| `POST /api/v1/voice/webhooks/twilio/.../incoming` | Signed speech turn webhook |
| `POST /api/v1/voice/webhooks/twilio/.../status` | Signed call lifecycle webhook |
| `GET /api/v1/voice/engines` | Configured STT/TTS/realtime engine readiness and supported locales |
| `POST /api/v1/voice/transcribe` | Multipart audio transcription through the selected STT engine |
| `POST /api/v1/voice/synthesize:stream` | Sentence-chunked streaming TTS synthesis |
| `WS /api/v1/ws/voice/stt` | Streaming audio-chunk speech-to-text WebSocket |
| `POST /api/v1/voice/sessions` | Create a full-duplex `VoiceSession` (`cascaded_governed` or `s2s_realtime`) |
| `GET /api/v1/voice/sessions`, `GET /api/v1/voice/sessions/{session_id}` | List and inspect tenant-scoped voice sessions |
| `POST /api/v1/voice/sessions/{session_id}/step-up` | Isolated DTMF keypad verification and mid-call Grantex step-up |
| `POST /api/v1/voice/sessions/{session_id}/close` | Close an active full-duplex voice session |
| `WS /api/v1/ws/voice/session/{session_id}` | Full-duplex browser/SDK audio and control WebSocket |
| `WS /api/v1/ws/voice/twilio-stream/{tenant_id}/{agent_id}` | Opt-in Twilio Media Streams bidirectional telephony WebSocket |

## Privacy and failure behavior

- AgenticOrg does not expose raw call transcripts through unprivileged call
  history list APIs.
- Conversation text and `voice_sessions.transcript_ciphertext` are encrypted at
  rest under tenant keys and forced row-level security.
- Full phone numbers are not returned by list APIs.
- Spoken sensitive data (card numbers, OTPs, CVVs, PINs, plus Hindi/Indic
  spoken digits and Aadhaar, bank account, PAN, and GSTIN patterns in
  `core/speech/redaction.py`) is redacted before persistence and before LLM
  turns in `cascaded_governed` mode; DTMF keypad step-up values are isolated
  from the model context.
- Invalid signatures, cross-tenant agents, inactive agents, unavailable
  credentials, and provider failures fail closed.
- A model or tool failure produces a short safe spoken error and is never
  reported as a successful business action.
- Vonage and arbitrary unmanaged SIP trunks remain outside the shipped
  telephony runtime until dedicated adapters are added and health-checked.

## Production verification

Deployment is complete only after migrations run, API and UI health checks pass,
the runtime-health endpoint reports `ready`, a signed inbound test call completes,
an outbound test call completes, and call history shows the real provider status.
Never use an unsigned webhook or synthetic call row as production evidence.

Before a provider canary, run the [local multichannel simulation](local-multichannel-simulation.md).
It executes the signed webhook lifecycle, STT text intake, TwiML TTS response,
encrypted persistence, masking, and tenant isolation against fresh PostgreSQL.
It intentionally does not place a paid call; PSTN/audio quality still needs one
explicitly approved test number and calling window.
