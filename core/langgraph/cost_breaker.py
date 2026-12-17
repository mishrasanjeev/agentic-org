# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Exact Catalog Unit Pricing & Live Per-Run Cost Circuit Breaker (``core/langgraph/cost_breaker.py``).

Replaces coarse blended estimates with per-model input/output/audio/STT/TTS
unit pricing and enforces live mid-run ``max_cost_usd`` and
``max_total_tokens`` ceilings behind ``AGENTICORG_LIVE_COST_CIRCUIT_BREAKER_ENABLED``.
"""

from __future__ import annotations

from dataclasses import dataclass

from core.config import settings

# USD per 1M tokens (input, output) across major catalog models
MODEL_TOKEN_RATES_PER_1M_USD: dict[str, tuple[float, float]] = {
    "gemini-3.8-pro": (1.25, 10.00),
    "gemini-3.8-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.5-flash": (0.15, 0.60),
    "gpt-5.4": (2.50, 10.00),
    "gpt-5.4-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-opus-4-6": (15.00, 75.00),
    "claude-haiku-4-5": (0.80, 4.00),
}

STT_PER_MINUTE_USD: dict[str, float] = {
    "stt_sarvam": 0.006,
    "stt_deepgram": 0.0043,
    "stt_azure": 0.016,
    "stt_google": 0.016,
    "whisper_local": 0.0,
}

TTS_PER_1K_CHARS_USD: dict[str, float] = {
    "tts_sarvam": 0.015,
    "tts_cartesia": 0.038,
    "tts_elevenlabs": 0.18,
    "tts_azure": 0.016,
    "tts_openai": 0.015,
    "piper_local": 0.0,
}

_FALLBACK_PER_1M = (0.30, 1.20)


class LiveCostCircuitTrippedError(RuntimeError):
    """Raised mid-run when cumulative tokens or USD spend exceed the configured ceiling."""

    def __init__(self, reason: str, *, tokens_used: int, cost_usd: float) -> None:
        super().__init__(reason)
        self.reason = reason
        self.tokens_used = tokens_used
        self.cost_usd = cost_usd


LiveCostCircuitTripped = LiveCostCircuitTrippedError


def compute_exact_model_cost_usd(
    model: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    stt_seconds: float = 0.0,
    stt_provider: str = "",
    tts_chars: int = 0,
    tts_provider: str = "",
) -> float:
    """Calculate exact USD spend across text/multimodal tokens plus STT minutes and TTS characters."""
    clean_model = (model or "").strip().lower().rsplit("/", 1)[-1]
    in_rate, out_rate = MODEL_TOKEN_RATES_PER_1M_USD.get(clean_model, _FALLBACK_PER_1M)
    token_cost = (max(0, int(input_tokens)) * in_rate + max(0, int(output_tokens)) * out_rate) / 1_000_000.0
    stt_cost = (max(0.0, float(stt_seconds)) / 60.0) * STT_PER_MINUTE_USD.get(stt_provider, 0.006)
    tts_cost = (max(0, int(tts_chars)) / 1000.0) * TTS_PER_1K_CHARS_USD.get(tts_provider, 0.015)
    return round(token_cost + stt_cost + tts_cost, 8)


@dataclass
class CostCircuitBreaker:
    """Live per-run token and USD budget tracker enforced across reasoning steps."""

    max_cost_usd: float | None = None
    max_total_tokens: int | None = None
    tokens_used: int = 0
    cost_usd: float = 0.0

    def record_step(
        self,
        *,
        model: str,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        step_tokens = max(0, int(input_tokens)) + max(0, int(output_tokens))
        step_cost = compute_exact_model_cost_usd(model, input_tokens=input_tokens, output_tokens=output_tokens)
        self.tokens_used += step_tokens
        self.cost_usd = round(self.cost_usd + step_cost, 8)

        if not getattr(settings, "live_cost_circuit_breaker_enabled", False):
            return
        if self.max_total_tokens is not None and self.tokens_used > self.max_total_tokens:
            raise LiveCostCircuitTripped(
                f"Run exceeded max_total_tokens ({self.tokens_used} > {self.max_total_tokens})",
                tokens_used=self.tokens_used,
                cost_usd=self.cost_usd,
            )
        if self.max_cost_usd is not None and self.cost_usd > self.max_cost_usd:
            raise LiveCostCircuitTripped(
                f"Run exceeded max_cost_usd (${self.cost_usd:.6f} > ${self.max_cost_usd:.6f})",
                tokens_used=self.tokens_used,
                cost_usd=self.cost_usd,
            )
