/**
 * Regression Suite Configuration
 *
 * This config runs ALL E2E tests as a regression suite against production.
 * Every spec file in e2e/ is included. Every page, every feature, and the
 * redirect of every retired CxO dashboard URL is tested.
 *
 * Usage:
 *   E2E_TOKEN=<token> E2E_EMAIL=<email> E2E_PASSWORD=<password> \
 *     BASE_URL=https://app.agenticorg.ai npx playwright test --config=e2e/regression.config.ts
 *
 * The run takes longer than the 60-minute session. Specs import `test` from
 * helpers/test.ts, whose fixtures log in again with E2E_EMAIL / E2E_PASSWORD
 * before the token expires; without them, tests fail once it has expired.
 *
 * Spec files included (20 files, 438+ tests):
 *   - ca-firms.spec.ts          (58 tests) — CA flow, companies, approvals, credentials
 *   - cxo-dashboards.spec.ts    — retired CEO/CFO/CHRO/CMO/COO/CBO URLs open Insights / Marketing operations
 *   - production-full.spec.ts   (~80 tests) — All dashboard pages, agent/workflow CRUD
 *   - onboarding-e2e.spec.ts    (~60 tests) — Signup, first login, agent creation
 *   - v4-features.spec.ts       (~50 tests) — A2A, MCP, Grantex, packs, voice, RAG
 *   - qa-bugs-regression.spec.ts(~100 tests) — Historical bug fix regression
 *   - security-tests.spec.ts    — Auth, RBAC, CSP, injection tests
 *   - negative-cases.spec.ts    — Error handling, invalid inputs
 *   - error-handling.spec.ts    — 4xx/5xx responses, graceful degradation
 *   - app-routes.spec.ts        — All routes return 200
 *   - landing.spec.ts           — Landing page sections
 *   - login-e2e.spec.ts         — Login flow, demo accounts
 *   - scope-enforcement.spec.ts — RBAC scope enforcement
 *   - flows.spec.ts             — Multi-step user flows
 *   - full-app.spec.ts          — Full app smoke test
 *   - cfo-demo.spec.ts          — CFO demo walkthrough
 *   - integration-production.spec.ts — Production integration
 *   - evals-thorough.spec.ts    — Evaluation matrix
 *   - sop-flow.spec.ts          — SOP workflow
 *   - video-recordings.spec.ts  — Video recording flows
 */

import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: ".",
  testMatch: "*.spec.ts",
  // Specs owned by the local-stack configs (dev-stack.config.ts,
  // decision-grants.config.ts, onboarding-desk.config.ts) need the dev stack's
  // seeded data and dev-only secrets and must never run against a hosted
  // environment. decision-grants and onboarding-desk also throw at load without
  // their variables, which aborted this whole run.
  testIgnore: [
    "dev-stack.spec.ts",
    "governed-cases*.spec.ts",
    "insights*.local.ts",
    "decision-grants.spec.ts",
    "onboarding-desk.spec.ts",
    // Offline asset-cohort fixtures are mandatory in dev-stack.config.ts.
    "ui-release-assets.spec.ts",
  ],
  // Before a hosted run, soft-delete the shadow agents earlier runs left behind, so
  // agent creation stays under the tenant's shadow limit (see helpers/sweep-stale-test-agents.ts).
  globalSetup: "./helpers/sweep-stale-test-agents.ts",
  // After a hosted run, end the demo accounts' sessions so no token a failing
  // request logged into the reports stays valid (see helpers/revoke-demo-sessions.ts).
  globalTeardown: process.env.E2E_REVOKE_DEMO_SESSIONS === "1" ? "./helpers/revoke-demo-sessions.ts" : undefined,
  timeout: 60_000,
  // CI's production run sets PLAYWRIGHT_RETRIES=1 so failing specs cannot
  // triple the runtime; the default stays 2 for other callers.
  retries: Number.parseInt(process.env.PLAYWRIGHT_RETRIES ?? "2", 10),
  workers: 1, // Sequential for regression stability
  // The 2026-04-22 release-signoff post-deploy run flagged the
  // clash: Playwright refuses when the HTML reporter folder sits
  // inside the test-artifact outputDir. Give each its own top-level
  // subtree so a future artifact layout doesn't re-introduce it.
  outputDir: "../test-results/regression-artifacts",
  reporter: [
    ["list"],
    ["html", { open: "never", outputFolder: "../playwright-report/regression" }],
    ["json", { outputFile: "../test-results/regression-results.json" }],
  ],
  use: {
    baseURL: process.env.BASE_URL || "https://app.agenticorg.ai",
    screenshot: "only-on-failure",
    trace: "on-first-retry",
  },
  projects: [
    {
      name: "regression-chromium",
      use: { browserName: "chromium" },
    },
  ],
});
