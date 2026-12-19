## 4-tier cognitive memory (off by default)

AgenticOrg's cognitive memory layer adds structured, tenant-isolated recall across runs while keeping every switch off by default until an operator opts in:

1. **Working turn context and compaction** (`AGENTICORG_CONTEXT_COMPACTION_ENABLED`, off by default): offloads oversized tool outputs and compacts older turns so long investigations stay within the model's context window while preserving recent decisions.
2. **Hybrid long-term memory** (`AGENTICORG_RUNTIME_MEMORY_ENABLED` + `AGENTICORG_COGNITIVE_MEMORY_HYBRID_ENABLED`, both off by default): scores stored memories by vector similarity, lexical match, recency and importance under forced tenant row-level security. Agents read and manage authorized entries with the built-in `memory_recall`, `memory_store` and `memory_forget` tools.
3. **Temporal invalidation and provenance quarantine**: when a newer fact replaces an earlier one, `supersedes_id` and `invalidated_at` mark the older record superseded while preserving history. Facts extracted from untrusted external inputs carry `provenance="untrusted_external"` and stay quarantined from authoritative operational instructions unless reviewed.
4. **Async post-run reflection** (`AGENTICORG_RUNTIME_MEMORY_ENABLED` + `AGENTICORG_MEMORY_REFLECTOR_ENABLED`, both off by default): distills durable procedural lessons after completed runs without blocking the user's reply.

Tenant administrators inspect, search, create and erase memories by subject and provenance on the [Memory Console](https://app.agenticorg.ai/dashboard/memory).

```flow
Run completes or recalls | Working context stays bounded through optional compaction.
Hybrid recall checks scope | Tenant, company, subject and provenance filters run before scoring.
Quarantine guards trust | Untrusted external snippets cannot silently become system instructions.
Reflector updates facts | Newer facts supersede older entries with explicit validity timestamps.
Admin retains control | Operators inspect or erase entries from the Memory Console at any time.
```

## Grantex-attenuated agent swarms (off by default)

For multi-specialist work where a lead agent delegates sub-tasks to domain specialists, operators can turn on `AGENTICORG_AGENT_SWARM_DELEGATION_ENABLED=true` (off by default). The lead agent invokes `delegate_to_specialist_agent`, which constructs a strictly attenuated sub-task under Grantex rules:

- **Scope intersection**: the specialist receives only the intersection of its own allowed tools and the caller's delegated Grantex scopes; it can never expand authority beyond the parent grant.
- **Budget carving**: each child step receives a carved fraction of the remaining run budget, bounded by the parent's cost and token ceilings.
- **Depth cap and tenant binding**: delegation depth is explicitly capped to prevent recursive fan-out, and tenant/company isolation is enforced on every child run.

Every delegated child run records its parent correlation ID in the audit trail and run timeline so operators can trace which agent initiated each tool call.

## Parallel workflow DAG wavefronts (off by default)

When a workflow definition contains independent branches that do not depend on one another's outputs, turning on `AGENTICORG_WORKFLOW_PARALLEL_WAVEFRONTS_ENABLED=true` (off by default) executes nodes in the same DAG wavefront concurrently while preserving step-level permissions, approval gates and failure routing. Combine this with `AGENTICORG_DURABLE_WORKFLOW_DISPATCH_ENABLED=true` when running multi-step workflows across Celery workers with Grantex caller grant envelopes.

## Rollout and safety checks

Before turning on cognitive memory or swarm delegation in a tenant:

1. Verify `AGENTICORG_RUNTIME_MEMORY_ENABLED` and `AGENTICORG_COGNITIVE_MEMORY_HYBRID_ENABLED` against synthetic subjects, then confirm `memory_forget` and the [Memory Console](https://app.agenticorg.ai/dashboard/memory) remove erased entries from subsequent recall.
2. Confirm that an `untrusted_external` memory does not override system policy or authorize a forbidden tool call.
3. For swarms, test a lead agent delegating to a specialist with a broader tool list and verify the child run is refused any scope absent from the parent grant.
4. Pair swarm delegation with `AGENTICORG_LIVE_COST_CIRCUIT_BREAKER_ENABLED=true` so runaway multi-step token consumption halts cleanly at the configured ceiling.

Next: [Agent OS tools](/docs/agent-os-tools), [Workflows](/docs/workflows), [Run observability](/docs/run-observability), [Self-hosting](/docs/self-hosting).
