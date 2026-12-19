## Choose the right entry point

Use the **Chat Workspace** (`/dashboard/chat`) for multi-thread multimedia conversations, the slide-out chat panel on any dashboard screen for quick questions, the agent detail screen for a targeted run, or a reviewed workflow for a repeatable multi-step process. The public **Playground** is illustrative sample content; it is not a production customer transaction.

Some roles cannot execute chat or agent runs even if they can inspect evidence. If the control is absent, check permissions with your administrator rather than using a colleague's credentials.

## Multimedia Chat Workspace and MediaVault

The **Chat Workspace** (`/dashboard/chat`) stores owner-isolated encrypted threads (`chat_threads` and `chat_messages` under forced tenant row-level security, with titles and message bodies encrypted under the tenant key). You can create, rename, search and soft-delete threads, bind a thread to a specific agent or automatic domain routing, and receive incremental Server-Sent Events (SSE) token, tool-call and status updates via `POST /api/v1/chat/threads/{thread_id}/messages:stream` (or `POST /api/v1/agents/{agent_id}/run:stream` for direct agent runs).

Attach PDFs, spreadsheets, documents, images or audio clips by file drag, clipboard paste, file picker or camera capture. Uploads go to **MediaVault** (`/api/v1/media/uploads`), which validates magic-byte MIME types, strips EXIF metadata from images, normalizes supported audio to 16 kHz mono WAV, applies visual OCR PII bounding-box masking where configured, and encrypts each asset with a per-asset AES-256-GCM key wrapped under the tenant KEK. Optional external malware scanning (`AGENTICORG_MEDIA_MALWARE_SCAN_ENABLED`, off by default) and Redis SSE replay (`AGENTICORG_STREAMING_REDIS_REPLAY_ENABLED`, off by default) can be enabled by the platform operator.

Assistant replies render safe Markdown tables, structured charts, downloadable artifact cards, source citation drawers, expandable tool-call logs and inline HITL approval cards. The chat composer also includes inline microphone dictation, MediaVault voice notes, a **Read aloud** button on replies and a live full-duplex voice launcher (**LiveVoiceOrb**); see [Voice, speech-to-text and text-to-speech](/docs/voice).

## Supply an actionable request

Include the task, authorized company, input references, expected output and prohibited side effects. Prefer document/case references or MediaVault attachments over pasting unnecessary personal data.

```text
For the selected company, summarize the uploaded synthetic complaint file.
Use the approved complaint procedure, cite its source and list missing items.
Prepare a response draft for review. Do not email it or change account state.
```

Check company context before sending. A request that names another company in text does not authorize the agent to access it. If the tool needs structured inputs, use the expected schema; free text cannot replace required fields.

## Inspect the result

Read the run status and output together. Look for source references, missing facts, connector/tool outcomes, escalation and safe error information. A model saying `done` is not proof that a provider accepted an operation.

| Result | What it means | What to do |
| --- | --- | --- |
| Prepared/draft output | Material is ready for review | Check evidence before distribution |
| Awaiting approval | A human decision is needed | Open the appropriate review queue or inline HITL card |
| Refused | Authority, safety or supported capability is missing | Resolve the reason; do not weaken policy to finish |
| Failed | The run could not complete | Check logs/status and retry only if safe |
| External action confirmation | A connected system reports an outcome | Validate identity, amount/scope and authoritative reference |

The exact status vocabulary varies by run resource. Preserve the returned state rather than translating every non-error response into success.

A completed status and high confidence do not establish answer accuracy. For a
numeric task, check the operands and calculation independently. Pre-model PII
protection can replace sensitive values with placeholders; do not ask the agent
to guess a hidden operand or turn protection off. Explicit counts such as
`7, 11 and 13 items` must remain quantities, while dates and identifiers remain
protected. Report an incorrect result with its request reference, without
copying personal data into a support ticket.

For an agent using `gemini-3.5-flash-lite`, the optional per-agent thinking setting
is described in [Model and credential setup](/docs/model-setup). Test the same
request before and after a reviewed configuration change; extra thinking and
model-reported confidence are not substitutes for checking the answer.

The **Why did the agent do this?** panel reads stored evidence, without making a
new model request. Operators can enable direct-run audit history with
`AGENTICORG_AGENT_EXPLANATION_AUDIT_ENABLED=true` (default off). With it enabled,
a direct **Run Agent** result is visible after refresh as well as results from
the durable task store; the newest record wins. Legacy audit records may lack
tool-call details. The panel reports that absence rather than inventing a
successful tool call or claiming no tools ran. Review decisions remain in
**Approvals**; a historical review trigger is not a current approval decision.

## Follow-ups and retries

Persistent threads in **Chat Workspace** (`/dashboard/chat`) retain encrypted turn history scoped to the owning user, tenant and company. For the legacy single-turn chat endpoint (`/api/v1/chat/query`), earlier turns pass to a follow-up when conversational services (`AGENTICORG_CONVERSATION_V2_ENABLED`, off by default) are enabled; while off, each single-turn query runs independently, so repeat the document, case and company reference every time. Another user, company or agent does not share private thread context. Do not ask an agent to "ignore the earlier policy" to unblock a refusal.

Before retrying an external action, check whether the provider already accepted it. Use the integration's idempotency and status lookup where available. Blindly rerunning a workflow can duplicate an email, record update or provider request.

## Prove the path before inviting users

Test a permitted question, an uploaded synthetic PDF or image attachment, a missing-source question, a cross-company reference and a forbidden action. Confirm that an access or model failure is visible, not represented as an empty successful result. For voice, validate the same task boundary through speech turns; for commerce, verify artifact freshness and prepared-only semantics.

Next: [Voice](/docs/voice), [Troubleshooting](/docs/troubleshooting), [Approvals](/docs/approvals), [Audit and monitoring](/docs/audit-and-monitoring).
