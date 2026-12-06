# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Generation settings shared by the native and LangGraph Gemini clients."""

from typing import Any


def thinking_profile(config: object) -> dict[str, str]:
    """Extract the optional agent profile without adding defaults to legacy rows."""
    level = config.get("thinking_level") if isinstance(config, dict) else None
    if level is None:
        return {}
    if level != "medium":
        raise ValueError("Unsupported thinking_level")
    return {"thinking_level": level}


def validate_thinking_level(model: str, thinking_level: str | None) -> None:
    """An explicit profile must not silently apply to another model or provider."""
    if thinking_level is not None and (
        thinking_level != "medium" or model.removeprefix("models/") != "gemini-3.5-flash-lite"
    ):
        raise ValueError("thinking_level supports medium only for gemini-3.5-flash-lite")


# Google retired gemini-2.5-flash on 2026-12-01 and now serves those requests with
# gemini-3.5-flash-lite, whose default thinking is minimal: same prompt, output fell
# from ~2,700 to ~80 tokens and agents misread amounts. Agents still pinned to these
# names ask for dynamic thinking explicitly. New agents should use
# gemini-3.5-flash-lite with thinking_level "medium" instead.
DYNAMIC_THINKING_MODELS = frozenset({"gemini-2.5-flash", "gemini-2.5-flash-preview-05-20"})

# Gemini 3.x ignores temperature, top_p and top_k, and Google says later models will
# reject them with HTTP 400, so they are never sent. Thinking defaults stay with the
# provider: minimal for 3.5 Flash-Lite, medium for 3.6 and 3.8 Flash.
# https://ai.google.dev/gemini-api/docs/thinking
NO_SAMPLING_MODELS = frozenset({"gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"})


def generation_config(
    model: str, temperature: float, max_tokens: int, thinking_level: str | None = None
) -> dict[str, Any]:
    validate_thinking_level(model, thinking_level)
    config: dict[str, Any] = {"max_output_tokens": max_tokens}
    if model.removeprefix("models/") in DYNAMIC_THINKING_MODELS:
        config["thinking_config"] = {"thinking_budget": -1}
    if model.removeprefix("models/") in NO_SAMPLING_MODELS:
        # Omission preserves the provider default. Extra thinking is per-agent opt-in
        # (validate_thinking_level allows it only on 3.5 Flash-Lite).
        # https://ai.google.dev/gemini-api/docs/generate-content/whats-new-gemini-3.6
        if thinking_level is not None:
            config["thinking_config"] = {"thinking_level": thinking_level}
    else:
        config["temperature"] = temperature
    return config
