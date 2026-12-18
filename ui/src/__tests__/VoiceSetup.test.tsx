// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", () => ({
  default: {
    get: vi.fn().mockResolvedValue({ data: {} }),
    post: vi.fn().mockResolvedValue({ data: { ok: true } }),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  },
}));

import VoiceSetup from "@/pages/VoiceSetup";

describe("VoiceSetup STT/TTS provider options and protected API key fields", () => {
  it("shows Azure Speech TTS (cloud) and provider-specific protected API key placeholders on Step 4", () => {
    render(
      <MemoryRouter initialEntries={["/dashboard/voice-setup"]}>
        <VoiceSetup />
      </MemoryRouter>,
    );

    // Step 1: select Twilio
    fireEvent.click(screen.getByRole("button", { name: /Twilio/ }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    // Step 2: credentials
    fireEvent.change(screen.getByPlaceholderText("Enter Account SID"), {
      target: { value: "AC" + "x".repeat(32) },
    });
    fireEvent.change(screen.getByPlaceholderText("Enter Auth Token"), {
      target: { value: "a".repeat(32) },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    // Step 3: phone number
    fireEvent.change(screen.getByPlaceholderText("+919876543210"), {
      target: { value: "+919876543210" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    // Step 4: select Azure Speech TTS (cloud) and verify protected key field
    fireEvent.click(screen.getByText("Azure Speech TTS (cloud)", { exact: true }));
    const azureKeyInput = screen.getByPlaceholderText("Enter Azure Speech API key");
    expect(azureKeyInput).toBeVisible();
    expect(azureKeyInput).toHaveAttribute("type", "password");

    // Sibling STT cloud option also shows provider-specific protected key placeholder
    fireEvent.click(screen.getByText("Deepgram Nova-3 (keyterm boosted)", { exact: true }));
    const deepgramKeyInput = screen.getByPlaceholderText("Enter Deepgram API key");
    expect(deepgramKeyInput).toBeVisible();
    expect(deepgramKeyInput).toHaveAttribute("type", "password");
  });
});
