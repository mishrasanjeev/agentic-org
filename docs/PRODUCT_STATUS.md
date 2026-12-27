# Current Product Status

Last source-verified: 2026-12-19 (repository source; confirm the deployed SHA
separately via `GET /api/v1/health`). Production deployment and SLOs require
separate operational evidence.

This page is the concise capability truth for AgenticOrg. It distinguishes
shipped runtime behavior from tenant configuration and external-provider
availability. Live version and registry totals remain available from
[`GET /api/v1/product-facts`](https://app.agenticorg.ai/api/v1/product-facts).

AgenticOrg is owned by **Orchestrum Technologies LLP**. The inventor / owner is
**Sanjeev Kumar**. Current ownership and contact details are maintained in
[OWNERSHIP.md](OWNERSHIP.md).

## Production Baseline

- Managed production runs separate API and UI services on Google Cloud Run.
- The current rollout path is migration-first and commit-pinned.
- Health reports the deployed commit and checks PostgreSQL and Redis.
- Required main-branch CI/CD, CodeQL, and RAG quality gates are release gates.
- Public commerce discovery remains off unless explicitly enabled by platform
  and merchant configuration.

The production release is commit-pinned; use the live health endpoint and deployment
evidence for the current SHA rather than relying on a stale document value. This page
records product behavior and availability, not deployment state.

## Capability Matrix

| Area | Shipped runtime | Configuration or external dependency | Explicit boundary |
| --- | --- | --- | --- |
| Agents | Tenant-created agents, built-in definitions, model routing, tools, persisted runs, SSE run streaming (`POST /api/v1/agents/{id}/run:stream`), approvals, `agent_spec_hash`-pinned evaluation, audit, and operator override behavior | Model credentials or local model runtime; tenant policy and tool grants | An agent definition is not authorization for an external action |
| Multimedia Chat and MediaVault | Durable, owner-isolated chat threads (`/dashboard/chat`, `/api/v1/chat/threads*`, `messages:stream`), tenant-isolated `MediaVault` (`/api/v1/media/*`, per-asset AES-256-GCM DEKs wrapped under tenant KEK, magic-byte MIME check, EXIF stripping, 16 kHz mono WAV normalization), capability-aware multimodal `ContentBlock` routing, visual OCR PII masking, Markdown/charts/citations/inline HITL cards | Authenticated session, configured multimodal model credentials for vision/audio understanding, and object/database storage | Attached media is validated server-side; visual PII masking is a defense layer and not a certification guarantee |
| Workflows | Definitions, durable runs, schedules, conditions, approval steps, retry/error states, reviewable history, async tenant-scoped replanner, plus opt-in durable Celery workflow dispatch with encrypted Grantex caller envelopes (`AGENTICORG_DURABLE_WORKFLOW_DISPATCH_ENABLED`) and opt-in concurrent DAG wavefront execution (`AGENTICORG_WORKFLOW_PARALLEL_WAVEFRONTS_ENABLED`) | Worker/scheduler deployment for background execution; connector credentials; opt-in feature flags | A workflow cannot bypass tenant, scope, approval, or provider checks |
| Knowledge and OCR | Native extraction for text, data, email, PDF, Office, OpenDocument, RTF, and image uploads; OCR for scanned PDFs and images; provenance-aware chunks and tenant search; built-in `knowledge_search` and `knowledge_get_excerpt` tools; opt-in audio/video transcript ingestion, VLM chart captioning, cross-encoder reranking, and incremental connector sync | Production image tools and installed language packs; model/embedding service for semantic retrieval; opt-in flags (`AGENTICORG_RAG_AUDIO_ENABLED`, `AGENTICORG_RAG_VIDEO_ENABLED`, `AGENTICORG_RAG_VLM_CAPTIONING_ENABLED`, `AGENTICORG_RAG_CROSS_ENCODER_RERANK_ENABLED`) | Corrupt, unsupported, oversized, or zero-text files fail explicitly; audio/video ingestion stays off unless enabled |
| Voice | Tenant-scoped signed Twilio webhook runtime with provider-managed STT/TTS, encrypted bounded transcripts, masked call history, runtime health, and explicit outbound-call API; streaming STT (`stt_sarvam`, `stt_deepgram`, `stt_azure`, `stt_google`, `whisper_local`) and sentence-chunked TTS (`tts_sarvam`, `tts_cartesia`, `tts_elevenlabs`, `tts_azure`, `tts_openai`, `piper_local`) across 24 locales plus `auto_detect`; full-duplex `VoiceSession` (`cascaded_governed` and `s2s_realtime` OpenAI Realtime / Gemini Live) with barge-in, Hindi/Indic spoken PII redaction, isolated DTMF step-up, HITL warm transfer, and `LiveVoiceOrb`; opt-in Twilio Media Streams (`AGENTICORG_VOICE_STREAMING_TELEPHONY_ENABLED`) and LiveKit SIP (`AGENTICORG_LIVEKIT_SIP_ENABLED`) | Twilio account, number, credentials, mapped active agent, callback configuration, call charges; configured STT/TTS or realtime provider keys (`stt_*`, `tts_*`, `realtime_*`); opt-in flags for streaming telephony and LiveKit SIP | No unsigned webhook; no paid call without an approved destination; provider-backed streaming STT/TTS and realtime voice require tenant provider credentials and explicit verification before live telephony traffic |
| BYO channel workflows | Encrypted owner-scoped bindings; signed WhatsApp/Messenger/Viber callbacks; Telegram private messages; review-only Mailgun inbound text; signed gateways; durable dispatch; private sender delegation and optional status replies; per-connection opt-in Telegram final answers and authorized destination editing; opt-in inbound/outbound channel voice notes (`AGENTICORG_CHANNEL_MEDIA_ENABLED`) | Forward channel migrations; worker and beat; provider account approval, credentials and callback registration; authorized account-backed delivery tests; opt-in flag for channel voice notes | No sender authority from signature or email From alone; no group delegation; no native WeChat adapter; attachment intake beyond opt-in voice notes remains disabled. Final answers leave the workspace only with explicit Telegram-agent opt-in and current sender authority; traces/tool records remain in the inbox |
| RPA and Agentic Browser | Built-in Playwright script discovery, tenant-scoped execution, schedules, durable history, screenshots/results, timeout handling, and approved-domain egress controls; opt-in interactive browser tools (`browser_navigate`, `browser_snapshot_dom`, `browser_act`, `browser_extract`, `browser_download`) with SSRF guard, encrypted storage-state, and human co-browse challenge handoff | Browser runtime, tenant-approved domains, credentials, target-site stability, and `AGENTICORG_AGENTIC_BROWSER_ENABLED=true` for interactive tools | RPA and browser runs are explicit external actions; catalog presence does not authorize a run or bypass anti-bot/provider policy |
| Agent OS Sandbox and Custom HTTP Tools | Opt-in isolated Python analytics sandbox (`python_sandbox_run`) and read-only tenant-RLS SQL analytics (`sql_readonly_query`); opt-in semantic authorized-tool discovery (`discover_authorized_tools`); opt-in custom OpenAPI 3.1 / HMAC-signed HTTPS webhook tool registry (`/dashboard/tool-registry`, `/api/v1/tools/registry-http*`, `/api/v1/tools/registry-openapi/import`); Remote MCP OAuth 2.1 PKCE S256 token refresh | `AGENTICORG_CODE_SANDBOX_ENABLED`, `AGENTICORG_DYNAMIC_TOOL_SEARCH_ENABLED`, `AGENTICORG_TOOL_REGISTRY_ENABLED`, and `AGENTICORG_CUSTOM_HTTP_TOOLS_ENABLED` (all off by default); tenant-admin registration and egress allowlists | Sandbox and custom HTTP tools are off in a default deployment; custom webhooks enforce SSRF egress guards and never bypass Grantex/action policy |
| Cognitive Memory and Multi-Agent Swarms | Opt-in 4-tier hybrid cognitive memory (vector + lexical + recency + importance, temporal `supersedes_id`, `untrusted_external` quarantine, async reflection, `/dashboard/memory`); opt-in rolling context compaction and large-output offloading; opt-in Grantex-attenuated specialist swarms (`core/langgraph/swarms.py`) | `AGENTICORG_MEMORY_ENABLED`, `AGENTICORG_COGNITIVE_MEMORY_HYBRID_ENABLED`, `AGENTICORG_MEMORY_REFLECTOR_ENABLED`, `AGENTICORG_CONTEXT_COMPACTION_ENABLED`, `AGENTICORG_AGENT_SWARM_DELEGATION_ENABLED` (all off by default) | Sub-agents receive strictly attenuated Grantex grants and cannot widen parent scopes or authority |
| Connectors | Native connector registry, tenant/company-scoped credential-presence and health-freshness projection, scoped tool gateway, optional integration gateways, Remote MCP Streamable HTTP client with OAuth 2.1 PKCE refresh, and merchant-scoped Shopify credential custody | Provider accounts, scopes, secrets, rate limits, and tenant approval | Registration and a recent health check do not verify scopes, API contracts, sustained sync, or an error budget; no credentials are returned in the readiness projection |
| Developer surfaces | REST, OpenAPI, Python SDK (`AgenticOrg` + `AsyncAgenticOrg`) and CLI, TypeScript SDK (`agenticorg-sdk`), MCP server, legacy A2A-shaped task APIs, A2A v1 HTTP+JSON synchronous text/card routes, plus opt-in A2A v1.0 SSE streaming (`POST /api/v1/a2a/message:stream`, `OutboundA2AClient`) and opt-in native MCP Streamable HTTP (`POST /api/v1/mcp/stream`) | Migration, ingress, compatible client, authentication, tenant/company context, deployed server version, and opt-in flags (`AGENTICORG_A2A_STREAMING_ENABLED`, `AGENTICORG_MCP_STREAMABLE_HTTP_ENABLED`) | Legacy task APIs and adapter previews are not standard A2A; A2A transport alone is not transaction authority; SDK package publication is tracked separately from repository source |
| Governed cases | Tenant-gated business onboarding cases, read-only provider investigation, local exact-purpose allowlists, strict grant checks, cited memos, policy scores, screening dispositions, human review, and case hand-off | Exactly one active shared agent per case role, a reviewed provider manifest and policy, Grantex root grant, and a tenant feature flag | AgenticOrg's call to the pinned Grantex SDK (`grantex==0.10.1`) passes no case id or purpose, so token-level case purpose and per-case caps are not checked; pooled grants are not case-bound. Machine credentials cannot perform human-only decisions |
| Jev/System One | Type-safe Jev adapter, offline synthetic evaluator, and bounded advisory shadow hook | TypeSafe enrollment, a TypeSafe-issued `TYPESAFE_API_KEY`, approved cost/latency gates, and human review | Current enrollment is closed / waitlist; production mode is `off`, live evaluation is not run, and Jev cannot authorize or execute actions |
| OACP commerce | Merchant config, Seller Commerce Agent onboarding, real Shopify read-only Admin GraphQL sync, signed Shopify webhook rejection, Grantex authority request, durable OACP cache that verifies each Grantex artifact (ES256 detached JWS, scope, TTL, Token Status List) before storing it, buyer-safe Q&A, protocol payloads, web/MCP/OpenAPI/A2A/WhatsApp/Telegram bridge routes, Plural/Pine capability verification, purchase preparation, Offline POS handoff/reconciliation, commerce arbiter and ledger, UCP business profile/catalog/checkout/cart/order routes, ACP feed and checkout sessions, MCP UCP checkout tools, Grantex mandates, and the Plural executor with refunds, UPI AutoPay and RBI AFA | Shopify, Grantex, channel, provider, and POS credentials or approvals; merchant publishing setting; `AGENTICORG_UCP_PROFILE_ENABLED`, `AGENTICORG_UCP_CHECKOUT_ENABLED`, `AGENTICORG_ACP_FEED_ENABLED`, `AGENTICORG_ACP_CHECKOUT_ENABLED`, `AGENTICORG_GRANTEX_MANDATES_ENABLED`, and `PLURAL_PINE_LIVE_EXECUTION_ENABLED` (all off by default) plus a DNS-attested serving host | AgenticOrg does not invent paid/order state or own provider/POS execution. With `PLURAL_PINE_LIVE_EXECUTION_ENABLED` off (the default) no executor is registered and a checkout cannot complete |
| AI spend intelligence | API-only Phase 1: organisation tree, source mappings, model aliases, effective-dated rate cards (contract over list, cached-input prices, volume tiers, and a stored batch discount that Phase 1 does not yet apply), FX to INR, commitments, usage records with server-side attribution and rate-card or list prices for model calls, embeddings, OCR pages, speech minutes, priced tool calls, storage GB-days and in-house GPU node hours, daily rollups, coverage with the unattributed share, meter gaps, audited maintenance jobs, invoice import, reconciliation within a 1% match tolerance, maker-checker acceptance, and the Gate 1 status; plus opt-in live cost circuit breaker (`AGENTICORG_LIVE_COST_CIRCUIT_BREAKER_ENABLED`) and `/dashboard/spend` Spend Operations view | `AGENTICORG_SPEND_INTELLIGENCE_ENABLED` on the API, worker, and beat (off by default; off, only `GET /api/v1/spend/status` answers and every other spend route is 404); tenant reference data entered by an administrator; provider invoices for reconciliation | Phase 1 spend-intelligence metering stays off by default; spend forecasting, statements, and month close remain later phases. Rate cards, commitments, prices, invoices, reconciliations, and the gate are answered only to a human administrator or auditor; other readers see usage filtered by agent visibility. Records hold identifiers, counts, and amounts, never prompts or responses |
| Default-off governance and BFSI services | Model gateway routing, access policies and limits; guardrail hooks, enforcement, and opt-in semantic prompt-injection/NLI faithfulness checks (`AGENTICORG_SEMANTIC_GUARDRAILS_ENABLED`); operator override; residency enforcement; tamper-evident audit chain; tracing, run timelines, encrypted Trace Payload Vault (`AGENTICORG_TRACE_PAYLOAD_VAULT_ENABLED`), and synthetic checks; runtime limits, memory, tool registry and debugging console; visual workflow builder; prompt maker-checker, comparison, evaluation datasets, trajectory/voice/multimodal scorers, and promotion gate; agent registry; governance inventory, model cards, risk tiers and policy console; FinOps attribution, thresholds and forecast; conversational services and supervisor console; the bank-operated customer agent; content services; document processing and review; workbenches; speech and call intelligence; transaction intelligence; lineage; personalisation; enterprise DB/observability hardening flags (`AGENTICORG_DB_STATEMENT_TIMEOUT_MS`, `AGENTICORG_DB_IDLE_IN_TX_TIMEOUT_MS`, `AGENTICORG_LOG_SCRUB_PII_ENABLED`, `AGENTICORG_HEALTH_ENFORCE_REDIS_DEFAULT_ON`, `AGENTICORG_MIGRATION_LOCK_TIMEOUT_S`) | Each needs its own `AGENTICORG_*` deployment setting, some also a tenant authority flag, and the setup in its operator reference; see the [feature switches](user-guide/self-hosting.md#feature-switches-that-ship-off) table | Off in a default installation (except noted opt-out defaults): until enabled, each leaves the earlier behaviour unchanged. Documents, Conversations and Workbenches appear in the sidebar and report that they are off; Calls, Transactions and Lineage stay hidden. Built in source is not evidence that a hosted deployment turned one on |
| Billing and operations | Hosted plan catalog, billing routes, health, migrations, observability hooks, security checks, and reviewed Cloud Run rollout helper | Payment-provider configuration and operational ownership | Billing integration is separate from OACP buyer-payment execution |
| Activity and feed continuity | Dashboard Recent Activity and Observatory read audit history; Observatory polls the newest 20 rows every 5 seconds and labels that scope. A separate internal feed has tenant-scoped persistence, catch-up/retry, bounded fanout, Redis reconnect, and periodic credential revalidation | Operational event writers, Redis, PostgreSQL, authenticated browser session, and an operator-owned scale budget | The only writer into the internal feed is the conversation supervisor console (off by default), which announces conversation changes without message text; its safe status UI is not mounted as a live dashboard; audit polling is not a complete live stream or full-day total; source-level resilience is not a measured delivery or recovery guarantee |

## OACP Runtime Truth

```mermaid
flowchart LR
  merchant[Merchant and Shopify] --> seller[AgenticOrg Seller Commerce Agent]
  seller --> authority[Grantex trust and artifact authority]
  authority --> cache[AgenticOrg OACP cache]
  cache --> buyer[Buyer agent and approved channels]
  buyer --> handoff[Prepared provider or POS handoff]
  handoff --> source[Provider, POS, or merchant confirmation]
```

The deployed AgenticOrg code can perform the real read-only Shopify connector
path when merchant credentials are configured. It can cache OACP artifacts,
answer from fresh evidence, expose bounded protocol-adapter payloads, and
prepare provider or POS handoffs. Grantex is not required for every
non-binding buyer message when a valid cached artifact exists.

The deployed codebase also includes ES256 verification of every Grantex
artifact before caching, a deterministic commerce arbiter whose single-use
`allow` decision gates every handoff and checkout Complete, a commerce ledger
with an offline export verifier, and, behind flags that default to off, the UCP
and ACP surfaces, server-verified Grantex mandates, and the Plural executor.
See the [OACP truth inventory](oacp/truth-inventory.md).

OACP does not make AgenticOrg the payment processor, merchant system, or order
system. Provider, POS, bank, and merchant callbacks remain authoritative for
their outcomes.

The runtime includes merchant-issued, revocable buyer credentials for an
external A2A v1 HTTP+JSON client, a private seller card, and scoped
non-binding Q&A. The root Agent Card ingress and per-merchant configuration
must be verified per deployment. This is not a claim that a particular external
buyer platform has onboarded or that vendor identity is federated. See
[A2A interoperability](a2a-interoperability.md). The
[local external-buyer demo](a2a-commerce-demo.md) exercises this boundary with
a synthetic catalog; it does not create a paid transaction.

## Not Universal Or Not Shipped

- WooCommerce, ERP, PIM, OMS, WMS, and custom commerce sources do not yet have
  the same shipped runtime adapter as Shopify.
- ChatGPT, Claude, Gemini, Perplexity, WhatsApp, and Telegram require their own
  client configuration, marketplace/channel approval, credentials, and rollout.
  Protocol payloads and bridge routes do not create those approvals.
- AgenticOrg does not execute OACP payment capture, mandates, refunds, shipping,
  inventory holds, or order creation from cached artifacts. The Plural executor
  charges and refunds only with `PLURAL_PINE_LIVE_EXECUTION_ENABLED=true` and a
  consumed arbiter decision for the exact session or refund
  (`docs/oacp/plural-executor.md`).
- Plural/Pine verification proves configured capability evidence, not a
  completed buyer payment.
- Vonage and arbitrary unmanaged SIP trunks remain outside the production
  telephony claim; streaming STT/TTS, full-duplex voice sessions, Twilio Media
  Streams (`AGENTICORG_VOICE_STREAMING_TELEPHONY_ENABLED`), and LiveKit SIP
  (`AGENTICORG_LIVEKIT_SIP_ENABLED`) require explicit tenant provider
  credentials, flag enablement where applicable, and live-call verification.
- Public OACP standardization, certification, or third-party conformance is not
  claimed.
- Jev is not currently an active production router. TypeSafe access is waitlist-
  gated, and no live Jev evaluation result is published.
- AI spend intelligence Phase 1 metering is off by default. A deployment meters
  nothing until `AGENTICORG_SPEND_INTELLIGENCE_ENABLED` is turned on, and spend
  forecasting, statements, and month close are not shipped. The existing cost
  dashboard and FinOps features keep their own USD figures, which spend
  intelligence does not change. The Cost Dashboard at `/dashboard/costs` has
  no sidebar entry.
- The default-off governance, Agent OS, cognitive memory, swarm, and BFSI
  services in the capability matrix are unavailable in a default installation
  until their settings are turned on.

## Verification Pointers

- [Production smoke runbook](runbooks/production_smoke.md)
- [Knowledge ingestion and OCR](knowledge-ingestion.md)
- [Voice runtime](voice-runtime.md)
- [RPA runtime](rpa-runtime.md)
- [SDK release process](release-sdks.md)
- [OACP truth inventory](oacp/truth-inventory.md)
- [OACP operations](oacp/runtime-operations-runbook.md)
- [Deployment guide](deployment.md)
- [AI spend intelligence rollout and enablement](runbooks/spend-intelligence.md)
- [Scale and resilience assessment](reports/ema-agenticorg-gap-and-resilience-2026-09-24.md)
- [Backup and recovery evidence boundary](BACKUP_AND_DR.md)
