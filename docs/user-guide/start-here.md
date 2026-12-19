## What you can do with AgenticOrg

AgenticOrg is a workspace for building and operating AI agents around your procedures, documents and approved business tools. It brings agents, knowledge, workflows, approvals and run evidence together. You decide the task and the boundaries; an agent is not a replacement for your organization's authority to make a financial, legal or customer decision.

You can start with a document question, then progress to a repeatable workflow. You do not need to connect every system before the first useful task. A model and a small, approved knowledge set are enough for a read-only learning exercise.

```flow
Choose a task | Pick one narrow job with a clear owner and a measurable outcome.
Add knowledge and tools | Supply current procedures and only the permissions required.
Test with sample data | Inspect evidence, errors and refusals before relying on outputs.
Run under review | Assign operators, approvals, support and change control.
```

## Choose your learning path

| Your role | Start with | Then learn |
| --- | --- | --- |
| First-time user | [Your first useful agent](/docs/first-agent) | [Knowledge and OCR](/docs/knowledge-and-ocr), [Run and chat](/docs/run-and-chat) |
| Administrator | [Workspace and roles](/docs/workspace-and-roles) | [Model setup](/docs/model-setup), [Model Gateway](/docs/model-gateway), [Guardrails](/docs/guardrails), [Connectors](/docs/connectors) |
| Process owner | [Create agents](/docs/create-agents) | [Workflows](/docs/workflows), [Approvals](/docs/approvals), [Evaluation](/docs/evaluate-and-rollout) |
| Bank or fintech team | [Business onboarding](/docs/bfsi-business-onboarding) | [Reconciliation](/docs/bfsi-reconciliation), [Customer service](/docs/bfsi-customer-service) |
| Merchant team | [Commerce](/docs/commerce) | [BFSI merchant services](/docs/bfsi-merchant-services) |
| Developer or IT team | [API, SDK, MCP and A2A](/docs/api-sdk-mcp) | [Self-hosting](/docs/self-hosting) |

## Before you begin

