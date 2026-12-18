// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { describe, it, expect, vi } from "vitest";
import { render, fireEvent } from "@testing-library/react";
import AgentCard from "../components/AgentCard";
import type { Agent } from "../types";

const sampleAgent: Agent = {
  id: "agent-001",
  name: "AP Processor",
  agent_type: "ap_processor",
  domain: "finance",
  status: "active",
  version: "1.0.0",
  confidence_floor: 0.85,
  shadow_sample_count: 25,
  shadow_accuracy_current: 0.94,
  shadow_accuracy_floor: 0.85,
  visibility: "tenant",
  created_at: "2026-01-01T00:00:00Z",
} as Agent;

describe("AgentCard", () => {
  it("exposes data-testid='agent-card' inside main so agent navigation does not match sidebar SOP links", () => {
    const onSelect = vi.fn();
    const { container } = render(
      <div>
        <aside>
          <a href="/dashboard/agents/from-sop">Create from SOP</a>
        </aside>
        <main>
          <AgentCard agent={sampleAgent} onClick={onSelect} />
        </main>
      </div>,
    );

    const card = container.querySelector(
      'main [data-testid="agent-card"], main a[href*="/dashboard/agents/"]:not([href$="/from-sop"]):not([href$="/new"])',
    );
    expect(card).not.toBeNull();
    expect(card?.textContent).toContain("AP Processor");

    fireEvent.click(card!);
    expect(onSelect).toHaveBeenCalledTimes(1);
  });
});
