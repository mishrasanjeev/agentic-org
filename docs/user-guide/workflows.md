## Turn a process into explicit steps

A workflow coordinates agent tasks, conditions, waiting, notifications and human review. Start with a process map and a system-of-record owner. Decide what happens when inputs are missing, a provider fails or a person rejects the proposed action.

![Illustrative workflow workspace](/screenshots/workflows.webp)

The screenshot illustrates the existing workflow view. Your available definitions and execution state depend on workspace configuration.

## Create a definition

Open **Workflows > Create Workflow**. Choose **Describe in English** to generate a draft from a description of the business process, or **Use Template** to enter or edit a reviewed definition. The definition form includes name, version, domain, trigger type, optional cron schedule and JSON steps. Generated output is not an approved operational process.

A third tab, **Build visually**, appears only where the deployment turns on the visual builder (`AGENTICORG_WORKFLOW_BUILDER_V2_ENABLED`, off by default). It draws agent steps, human checkpoints, conditions and failure paths, lists every validation problem, and copies valid steps into the definition form. With the setting on, saving a definition that cannot be drawn and run is refused with each problem named.

The available step options include agent, condition, human-in-loop, parallel, wait, wait-for-event, notify, transform and collaboration. Review each option against the runtime implementation and selected integration. Do not infer that selecting a step type provisions its external system.

1. Give the workflow a task-specific name and version.
2. Choose the domain and start with a manual trigger.
3. Select authorized agents and define structured inputs.
4. Add a condition for missing/invalid evidence.
5. Add human review before a consequential action.
6. Define success and failure routing, bounded retries and a time limit.
7. Validate the JSON steps; where **Build visually** is available, check the drawn paths and its validation list.
8. Save and run with synthetic inputs before scheduling.

## Worked process: complaint response preparation

```flow
Intake | Accept the complaint reference in the authorized company.
Triage | Classify the request and retrieve the current procedure.
Evidence check | Route missing or conflicting information to a reviewer.
Human review | Approve a response draft, not an unverified account action.
Handoff | Send only through an explicitly configured and authorized integration.
```

If no email or CRM action has been implemented and approved, stop at the prepared output. Do not rename it "sent". Workflow notification and business action permissions are independent.

## Run and inspect history

Open the definition/detail page, supply the expected payload and start a run. Inspect the workflow run screen for each step's status, output, errors and waiting conditions. A waiting approval is not a hung workflow. A failed provider step should not be presented as successful completion.

Test condition branches and review rejection as deliberately as the happy path. Use a missing document, unavailable connector, duplicate event and rejected approval. Check that no unauthorized next step runs after a refusal.

## Schedules, durable dispatch and parallel wavefronts

Only schedule a workflow when the operator has confirmed worker/scheduler availability, timezone, frequency, permissions, retries and duplicate handling. A saved cron string is not proof that a background worker is deployed. Begin with a low-frequency schedule and inspect actual runs.

Two opt-in runtime switches control multi-step execution behavior (both default off):

- `AGENTICORG_DURABLE_WORKFLOW_DISPATCH_ENABLED=true` routes workflow starts, HITL approval resumes and governed-case actions through Celery workers, carrying encrypted Grantex caller grant envelopes across async boundaries so delegated tool authority survives worker restarts.
- `AGENTICORG_WORKFLOW_PARALLEL_WAVEFRONTS_ENABLED=true` executes independent steps in the same DAG wavefront concurrently under the tenant's authorization and budget caps. Adaptive replanning runs asynchronously within tenant scope with pre-LLM PII redaction and guardrails.

Before rerunning, inspect whether any external step already completed. Resume at the documented safe step rather than replaying a money-moving or communication action blindly. Pause schedules during provider outages, schema changes and credential rotation where needed.

Next: [Cognitive memory and swarms](/docs/cognitive-memory-and-swarms), [Approvals](/docs/approvals), [Audit and monitoring](/docs/audit-and-monitoring), [Evaluation](/docs/evaluate-and-rollout).
