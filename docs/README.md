# AgenticOrg Documentation

This directory contains current product guides, operator runbooks, design
documents, historical reviews, and retained release evidence. Start here rather
than treating every file in `docs/` as a description of the current product.

AgenticOrg is owned by **Orchestrum Technologies LLP**. The inventor / owner is
**Sanjeev Kumar**. Contact
[sanjeev@orchestrum.in](mailto:sanjeev@orchestrum.in) or
[mishra.sanjeev@gmail.com](mailto:mishra.sanjeev@gmail.com). See the canonical
[ownership statement](OWNERSHIP.md).

## Current Sources Of Truth

Use these documents in this order:

1. [Current product status](PRODUCT_STATUS.md) for what is shipped,
   configuration-dependent, or not shipped.
2. Runtime OpenAPI and [route inventory](route_inventory.json) for current HTTP
   paths and authentication metadata.
3. [Architecture](architecture.md) for the current platform shape and explicit
   historical sections.
4. [Deployment](deployment.md) and [production smoke](runbooks/production_smoke.md)
   for release operations.
5. Feature runbooks for setup and operating boundaries.
6. Historical reports only when investigating why a decision was made.

Live version and registry totals come from
[`GET /api/v1/product-facts`](https://app.agenticorg.ai/api/v1/product-facts).
Service health comes from
[`GET /api/v1/health`](https://app.agenticorg.ai/api/v1/health).

## Product Guides

For end users, begin with the [user manual](user-guide/README.md), not a release
report or the historical complete-guide HTML files. The same maintained articles
are rendered on the public site's `/docs` routes after the UI release. The manual
includes step-by-step setup, troubleshooting, visual workflows and five BFSI
playbooks. Administrators can publish the optional docs subdomain using the
[documentation hosting runbook](runbooks/documentation-site.md).

| Need | Start here |
| --- | --- |
| Learn the product as a user | [First agent](user-guide/first-agent.md), [learning paths](user-guide/start-here.md), [team adoption](user-guide/adoption-checklist.md) |
| Run a bank/fintech pilot | [Business onboarding](user-guide/bfsi-business-onboarding.md), [reconciliation](user-guide/bfsi-reconciliation.md), [customer service](user-guide/bfsi-customer-service.md), [insurance](user-guide/bfsi-insurance.md), [merchant services](user-guide/bfsi-merchant-services.md) |
| Run the bank-operated customer agent | [Customer agent guide](user-guide/customer-agent.md), [integration guide for the bank](customer-agent/integration.md), [product requirements](customer-agent/PRD.md) |
| Understand the platform | [Current product status](PRODUCT_STATUS.md), [why AgenticOrg](why-agenticorg.md) |
| Verify ownership and contact | [Ownership and contact](OWNERSHIP.md), [repository notice](../NOTICE) |
| Build and govern agents | [Agents](agents.md), [agent workflows](agent-workflows.md), [approval policies](approval-policies.md), [testing](TEST_PLAN.md) |
| Govern models, prompts and agents (each control off by default) | [Model Gateway guide](user-guide/model-gateway.md), [guardrails guide](user-guide/guardrails.md), [run observability guide](user-guide/run-observability.md), [model gateway reference](governance/model-gateway.md), [guardrails reference](governance/guardrails.md), [operator override](governance/operator-override.md), [data residency](governance/data-residency.md), [agent registry](governance/agent-registry.md), [agent runtime](governance/agent-runtime.md), [prompt governance](governance/prompt-governance.md), [evaluation datasets](governance/evaluation-datasets.md), [model cards](governance/model-cards.md), [risk tiers](governance/risk-tiers.md), [policy console](governance/policy-console.md), [AI inventory](governance/ai-inventory.md), [tracing](operations/tracing.md), [synthetic checks](operations/synthetic-checks.md), [audit chain](operations/audit-chain.md) |
| Governed cases (business onboarding) | [Approvals console screens](console/governed-cases.md), [Governance: grants, policy scores and human decisions](governance/README.md), [case lifecycle](governance/case-lifecycle.md), [Grantex integration boundary](https://docs.grantex.dev/guides/agenticorg-governed-cases), [case hand-off](governance/case-hand-off.md), [underwriter](agents/business-underwriter.md), [screening disposition](agents/screening-disposition.md) |
| Upload documents and scans | [Knowledge ingestion and OCR](knowledge-ingestion.md), [knowledge user guide](user-guide/knowledge-and-ocr.md) |
| Run multimedia chat and MediaVault | [Run agents and chat](user-guide/run-and-chat.md) |
| Configure voice agents and duplex sessions | [Voice runtime](voice-runtime.md), [voice user guide](user-guide/voice.md) |
| Run browser automation | [RPA runtime](rpa-runtime.md), [browser RPA and co-browse guide](user-guide/rpa.md) |
| Use Agent OS sandbox, browser and custom HTTP tools (off by default) | [Agent OS tools guide](user-guide/agent-os-tools.md) |
| Use cognitive memory, context compaction and attenuated swarms (off by default) | [Cognitive memory and swarms guide](user-guide/cognitive-memory-and-swarms.md) |
| Simulate voice, email, OCR, and RPA locally | [Local multichannel simulation](local-multichannel-simulation.md) |
| Track AI spend (off by default, API-only Phase 1; opt-in `/dashboard/spend` console) | [AI spend intelligence guide](user-guide/ai-spend-intelligence.md), [feature reference](finops/spend-intelligence.md), [FinOps attribution and thresholds](governance/finops.md), [rollout and enablement runbook](runbooks/spend-intelligence.md) |
| Use default-off BFSI services (each needs its setting) | [Documents, conversations, calls and workbenches](user-guide/review-and-operations-screens.md), [feature switches](user-guide/self-hosting.md#feature-switches-that-ship-off), [document processing](idp/processing.md), [conversational banking intents](conversation/banking-intents.md), [workbenches](workbench/shell.md), [speech and call intelligence](speech/intelligence.md), [transaction intelligence](txn/intelligence.md), [lineage and provenance](lineage/provenance.md), [content services](content/services.md), [personalisation](personalisation/service.md) |
| Integrate through APIs | [API reference](api-reference.md), generated OpenAPI, [Python SDK](../sdk/README.md), [TypeScript SDK](../sdk-ts/README.md) |
| Connect an external A2A buyer agent | [A2A interoperability and seller access](a2a-interoperability.md) |
| Run a local seller and outside buyer demo | [Independent-buyer A2A commerce demo](a2a-commerce-demo.md), [visual user guide](user-guide/external-buyer-a2a-demo.md) |
| Connect an MCP client | [MCP server](../mcp-server/README.md) |
| Implement agentic commerce | [OACP documentation](oacp/README.md) |
| Operate production | [Deployment](deployment.md), [runbooks](RUNBOOKS.md), [backup and recovery](BACKUP_AND_DR.md), [secrets rotation](SECRETS_ROTATION.md), [vault key rotation](runbooks/vault-key-rotation.md), [AI spend rollout and enablement](runbooks/spend-intelligence.md) |
| Review security | [Security policy](../SECURITY.md), [vulnerability disclosure](VULNERABILITY_DISCLOSURE.md) |

## OACP And Agentic Commerce

The canonical OACP flow is [OACP end-user flow](oacp/end-user-flow.md).
AgenticOrg owns buyer and seller agent runtime. Grantex owns trust, policy, and
canonical artifact authority. Merchant systems own catalog, inventory, order,
and support truth. Payment providers, banks, and POS systems own execution.

Current runtime guides:

- [Merchant commerce configuration](oacp/merchant-commerce-configuration.md)
- [Seller Commerce Agent onboarding](oacp/seller-commerce-agent-onboarding.md)
- [Shopify merchant onboarding](oacp/shopify-merchant-onboarding.md)
- [Artifact cache](oacp/artifact-cache-guide.md)
- [Buyer surfaces](oacp/buyer-surface-bridge-guide.md)
- [External A2A buyer access](a2a-interoperability.md)
- [Local synthetic seller and independent A2A buyer](a2a-commerce-demo.md)
- [Protocol adapter payloads](oacp/protocol-adapter-consumption-guide.md)
- [Provider capability evidence](oacp/plural-pine-p3p-capability-verifier.md)
- [Purchase handoff](oacp/purchase-mandate-handoff.md)
- [Offline POS bridge](oacp/offline-pos-bridge.md)
- [Operations and rollback](oacp/runtime-operations-runbook.md)

## Planning And Readiness

These documents track product gaps and promotion evidence. They are planning
and review sources, not proof that every registered capability is production
ready.

- [Readiness program](readiness/README.md)
- [Gap analysis](readiness/GAP_ANALYSIS.md)
- [Ema comparison and scale/resilience gaps (2026-09-24)](reports/ema-agenticorg-gap-and-resilience-2026-09-24.md)
- [Domain readiness standard](readiness/DOMAIN_READINESS_STANDARD.md)
- [Capability readiness register](readiness/CAPABILITY_READINESS_REGISTER.md)
- [Build roadmap](readiness/BUILD_ROADMAP.md)
- [Landing and documentation blueprint](readiness/LANDING_AND_DOCUMENTATION_BLUEPRINT.md)
- [Program memory](readiness/PROGRAM_MEMORY.md)

## Documentation Status Labels

- **Current**: maintained against the present runtime or operating process.
- **Configuration-dependent**: implemented, but requires tenant credentials,
  scopes, provider access, or an explicit feature setting.
- **Historical**: a point-in-time review, PRD, test report, or implementation
  slice. It may explain history but must not override current runtime evidence.
- **Target design**: intended behavior that is not proof of implementation.

Files in `docs/reports/`, dated audits, old gap reviews, and C6/C6W/C6X/C6Y
slice documents are historical unless a current guide links to them as retained
evidence. Their presence does not prove production availability.

## Documentation Change Rule

When behavior changes, update the matching guide, root `README.md`, public page
copy, SDK documentation, generated `llms.txt` assets, and tests in the same pull
request. Do not copy registry totals into prose. Do not describe a connector,
provider rail, marketplace listing, or external channel as live solely because
its code or configuration schema exists.