1. Obtain an account at [app.agenticorg.ai](https://app.agenticorg.ai) or your organization's reviewed deployment. Accept an invitation if your organization already exists; do not create a second organization simply to join your team.
2. Ask the administrator which company and role you should use. Company selection matters for business data and connector access.
3. Confirm that a model provider is configured for your task. Your login does not automatically provide every external provider credential.
4. Use synthetic or approved non-sensitive material for your first exercise. Do not upload customer identity documents as a trial.
5. Know who can approve outputs and who owns the connected system.

## What availability means

For regulated workflows, first read the [BFSI capability status](/docs/bfsi-capability-status).
The five process maps are fictional configured examples; 24 of 150 assessed
functional capabilities are covered, 97 are partial and 29 remain gaps.

**Implemented** means a runtime path exists. **Configuration-dependent** means it also needs credentials, permissions, worker infrastructure or tenant settings. **Example** means a teaching scenario, not a pre-integrated solution. A listed connector, agent template, voice provider or channel is not proof of successful live execution in your workspace.

Shopify read-only commerce sync, the signed Twilio voice runtime, streaming STT/TTS adapters and authenticated duplex voice sessions have implemented paths; provider-specific telephony, S2S realtime and opt-in Agent OS tools remain configuration- and flag-dependent. OACP buyer answers and prepared handoffs do not themselves create orders or collect money. Jev advisory integration is access-gated and is not an active production decision authority.

## Find the right screen

These links open the hosted application. Sign in first and select the correct
company. On a self-managed deployment, use its hostname with the same path.
Some screens are restricted by role; a missing menu is not an invitation to
bypass permissions.

| I want to... | Screen | Read first |
| --- | --- | --- |
| Choose a company | [Companies](https://app.agenticorg.ai/dashboard/companies) | [Workspace and roles](/docs/workspace-and-roles) |
| Connect a model or voice provider | [AI Credentials](https://app.agenticorg.ai/dashboard/settings/ai-credentials) | [Model setup](/docs/model-setup) |
| Find or create an agent | [Agents](https://app.agenticorg.ai/dashboard/agents) | [Create agents](/docs/create-agents) |
| Chat with files, voice and threads | [Chat Workspace](https://app.agenticorg.ai/dashboard/chat) | [Run and chat](/docs/run-and-chat) |
| Build from a procedure | [Create from SOP](https://app.agenticorg.ai/dashboard/agents/from-sop) | [Create agents](/docs/create-agents) |
| Upload a document | [Knowledge Base](https://app.agenticorg.ai/dashboard/knowledge) | [Knowledge and OCR](/docs/knowledge-and-ocr) |
| Connect a business service | [Connectors](https://app.agenticorg.ai/dashboard/connectors) | [Connectors](/docs/connectors) |
| Manage custom HTTP/OpenAPI tools (off by default) | [Tool Registry](https://app.agenticorg.ai/dashboard/tool-registry) | [Agent OS tools](/docs/agent-os-tools) |
| Browse or erase cognitive memories (off by default) | [Memory Console](https://app.agenticorg.ai/dashboard/memory) | [Cognitive memory and swarms](/docs/cognitive-memory-and-swarms) |
| Coordinate several steps | [Workflows](https://app.agenticorg.ai/dashboard/workflows) | [Workflows](/docs/workflows) |
| Review proposed actions | [Approvals](https://app.agenticorg.ai/dashboard/approvals) | [Human review](/docs/approvals) |
| Review business onboarding | [Governed cases](https://app.agenticorg.ai/dashboard/approvals/cases) | [Governed cases](/docs/governed-cases) |
| Review extracted document fields (off by default) | [Documents](https://app.agenticorg.ai/dashboard/documents) | [Default-off screens](/docs/review-and-operations-screens) |
| Watch or take over a live chat (off by default) | [Conversations](https://app.agenticorg.ai/dashboard/conversations) | [Default-off screens](/docs/review-and-operations-screens) |
| Work from a role workbench (off by default) | [Workbenches](https://app.agenticorg.ai/dashboard/workbench) | [Default-off screens](/docs/review-and-operations-screens) |
| Review kept call recordings (off by default) | [Calls](https://app.agenticorg.ai/dashboard/calls) | [Default-off screens](/docs/review-and-operations-screens) |
| Decide transaction findings (off by default) | [Transactions](https://app.agenticorg.ai/dashboard/transactions) | [Default-off screens](/docs/review-and-operations-screens) |
| Trace where a kept item came from (off by default) | [Lineage](https://app.agenticorg.ai/dashboard/lineage) | [Default-off screens](/docs/review-and-operations-screens) |
| Configure voice | [Voice Agents](https://app.agenticorg.ai/dashboard/voice-setup) | [Voice](/docs/voice) |
| Configure browser automation | [RPA Scripts](https://app.agenticorg.ai/dashboard/rpa) | [RPA](/docs/rpa) |
| Investigate run evidence | [Audit Log](https://app.agenticorg.ai/dashboard/audit) | [Monitoring](/docs/audit-and-monitoring) |
| Inspect run timelines | [Insights runs](https://app.agenticorg.ai/dashboard/insights/explore/runs) | [Run observability](/docs/run-observability) |
| Configure model routing | [Model Gateway](https://app.agenticorg.ai/dashboard/settings/model-gateway) | [Model Gateway](/docs/model-gateway) |
| Configure guardrail rules | [Guardrails](https://app.agenticorg.ai/dashboard/settings/guardrails) | [Guardrails](/docs/guardrails) |
| Configure merchant commerce | [Commerce Runtime](https://app.agenticorg.ai/dashboard/commerce-runtime) | [Commerce](/docs/commerce) |
| Connect an external agent client | [A2A / MCP](https://app.agenticorg.ai/dashboard/integrations) | [API and clients](/docs/api-sdk-mcp) |
| Create an API key | [Settings](https://app.agenticorg.ai/dashboard/settings) | [API and clients](/docs/api-sdk-mcp) |
| Review subscription or usage | [Billing](https://app.agenticorg.ai/dashboard/billing) | [Billing and support](/docs/billing-and-support) |
| Review spend operations (off by default) | [Spend Operations](https://app.agenticorg.ai/dashboard/spend) | [AI spend intelligence](/docs/ai-spend-intelligence) |
| Review recorded agent cost | [Insights Finance view](https://app.agenticorg.ai/dashboard/insights?view=finance) | [Billing and support](/docs/billing-and-support) |

## When you get stuck

The AgenticOrg platform is source-available under the Orchestrum Personal Use License
1.0: only an individual's own personal use is free, and any organisation needs a signed
agreement with Orchestrum Technologies LLP, including for evaluation. The SDKs and MCP server are Apache-2.0 open source,
free for any use. Read [Licensing and commercial use](/docs/licensing)
before you use it for any organisation. Hosted plans, infrastructure and provider usage
may have separate charges.

Use [Troubleshooting](/docs/troubleshooting) to isolate the issue. Record the screen, time, selected company, action and safe error code. Never send passwords, API keys or raw customer files in a support ticket.

The guides describe source-verified behavior, not a promise that your deployment has every optional feature enabled. Ask your administrator about the deployed version and tenant configuration.
