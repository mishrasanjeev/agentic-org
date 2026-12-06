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


# Gemini 2.5 Flash models whose answers rely on dynamic thinking. Google documents
# dynamic thinking (budget -1) as their default, but in December 2026 requests that
# omitted thinking_config stopped thinking: same prompt, output fell from ~2,700 to
# ~80 tokens and agents misread amounts. Ask for it explicitly. Flash-Lite does not
# think by default and is left alone.
DYNAMIC_THINKING_MODELS = frozenset({"gemini-2.5-flash", "gemini-2.5-flash-preview-05-20"})


def generation_config(
    model: str, temperature: float, max_tokens: int, thinking_level: str | None = None
) -> dict[str, Any]:
    validate_thinking_level(model, thinking_level)
    config: dict[str, Any] = {"max_output_tokens": max_tokens}
    if model.removeprefix("models/") in DYNAMIC_THINKING_MODELS:
        config["thinking_config"] = {"thinking_budget": -1}
    if model.removeprefix("models/") == "gemini-3.5-flash-lite":
        # Omission preserves the provider default. Extra thinking is per-agent opt-in.
        # Sampling parameters are ignored for this model. Keep older models unchanged.
        # https://ai.google.dev/gemini-api/docs/generate-content/whats-new-gemini-3.6
        if thinking_level is not None:
            config["thinking_config"] = {"thinking_level": thinking_level}
    else:
        config["temperature"] = temperature
    return config
